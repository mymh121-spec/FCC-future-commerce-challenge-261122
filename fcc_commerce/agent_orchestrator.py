"""architecture.md의 메인 에이전트와 서브에이전트(국내·국외·배송·통관) 병렬 오케스트레이터.

핵심 불변 조건:
1. 요청 범위에 포함된 시장만 조회한다(국내 전용 요청 시 해외/통관 호출 0회).
2. 국내와 국외를 모두 요청하면 병렬 실행하며, 한쪽 공급원이 실패해도 성공한 쪽 후보와 시장별 상태를 분리해 반환한다.
3. 외부/로컬 LLM으로 전달되는 모든 입력은 pii_guard로 사전 마스킹한다.
4. 금액·기한·승인 검증은 LLM이 아닌 결정론적 도메인 엔진(MarketComparisonEngine, payment_optimizer)이 수행한다.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

from pydantic import BaseModel, Field

from fcc_commerce.bridge import offer_dict_to_canonical
from fcc_commerce.cross_border import compare_cross_border_routes, estimate_korean_import_tax
from fcc_commerce.customs_unipass import CustomsClearanceStatus, PcccVerificationRecord, query_unipass_cargo
from fcc_commerce.models import (
    CanonicalCandidate,
    ComparisonResult,
    MarketComparisonEngine,
    PurchaseConstraints,
    utc_now,
)
from fcc_commerce.nl_parser import ParsedPurchaseRequest, parse_purchase_request
from fcc_commerce.observability import traced_operation
from fcc_commerce.payment_optimizer import (
    Coupon,
    PaymentMethodSpec,
    PaymentOptimizationResult,
    PointAccountState,
    optimize_payment_paths,
)
from fcc_commerce.pii_guard import sanitize_payload_for_llm


class SubagentTrace(BaseModel):
    agent_name: str
    status: str  # "ok" | "partial" | "failed" | "skipped"
    duration_ms: float
    candidate_count: int = 0
    error: str | None = None
    notes: list[str] = Field(default_factory=list)


class MarketStatus(BaseModel):
    market: str
    status: str  # "ok" | "failed" | "skipped"
    item_count: int = 0
    error: str | None = None


class OrchestratorReport(BaseModel):
    parsed_request: ParsedPurchaseRequest
    comparison: ComparisonResult
    market_statuses: list[MarketStatus] = Field(default_factory=list)
    payment_optimization: PaymentOptimizationResult | None = None
    customs_status: CustomsClearanceStatus | None = None
    pccc_notice: str | None = None
    traces: list[SubagentTrace] = Field(default_factory=list)
    used_llm_parser: bool = False


class SearchBackend(Protocol):
    """api_data.direct_shipping.search 호환 검색 백엔드 인터페이스."""

    def __call__(self, market: str, keyword: str, limit: int = 5) -> dict[str, Any]: ...


class OptionalLlmRequestParser:
    """환경변수(OPENAI_API_KEY / GEMINI_API_KEY / ANTHROPIC_API_KEY)가 있을 때만 선택적으로 사용하는 LLM 파서.

    모든 입력은 pii_guard로 마스킹하며, 실패 또는 키 미설정 시 결정론적 parse_purchase_request로 안전 폴백한다.
    """

    def parse(self, raw_text: str, *, now: datetime | None = None) -> tuple[ParsedPurchaseRequest, bool]:
        baseline = parse_purchase_request(raw_text, now=now)
        safe_text = sanitize_payload_for_llm(raw_text)

        if os.getenv("FCC_ENABLE_LLM_PARSER") != "1":
            return baseline, False

        if api_key := os.getenv("GEMINI_API_KEY"):
            try:
                from google import genai

                client = genai.Client(api_key=api_key)
                prompt = (
                    "다음 한국어 구매 요청에서 keyword(상품명), requested_quantity(정수), "
                    "budget_krw(정수 또는 null), priority('가격 우선' 또는 '도착일 우선')를 JSON 객체로만 답하세요:\n"
                    f"{safe_text}"
                )
                resp = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
                data = json.loads((resp.text or "").strip().strip("`").removeprefix("json").strip())
                prio = data.get("priority")
                updated = baseline.model_copy(
                    update={
                        "keyword": str(data.get("keyword") or baseline.keyword),
                        "requested_quantity": int(data.get("requested_quantity") or baseline.requested_quantity),
                        "budget_krw": (
                            int(data["budget_krw"]) if data.get("budget_krw") is not None else baseline.budget_krw
                        ),
                        "priority": prio if prio in ("가격 우선", "도착일 우선") else baseline.priority,
                    }
                )
                return updated, True
            except Exception:
                return baseline, False

        return baseline, False


class DomesticCollectorAgent:
    """국내 출고 상품 수집 서브에이전트."""

    def collect(
        self,
        *,
        keyword: str,
        limit: int,
        requested_quantity: int,
        search_fn: SearchBackend,
        rates: dict[str, Any] | None,
    ) -> tuple[list[CanonicalCandidate], SubagentTrace]:
        t0 = time.perf_counter()
        try:
            raw = search_fn("KR", keyword, limit)
            cands = [
                offer_dict_to_canonical(item, rates_payload=rates, requested_quantity=requested_quantity)
                for item in raw.get("items", [])
            ]
            errs = raw.get("errors") or {}
            status = "partial" if errs and cands else ("ok" if not errs else "failed")
            trace = SubagentTrace(
                agent_name="DomesticCollectorAgent",
                status=status,
                duration_ms=round((time.perf_counter() - t0) * 1000, 2),
                candidate_count=len(cands),
                error="; ".join(f"{k}: {v}" for k, v in errs.items()) if errs else None,
            )
            return cands, trace
        except Exception as exc:
            return [], SubagentTrace(
                agent_name="DomesticCollectorAgent",
                status="failed",
                duration_ms=round((time.perf_counter() - t0) * 1000, 2),
                error=str(exc),
            )


class CrossBorderShippingAgent:
    """국외 출고 후보에 관부가세 추정 및 주별 배대지 대안을 보강하는 배송 서브에이전트."""

    def enrich_candidate(
        self,
        cand: CanonicalCandidate,
        *,
        usd_to_krw: Decimal = Decimal("1400"),
        category: str = "general",
        weight_kg: Decimal = Decimal("1.0"),
        rejected_forwarder_ids: set[str] | None = None,
    ) -> CanonicalCandidate:
        updated = cand.model_copy(deep=True)
        if updated.known_subtotal_krw is None:
            return updated
        goods_usd = (Decimal(updated.known_subtotal_krw) / usd_to_krw).quantize(Decimal("0.01"))
        tax = estimate_korean_import_tax(
            goods_and_local_usd=goods_usd,
            intl_shipping_usd=Decimal("0"),
            usd_to_krw=usd_to_krw,
            dispatch_country=updated.dispatch_country or updated.market or "US",
            category=category,
        )
        if tax.is_duty_free:
            updated.selection_reasons.append(f"목록/소액 면세 추정 (${tax.de_minimis_threshold_usd} 이하)")
        else:
            updated.verification_required.append(
                f"수입 관부가세 추정 약 {tax.total_import_tax_krw:,}원 (통관 시 확정)"
            )
        if rejected_forwarder_ids:
            updated.verification_required.append("거절된 배대지 제외 적용됨")
        return updated

    def expand_us_routes(
        self,
        *,
        product_key: str,
        title: str,
        seller: str,
        item_price_usd: Decimal,
        weight_kg: Decimal,
        usd_to_krw: Decimal,
        category: str = "general",
        direct_shipping_usd: Decimal | None = None,
        rejected_forwarder_ids: set[str] | None = None,
    ) -> list[CanonicalCandidate]:
        return compare_cross_border_routes(
            product_key=product_key,
            title=title,
            seller=seller,
            product_url="https://example.test/item",
            item_price_usd=item_price_usd,
            weight_kg=weight_kg,
            usd_to_krw=usd_to_krw,
            category=category,
            direct_shipping_usd=direct_shipping_usd,
            rejected_forwarder_ids=rejected_forwarder_ids,
        )


class OverseasCollectorAgent:
    """국외 판매처(및 스테이블코인 판매처) 병렬 수집 서브에이전트."""

    def collect(
        self,
        *,
        markets: list[str],
        keyword: str,
        limit: int,
        requested_quantity: int,
        search_fn: SearchBackend,
        rates: dict[str, Any] | None,
    ) -> tuple[list[CanonicalCandidate], list[MarketStatus], SubagentTrace]:
        t0 = time.perf_counter()
        overseas_markets = [m for m in markets if m != "KR"]
        if not overseas_markets:
            return (
                [],
                [],
                SubagentTrace(agent_name="OverseasCollectorAgent", status="skipped", duration_ms=0.0),
            )

        collected: list[CanonicalCandidate] = []
        statuses: list[MarketStatus] = []
        errors: list[str] = []

        def _query_one(mkt: str) -> tuple[str, list[CanonicalCandidate], str | None]:
            raw = search_fn(mkt, keyword, limit)
            rows = list(raw.get("items", [])) + list(raw.get("dispatch_unverified_items", []))
            cands = [
                offer_dict_to_canonical(item, rates_payload=rates, requested_quantity=requested_quantity)
                for item in rows
            ]
            err_dict = raw.get("errors") or {}
            err_msg = "; ".join(f"{k}: {v}" for k, v in err_dict.items()) if err_dict else None
            return mkt, cands, err_msg

        with ThreadPoolExecutor(max_workers=min(4, len(overseas_markets))) as pool:
            futs = {mkt: pool.submit(_query_one, mkt) for mkt in overseas_markets}
            for mkt, fut in futs.items():
                try:
                    _, cands, err_msg = fut.result()
                    collected.extend(cands)
                    st = "ok" if not err_msg else ("partial" if cands else "failed")
                    statuses.append(MarketStatus(market=mkt, status=st, item_count=len(cands), error=err_msg))
                    if err_msg:
                        errors.append(f"{mkt}: {err_msg}")
                except Exception as exc:
                    statuses.append(MarketStatus(market=mkt, status="failed", item_count=0, error=str(exc)))
                    errors.append(f"{mkt}: {exc}")

        overall = "ok" if not errors else ("partial" if collected else "failed")
        trace = SubagentTrace(
            agent_name="OverseasCollectorAgent",
            status=overall,
            duration_ms=round((time.perf_counter() - t0) * 1000, 2),
            candidate_count=len(collected),
            error="; ".join(errors) if errors else None,
        )
        return collected, statuses, trace


class CustomsAgent:
    """통관 진행 단계 조회 및 PCCC 갱신 안내 서브에이전트."""

    def check(
        self,
        *,
        hbl_no: str | None = None,
        cargo_mgmt_no: str | None = None,
        pccc_record: PcccVerificationRecord | None = None,
        unipass_fetcher: Callable[..., str] | None = None,
    ) -> tuple[CustomsClearanceStatus | None, str | None, SubagentTrace]:
        t0 = time.perf_counter()
        if not hbl_no and not cargo_mgmt_no and pccc_record is None:
            return None, None, SubagentTrace(agent_name="CustomsAgent", status="skipped", duration_ms=0.0)

        pccc_msg: str | None = None
        if pccc_record is not None:
            _, pccc_msg = pccc_record.needs_renewal_notice()

        status_obj: CustomsClearanceStatus | None = None
        if hbl_no or cargo_mgmt_no:
            status_obj = query_unipass_cargo(
                hbl_no=hbl_no,
                cargo_mgmt_no=cargo_mgmt_no,
                api_key="test-key" if unipass_fetcher is not None else None,
                fetcher=unipass_fetcher,
            )

        trace = SubagentTrace(
            agent_name="CustomsAgent",
            status="ok",
            duration_ms=round((time.perf_counter() - t0) * 1000, 2),
            notes=[pccc_msg] if pccc_msg else [],
        )
        return status_obj, pccc_msg, trace


class MainCommerceAgent:
    """자연어 파싱 → 국내/국외 병렬 수집 → 공통 비교 → 결제 최적화 → 통관 확인을 통합 실행한다."""

    def __init__(
        self,
        *,
        search_fn: SearchBackend | None = None,
        rates_fn: Callable[[], dict[str, Any]] | None = None,
    ):
        self._search_fn = search_fn
        self._rates_fn = rates_fn
        self._nl_parser = OptionalLlmRequestParser()
        self._domestic = DomesticCollectorAgent()
        self._overseas = OverseasCollectorAgent()
        self._shipping = CrossBorderShippingAgent()
        self._customs = CustomsAgent()
        self._comparator = MarketComparisonEngine()

    def _default_search(self, market: str, keyword: str, limit: int = 5) -> dict[str, Any]:
        import direct_shipping

        return direct_shipping.search(market, keyword, limit=limit)

    def _default_rates(self) -> dict[str, Any]:
        import market_rates

        return market_rates.get_market_rates(use_cache=True)

    def plan_and_compare(
        self,
        request_text: str,
        *,
        explicit_markets: list[str] | None = None,
        extra_candidates: list[CanonicalCandidate] | None = None,
        limit_per_market: int = 5,
        payment_methods: list[PaymentMethodSpec] | None = None,
        coupons: list[Coupon] | None = None,
        points: PointAccountState | None = None,
        hbl_no: str | None = None,
        pccc_record: PcccVerificationRecord | None = None,
        unipass_fetcher: Callable[..., str] | None = None,
        now: datetime | None = None,
    ) -> OrchestratorReport:
        ts = now or utc_now()
        with traced_operation("agent.nl_parse", attributes={"request_text": request_text}):
            parsed, used_llm = self._nl_parser.parse(request_text, now=ts)
        markets = explicit_markets if explicit_markets is not None else parsed.markets

        include_kr = "KR" in markets or "ALL" in markets
        overseas_targets = (
            ["OVERSEAS"]
            if "ALL" in markets
            else [m for m in markets if m != "KR"]
        )

        search_fn = self._search_fn or self._default_search
        rates: dict[str, Any] | None = None
        if overseas_targets or extra_candidates:
            try:
                rates = (self._rates_fn or self._default_rates)()
            except Exception:
                rates = None

        traces: list[SubagentTrace] = []
        market_statuses: list[MarketStatus] = []
        all_candidates: list[CanonicalCandidate] = list(extra_candidates or [])

        # 국내·국외 수집 병렬 실행 (한쪽 실패해도 다른 쪽 결과 보존)
        with ThreadPoolExecutor(max_workers=2) as pool:
            kr_fut = (
                pool.submit(
                    self._domestic.collect,
                    keyword=parsed.keyword,
                    limit=limit_per_market,
                    requested_quantity=parsed.requested_quantity,
                    search_fn=search_fn,
                    rates=rates,
                )
                if include_kr
                else None
            )
            ov_fut = (
                pool.submit(
                    self._overseas.collect,
                    markets=overseas_targets,
                    keyword=parsed.keyword,
                    limit=limit_per_market,
                    requested_quantity=parsed.requested_quantity,
                    search_fn=search_fn,
                    rates=rates,
                )
                if overseas_targets
                else None
            )

            if kr_fut is not None:
                kr_cands, kr_trace = kr_fut.result()
                all_candidates.extend(kr_cands)
                traces.append(kr_trace)
                market_statuses.append(
                    MarketStatus(
                        market="KR",
                        status=kr_trace.status,
                        item_count=len(kr_cands),
                        error=kr_trace.error,
                    )
                )
            else:
                traces.append(SubagentTrace(agent_name="DomesticCollectorAgent", status="skipped", duration_ms=0.0))

            if ov_fut is not None:
                ov_cands, ov_statuses, ov_trace = ov_fut.result()
                all_candidates.extend(ov_cands)
                market_statuses.extend(ov_statuses)
                traces.append(ov_trace)
            else:
                traces.append(SubagentTrace(agent_name="OverseasCollectorAgent", status="skipped", duration_ms=0.0))

        # 공통 비교 (국내 출고 후보는 cross_border_enricher 호출 0회)
        constraints: PurchaseConstraints = parsed.to_constraints(
            now=ts,
            max_points_krw=points.approved_limit_points if points else 0,
        )
        usd_rate = Decimal("1400")
        if rates and isinstance(rates.get("fiat"), dict):
            usd_entry = rates["fiat"].get("USD") or {}
            if usd_entry.get("krw_per_unit"):
                usd_rate = Decimal(str(usd_entry["krw_per_unit"]))

        with traced_operation("agent.compare", attributes={"candidate_count": len(all_candidates)}):
            comparison = self._comparator.evaluate(
                all_candidates,
                constraints,
                search_keyword=parsed.keyword,
                cross_border_enricher=lambda c: self._shipping.enrich_candidate(c, usd_to_krw=usd_rate),
            )

        # 최상위 적격 후보가 있고 결제수단 정보가 있으면 결제 경로 최적화까지 실행
        pay_opt: PaymentOptimizationResult | None = None
        if comparison.eligible and payment_methods:
            top = comparison.eligible[0]
            if top.total_to_door_krw is not None:
                pay_opt = optimize_payment_paths(
                    item_subtotal_krw=top.total_to_door_krw,
                    shipping_krw=0,
                    payment_methods=payment_methods,
                    coupons=coupons,
                    points=points,
                    budget_krw=parsed.budget_krw,
                    point_policy=parsed.point_policy,
                    now=ts,
                )

        # 통관 및 PCCC 상태 확인
        customs_status, pccc_notice, customs_trace = self._customs.check(
            hbl_no=hbl_no,
            pccc_record=pccc_record,
            unipass_fetcher=unipass_fetcher,
        )
        traces.append(customs_trace)

        return OrchestratorReport(
            parsed_request=parsed,
            comparison=comparison,
            market_statuses=market_statuses,
            payment_optimization=pay_opt,
            customs_status=customs_status,
            pccc_notice=pccc_notice,
            traces=traces,
            used_llm_parser=used_llm,
        )
