"""상품 검색·자연어 요청·결제 경로·해외 직구 관부가세·일회성 승인 통합 로컬 대시보드."""

import asyncio
import json
import os
import sqlite3
import sys
import wave
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

import altair as alt
import pandas as pd
import streamlit as st

# 저장소 루트의 fcc_commerce 패키지 임포트 지원
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fcc_commerce.api_client import FccApiClient  # noqa: E402
from fcc_commerce.bias_benchmark import run_framing_bias_benchmark  # noqa: E402
from fcc_commerce.bridge import offer_dict_to_canonical, search_subtotal_krw  # noqa: E402
from fcc_commerce.browser_verifier import extract_structured_offer_from_html  # noqa: E402
from fcc_commerce.bundle_optimizer import run_bundle_optimizer_demo  # noqa: E402
from fcc_commerce.buyer_bridge import (  # noqa: E402
    create_order_from_search_offer,
)
from fcc_commerce.card_benefits import (  # noqa: E402
    CardType,
    ConditionCheck,
    UserCardContext,
    builtin_korean_card_rules,
    evaluate_card_benefit,
    extract_card_rules_from_pdf,
)
from fcc_commerce.card_catalog_loader import audit_reference_catalogs  # noqa: E402
from fcc_commerce.checkout_pipeline import run_full_lifecycle_demo  # noqa: E402
from fcc_commerce.cross_border import (  # noqa: E402
    ConsolidationParcel,
    compare_consolidation,
    compare_cross_border_routes,
    compare_overseas_payment_paths,
    estimate_korean_import_tax,
)
from fcc_commerce.customs_unipass import parse_unipass_cargo_xml  # noqa: E402
from fcc_commerce.feed_ingestor import ingest_merchant_csv_feed  # noqa: E402
from fcc_commerce.kms_provider import run_kms_rotation_demo  # noqa: E402
from fcc_commerce.kr_shipping_rules import estimate_kr_domestic_shipping  # noqa: E402
from fcc_commerce.llm_bias_eval import run_multi_model_bias_suite  # noqa: E402
from fcc_commerce.models import PointPolicy  # noqa: E402
from fcc_commerce.multimodal_intake import parse_receipt_or_label_text  # noqa: E402
from fcc_commerce.nl_parser import parse_purchase_request  # noqa: E402
from fcc_commerce.observability import DEFAULT_METRICS, render_prometheus_metrics  # noqa: E402
from fcc_commerce.order_engine import LiveQuoteCheck, OrderWorkflowEngine  # noqa: E402
from fcc_commerce.payment_optimizer import (  # noqa: E402
    Coupon,
    CouponKind,
    PaymentMethodSpec,
    PointAccountState,
    optimize_payment_paths,
)
from fcc_commerce.pg_adapters import MockPaymentGateway  # noqa: E402
from fcc_commerce.pii_guard import analyze_pii_entities  # noqa: E402
from fcc_commerce.price_watcher import PriceWatchEngine  # noqa: E402
from fcc_commerce.product_matcher import MatchableItem, cluster_cross_market_items  # noqa: E402
from fcc_commerce.purchase_flow import UnifiedPurchaseFlowService  # noqa: E402
from fcc_commerce.repository import CommerceDatabase  # noqa: E402
from fcc_commerce.scenario_runner import run_all_compliance_scenarios  # noqa: E402
from fcc_commerce.semantic_search import HybridSearchIndex, SearchableCatalogItem  # noqa: E402
from fcc_commerce.settlement import export_settlement_csv, generate_settlement_report  # noqa: E402
from fcc_commerce.sqlite_migrations import ensure_migrations  # noqa: E402
from fcc_commerce.voice_stt import normalize_korean_voice_transcript  # noqa: E402

import buyer_server  # noqa: E402
import product_quotes  # noqa: E402
from direct_shipping import (  # noqa: E402
    EBAY_COUNTRIES,
    SEARCH_ERRORS,
    STOREFRONTS,
    search,
    search_storefronts_async,
)
from market_rates import get_market_rates  # noqa: E402
from offer_ranking import OfferRanker  # noqa: E402
from stablecoin_shops import search_stablecoin_shops_async  # noqa: E402

MODEL_PATH = Path(sys.prefix) / "share/fcc-search/vosk-model-small-ko-0.22"
MARKETS = {
    "KR": "한국",
    "ALL": "전체 국가",
    "US": "미국",
    "JP": "일본",
    "CN": "중국",
    "DE": "독일",
    "FR": "프랑스",
    "GB": "영국",
    "IT": "이탈리아",
    "ES": "스페인",
    "AU": "호주",
    "TW": "대만",
    "STABLECOIN": "스테이블코인 결제처 (USDC·EURC·JPYC)",
    "RAKUTEN": "라쿠텐 (일본 직구)",
    "ALIEXPRESS": "알리익스프레스 (직구)",
    "NAVER": "네이버 웹/쇼핑",
}


@st.cache_resource
def speech_model():
    from vosk import Model

    try:
        return Model(str(MODEL_PATH))
    except Exception as exc:
        raise RuntimeError("한국어 음성 모델을 열 수 없습니다.") from exc


def transcribe(recording):
    from vosk import KaldiRecognizer

    recording.seek(0)
    parts = []
    with wave.open(recording, "rb") as wav:
        if wav.getnchannels() != 1 or wav.getsampwidth() != 2 or wav.getcomptype() != "NONE":
            raise ValueError("녹음 형식을 읽을 수 없습니다.")
        recognizer = KaldiRecognizer(speech_model(), wav.getframerate())
        while chunk := wav.readframes(4000):
            if recognizer.AcceptWaveform(chunk):
                parts.append(json.loads(recognizer.Result())["text"])
        parts.append(json.loads(recognizer.FinalResult())["text"])
    return " ".join(part.strip() for part in parts if part.strip())


def use_recording():
    recording = st.session_state.recording
    st.session_state.voice_notice = ""
    if recording is None:
        return
    try:
        keyword = transcribe(recording)
    except (ImportError, OSError, EOFError, ValueError, wave.Error, RuntimeError):
        st.session_state.voice_notice = "음성을 읽지 못했습니다. 다시 녹음하거나 검색어를 입력하세요."
        return
    if keyword:
        norm = normalize_korean_voice_transcript(keyword)
        st.session_state.keyword = norm.normalized_text
        if norm.applied_fixes:
            st.session_state.voice_notice = "음성 모델명·규격 자동 보정: " + ", ".join(norm.applied_fixes)
    else:
        st.session_state.voice_notice = "말소리를 인식하지 못했습니다. 다시 녹음하거나 검색어를 입력하세요."


@st.dialog("구매 선호 설정")
def purchase_settings(owner, prefs):
    names = {"구매 우선순위": "priority", "선호 통화": "currency"}
    label = st.selectbox("설정 항목", list(names))
    field = names[label]
    current = prefs.get(field)
    options = buyer_server.CURRENCIES if field == "currency" else buyer_server.PRIORITIES
    value = st.selectbox(label, options, index=options.index(current) if current in options else None)
    if st.button("저장", disabled=value is None, type="primary"):
        buyer_server.set_preference(owner, field, value)
        st.rerun()
    if st.button("저장한 값 삭제", disabled=current is None):
        buyer_server.set_preference(owner, field, None)
        st.rerun()
    if st.button("검색으로 돌아가기"):
        st.rerun()


def feedback_form(owner, items, ratings, group):
    if owner is None or not items:
        return
    products = {buyer_server.product_key(item): item for item in items}
    with st.expander("검색 결과 피드백"):
        key = st.selectbox(
            "평가할 상품",
            list(products),
            key=f"product_{group}",
            format_func=lambda k: f"{products[k].get('seller') or ''} {products[k]['title']}",
        )
        current = ratings.get(key)
        reason = st.selectbox(
            "피드백",
            buyer_server.FEEDBACK,
            key=f"rating_{group}_{key}",
            index=buyer_server.FEEDBACK.index(current) if current else None,
        )
        if st.button("피드백 저장", key=f"save_{group}", disabled=reason is None):
            buyer_server.set_feedback(owner, key, reason)
            st.rerun()
        if st.button("피드백 삭제", key=f"delete_{group}", disabled=current is None):
            buyer_server.set_feedback(owner, key, None)
            st.rerun()


@st.cache_data(ttl=3600, show_spinner=False)
def cached_market_rates():
    return get_market_rates(use_cache=True)


def show_product(item):
    st.text(item["title"])
    if item.get("source") == "official_watch_catalog":
        mkt = MARKETS[item["market"]]
        checked_on = item["source_checked_on"]
        st.caption(f"{mkt} 공식 모델 카탈로그 ({checked_on} 기준) / 판매 가격과 재고는 현지 판매처 확인")
        st.link_button("공식 모델 보기", item["url"])
        return
    price = item.get("price") or {}
    amount = "가격 미확인"
    if isinstance(price, dict) and price.get("currency") and price.get("amount") not in (None, ""):
        amount = f"상품 표시가 {price['amount']} {price['currency']}"
    if price and item.get("price_basis") == "min_variant_price":
        amount += "부터"
    shipping = item.get("shipping") or {}
    freight = "배송비 미확인"
    if isinstance(shipping, dict) and shipping.get("currency") and shipping.get("amount") not in (None, ""):
        freight = f"배송비 {shipping['amount']} {shipping['currency']}"
    details = [
        MARKETS.get(item.get("market")),
        item.get("seller"),
        item.get("model_code"),
        item.get("color"),
        amount,
        freight,
    ]
    if item.get("total_krw"):
        basis = "배송비 포함" if item.get("total_includes_shipping") else "배송비 제외"
        details.append(f"원화 환산 약 {int(item['total_krw']):,}원 ({basis}, 참고용)")
    elif price and "total_krw" in item:
        details.append("원화 비교가 미확인")
    if item.get("source") == "danawa":
        st.caption("다나와 가격비교 / " + " / ".join(filter(None, details)))
        st.link_button("다나와에서 가격과 판매처 보기", item["url"])
        return
    if item.get("merchant_tokens"):
        details.append("지원 토큰: " + ", ".join(item["merchant_tokens"]))
    if item.get("requires_forwarder_for_kr"):
        details.append("한국 수령 시 배대지 필요")
    if "seller_availability" in item:
        avail_labels = {
            "AvailableForSale": "현지 주문 가능",
            "InStock": "현지 재고 있음",
            "OutOfStock": "현지 품절",
            "PreOrder": "현지 예약 판매",
        }
        details.append(avail_labels.get(item["seller_availability"], "현지 재고 미확인"))
    if item.get("market") in ("AU", "TW") and item.get("source") != "watch_dealer":
        details.append("법정통화 결제")
    if item.get("kr_direct_shipping") == "unverified":
        details.append("한국 직배송 미확인")
    st.caption(" / ".join(filter(None, details)))
    if urlsplit(item.get("url") or "").scheme in ("http", "https"):
        st.link_button("상품 보기", item["url"])


def display_quote(q):
    def money(value):
        return f"{Decimal(value):,f} {q['currency']}" if value is not None else "미확인"

    st.text(f"{q['seller']} / {q.get('model_code') or q['title']} / {q['option']} / {q['quantity']}개")
    if q.get("destination_label"):
        st.text(f"테스트 수령지 {q['destination_label']}")
    stock = product_quotes.STOCK_LABEL[q["stock"]]
    st.text(f"{stock} ({q['stock_level']})" if q["stock_level"] else stock)
    st.text(f"상품 표시가 {money(q['price'])}")
    if q["shipping"] is None:
        st.text("배송비 미확인")
    elif q.get("shipping_status") == "address_rate":
        st.text(f"서울역 직배송비 {money(q['shipping'])} ({q['shipping_basis']}, 판매처 견적)")
    else:
        st.text(f"예상 배송비 {money(q['shipping'])} ({q['shipping_basis']})")
    st.text(
        f"예상 합계 {money(q['estimated_total'])}"
        if q["estimated_total"] is not None
        else "예상 합계 산출 전"
    )
    checked = datetime.fromisoformat(q["checked_at"]).astimezone(ZoneInfo("Asia/Seoul"))
    st.caption(f"판매처 조회 {checked:%Y-%m-%d %H:%M:%S} KST / 결제 시 금액과 재고가 달라질 수 있습니다.")


def quote_panel(items, owner, group):
    products = {buyer_server.product_key(item): item for item in items if product_quotes.supports(item)}
    if not products:
        return
    with st.expander("상품 옵션 및 견적"):
        def fmt_product(k):
            p = products[k]
            return f"{p['seller']} / {p['title']} {p.get('model_code') or ''}"

        product = st.selectbox("견적 상품", list(products), key=f"quote_product_{group}", format_func=fmt_product)
        state_key = f"quote_preview_{group}"
        saved_key = f"quote_saved_{group}"
        state = st.session_state.get(state_key)
        if st.button("옵션별 재고와 배송비 조회", key=f"lookup_{group}"):
            st.session_state.pop(state_key, None)
            try:
                options = product_quotes.lookup(products[product])
            except SEARCH_ERRORS as exc:
                st.warning(f"판매처 옵션을 조회할 수 없습니다. {exc}")
                return
            state = st.session_state[state_key] = (product, options, uuid4().hex)
            st.session_state[saved_key] = set()
        if not state or state[0] != product:
            return
        _, options, revision = state
        sku = st.selectbox(
            "상품 옵션",
            list(options),
            key=f"variant_{group}_{product}",
            format_func=lambda k: options[k]["option"],
        )
        quote = options[sku] = product_quotes.station_delivery(products[product], options[sku])
        display_quote(quote)
        if not owner:
            st.caption("구매자별 저장은 개인용 실행 환경에서 사용할 수 있습니다.")
            return
        quote_id = f"{revision}:{sku}"
        if quote_id in st.session_state.get(saved_key, ()):
            st.caption("이 옵션의 견적을 저장했습니다.")
            return
        if st.button("내 견적 저장", key=f"quote_save_{group}", disabled=quote["stock"] in product_quotes.UNAVAILABLE):
            try:
                fresh = product_quotes.lookup(products[product], variant_id=sku)
            except SEARCH_ERRORS as exc:
                st.warning(f"저장 전 판매처 재조회에 실패했습니다. 다시 조회하세요. {exc}")
                return
            latest = fresh.get(sku)
            if latest is None:
                del st.session_state[state_key]
                msg = "판매처에서 선택한 옵션을 찾을 수 없습니다. 옵션 목록을 다시 조회하세요."
                st.session_state.quote_notice = msg
                st.rerun()
            latest = product_quotes.station_delivery(products[product], latest)
            if any(quote[k] != latest[k] for k in quote if k != "checked_at"):
                options[sku] = latest
                st.session_state.quote_notice = "판매처 정보가 바뀌었습니다. 새 견적을 확인한 뒤 저장하세요."
                st.rerun()
            buyer_server.save_quote(owner, quote_id, latest)
            options[sku] = latest
            st.session_state.setdefault(saved_key, set()).add(quote_id)
            st.session_state.quote_notice = "선택한 옵션의 견적을 저장했습니다."
            st.rerun()


def quote_history(owner):
    with st.sidebar.expander("내 저장 견적"):
        history = dict(buyer_server.saved_quotes(owner))
        if not history:
            st.caption("저장된 견적이 없습니다.")
            return

        def history_label(key):
            q = history[key]
            when = datetime.fromisoformat(q["checked_at"]).astimezone(ZoneInfo("Asia/Seoul"))
            return f"{q.get('model_code') or q['title']} / {q['option']} / {when:%m-%d %H:%M:%S}"

        selected = st.selectbox("저장된 견적 (최근 50건)", list(history), format_func=history_label)
        display_quote(history[selected])


def show_results(result, owner, ratings, keyword="", priority=None):
    if result.get("mvp_payment_scope") == "fiat_only":
        st.caption("이 판매처는 법정통화 결제만 안내합니다. 스테이블코인 직접 결제는 미확인입니다.")
    if result.get("translated_queries"):
        with st.expander("판매처별 재검색어"):
            for seller, query in result["translated_queries"].items():
                st.text(f"{seller} ({query['language']})  {query['keyword']}")
    for field in ("errors", "shipping_errors"):
        for source, error in result.get(field, {}).items():
            st.warning(f"{source} 조회 실패: {error}")
    ranker = OfferRanker()
    price_first = priority == "가격 우선"
    rates = None
    if keyword:
        try:
            rates = cached_market_rates()
        except Exception:
            rates = None
        if rates and rates.get("errors"):
            st.caption("일부 환율을 조회하지 못해 원화 환산이 빠진 상품이 있을 수 있습니다.")
    rank_options = dict(
        ratings=ratings,
        product_key_fn=buyer_server.product_key,
        rates=rates or {},
        price_priority=price_first,
    )
    items = ranker.rank(result["items"], keyword, **rank_options) if keyword else result["items"]
    pending_raw = result.get("dispatch_unverified_items", [])
    pending = ranker.rank(pending_raw, keyword, **rank_options) if keyword else pending_raw
    if not items and not pending and not result.get("errors"):
        st.info("조회한 상품 목록에서 검색어와 일치하는 결과를 찾지 못했습니다.")
    if items and result["market"] in ("CN", "ALIEXPRESS"):
        st.subheader("중국 본토 출고 확인")

    orderable = {}
    if items:
        with st.expander("공통 비교 요약표 (원화 환산 · 규격 · 확인 필요 항목)"):
            canon_rows = []
            for raw_item in items:
                c = offer_dict_to_canonical(raw_item, rates_payload=rates)
                subtotal = search_subtotal_krw(c)
                comparison = raw_item.get("total_krw", subtotal)
                if subtotal is not None and comparison:
                    orderable[c.product_key] = raw_item
                canon_rows.append(
                    {
                        "시장": c.market,
                        "판매처": c.seller,
                        "상품명": c.title[:50],
                        "배송 경로": c.fulfillment_route.value,
                        "비교가(원)": int(comparison) if comparison else None,
                        "단위": f"{c.normalized_quantity} {c.normalized_unit}" if c.normalized_quantity else "-",
                        "확인 필요": "; ".join(c.verification_required[:2]),
                    }
                )
            st.dataframe(pd.DataFrame(canon_rows), use_container_width=True, hide_index=True)

        with st.expander("동일 상품 국경 간 클러스터링 (GTIN·모델코드·규격 기반)"):
            matchables = [
                MatchableItem(
                    item_id=str(idx),
                    title=str(raw_item.get("title") or ""),
                    market=str(raw_item.get("market") or "KR"),
                    seller=str(raw_item.get("seller") or ""),
                    total_krw=int(raw_item["total_krw"]) if raw_item.get("total_krw") else None,
                    model_code=raw_item.get("model_code"),
                )
                for idx, raw_item in enumerate(items, start=1)
            ]
            clusters = cluster_cross_market_items(matchables)
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "대표 상품": cl.canonical_title[:45],
                            "확정 동일 건수": len(cl.confirmed_ids),
                            "확인 필요 건수": len(cl.needs_confirmation_ids),
                            "국가": ", ".join(cl.markets_covered),
                            "최저 비교가(원)": cl.cheapest_krw,
                        }
                        for cl in clusters
                    ]
                ),
                use_container_width=True,
                hide_index=True,
            )

    for item in items:
        show_product(item)
    if pending:
        if all(item.get("source") == "official_watch_catalog" for item in pending):
            st.subheader("중국 공식 모델 카탈로그")
        else:
            st.subheader("중국 본토 출고 미확인")
        for item in pending:
            show_product(item)
    quote_panel(items + pending, owner, result["market"])
    with st.expander("원클릭 주문 생성 · 도서산간 배송비 반영 · 일회성 승인 발급"):
        buyer_id = owner or "local-owner"
        if not orderable:
            st.info("원화 환산이 가능한 확정 가격 상품이 없어 주문을 생성할 수 없습니다.")
        else:
            oc1, oc2, oc3 = st.columns([2, 1, 1])
            with oc1:
                pick_key = st.selectbox(
                    "주문할 검색 결과 선택",
                    list(orderable),
                    format_func=lambda i: (
                        f"{orderable[i].get('seller', '판매처')} | "
                        f"{str(orderable[i].get('title', ''))[:42]}"
                    ),
                    key=f"order_pick_{result['market']}",
                )
            with oc2:
                order_zip = st.text_input(
                    "수령지 우편번호(5자리)",
                    value=product_quotes.SEOUL_STATION_ZIP,
                    max_chars=5,
                    key=f"order_zip_{result['market']}",
                    help="예: 서울역 04320(추가비 0원), 제주 63000(도서산간 +3,000원)",
                )
            with oc3:
                order_qty = st.number_input(
                    "수량",
                    min_value=1,
                    max_value=10,
                    value=1,
                    key=f"order_qty_{result['market']}",
                )
            pay_route = st.selectbox(
                "결제 수단",
                ["card", "bank_transfer", "usdc_base_sepolia"],
                key=f"order_route_{result['market']}",
            )
            if len(order_zip) == 5 and order_zip.isdigit():
                eta_preview = estimate_kr_domestic_shipping(postal_code=order_zip, base_shipping_krw=0)
                st.caption(
                    f"국내 배송 권역: {eta_preview.zone_label} "
                    f"(도서산간 추가비 +{eta_preview.remote_area_surcharge_krw:,}원 / "
                    f"국내 예상 도착 {eta_preview.arrival_kr_from:%m-%d}~{eta_preview.arrival_kr_to:%m-%d})"
                )
            if st.button("주문 생성 및 일회성 승인 발급", type="primary", key=f"btn_order_{result['market']}"):
                try:
                    bundle = create_order_from_search_offer(
                        buyer_id=buyer_id,
                        item=orderable[pick_key],
                        engine=_persistent_order_engine(),
                        postal_code=order_zip,
                        rates=rates,
                        quantity=int(order_qty),
                        payment_route=pay_route,
                    )
                    st.session_state["active_order_approval"] = bundle.model_dump()
                    st.session_state.setdefault("e2e_tokens", {})[bundle.order_id] = {
                        "approval_id": bundle.approval_id,
                        "raw_token": bundle.raw_token,
                    }
                    st.success(
                        f"주문 `{bundle.order_id}` 및 일회성 승인 `{bundle.approval_id}` 발급 완료! "
                        f"총액 **{bundle.total_krw:,}원** "
                        f"(기본 {bundle.base_krw:,}원 + 도서산간 {bundle.remote_surcharge_krw:,}원). "
                        "'통합 E2E 구매 · 가상 결제 디버거' 또는 '승인 · 멱등성' 탭에서 가상 결제·환불을 실행하세요."
                    )
                except ValueError as exc:
                    st.error(str(exc))
            if st.button(
                "이 후보를 '통합 E2E 구매 · 가상 결제 디버거'로 보내기",
                key=f"btn_send_e2e_{result['market']}",
            ):
                st.session_state["e2e_injected_offer"] = orderable[pick_key]
                st.info("상단 첫 번째 탭('통합 E2E 구매 · 가상 결제 디버거')으로 후보가 전달되었습니다.")
    feedback_form(owner, items + pending, ratings, result["market"])
    links = result.get("browser_search", {})
    if "ebay" in links:
        st.link_button(f"{MARKETS[result['market']]} eBay에서 검색 열기", links["ebay"])
        st.caption("한국 배송 가능 여부와 배송비는 eBay 상품 페이지에서 확인하세요.")
    for key, label in (
        ("naver", "네이버에서 검색"),
        ("danawa", "다나와에서 검색"),
        ("rakuten", "라쿠텐에서 검색"),
        ("aliexpress", "알리익스프레스에서 검색"),
        ("cryptorefills_flights", "Cryptorefills 항공권 검색"),
        ("cryptorefills_stays", "Cryptorefills 숙박 검색"),
    ):
        if links.get(key):
            st.link_button(label, links[key])


def render_payment_and_card_tab():
    st.subheader("결제 경로 · 쿠폰 · 포인트 최적화 (README 가상 견적 시뮬레이터)")
    col1, col2, col3 = st.columns(3)
    with col1:
        subtotal = st.number_input("상품가 (원)", min_value=1000, value=47000, step=1000)
        shipping = st.number_input("배송비 (원)", min_value=0, value=3000, step=500)
        budget = st.number_input("지출 한도 (원, 0=제한없음)", min_value=0, value=50000, step=1000)
    with col2:
        common_c = st.number_input("공통 쿠폰 (원)", min_value=0, value=2000, step=500)
        extra_c = st.number_input("추가 쿠폰 (포인트와 배타, 원)", min_value=0, value=3000, step=500)
        extra_expired = st.checkbox("추가 쿠폰 만료 시뮬레이션")
    with col3:
        approved_pts = st.number_input("승인 포인트 한도 (P)", min_value=0, value=6000, step=1000)
        actual_pts = st.number_input("실제 보유 포인트 잔액 (P)", min_value=0, value=6000, step=1000)
        policy_label = st.selectbox("포인트 정책", ["보존 (preserve)", "현금 최소화 (minimize_cash)", "미지정"])

    policy_map = {
        "보존 (preserve)": PointPolicy.PRESERVE,
        "현금 최소화 (minimize_cash)": PointPolicy.MINIMIZE_CASH,
        "미지정": PointPolicy.UNSPECIFIED,
    }
    now = datetime.now(timezone.utc)
    coupons = [
        Coupon(
            coupon_id="common",
            name=f"공통 쿠폰 {common_c:,}원",
            kind=CouponKind.UNIVERSAL,
            flat_discount_krw=common_c,
            apply_order=1,
        ),
        Coupon(
            coupon_id="extra",
            name=f"추가 쿠폰 {extra_c:,}원",
            kind=CouponKind.ADDITIONAL,
            flat_discount_krw=extra_c,
            apply_order=2,
            exclusive_with_points=True,
            valid_until=(now - timedelta(minutes=1)) if extra_expired else None,
        ),
    ]
    methods = [PaymentMethodSpec(method_id="card", name="일반 카드 결제", future_reward_krw=1500)]
    opt = optimize_payment_paths(
        item_subtotal_krw=int(subtotal),
        shipping_krw=int(shipping),
        payment_methods=methods,
        coupons=coupons,
        points=PointAccountState(approved_limit_points=int(approved_pts), actual_available_points=int(actual_pts)),
        budget_krw=int(budget) if budget > 0 else None,
        point_policy=policy_map[policy_label],
        now=now,
    )
    if opt.needs_user_decision and opt.decision_prompt:
        st.info(opt.decision_prompt)
    if opt.selected:
        st.success(
            f"선택된 경로: **{opt.selected.label}** → 지금 낼 금액 **{opt.selected.cash_now_krw:,}원** / "
            f"사용 포인트 **{opt.selected.points_used_krw:,}P** / 향후 적립 {opt.selected.future_rewards_krw:,}P"
        )
    rows = [
        {
            "결제 경로": p.label,
            "지금 낼 금액(원)": p.cash_now_krw,
            "사용 포인트(P)": p.points_used_krw,
            "총 부담(원+P)": p.total_spend_with_points_krw,
            "적격": "적격" if p.eligible else "탈락: " + "; ".join(p.rejection_reasons),
        }
        for p in (opt.eligible_paths + opt.rejected_paths)
    ]
    if rows:
        df = pd.DataFrame(rows)
        st.dataframe(df, use_container_width=True, hide_index=True)
        chart_df = df.melt(
            id_vars=["결제 경로"],
            value_vars=["지금 낼 금액(원)", "사용 포인트(P)"],
            var_name="항목",
            value_name="금액",
        )
        chart = (
            alt.Chart(chart_df)
            .mark_bar()
            .encode(
                x="금액:Q",
                y=alt.Y("결제 경로:N", sort="-x"),
                color="항목:N",
                tooltip=["결제 경로", "항목", "금액"],
            )
            .properties(height=220)
        )
        st.altair_chart(chart, use_container_width=True)

    st.divider()
    st.subheader("국내 카드 혜택 평가 & 상품설명서 PDF 파서 (PyMuPDF)")
    c1, c2, c3 = st.columns(3)
    with c1:
        merchant = st.selectbox("판매처", ["나이키 코리아", "Samsung", "다나와 가격비교", "Yo! Korea", "Pesado Korea"])
        card_amount = st.number_input("장바구니 결제 예정액 (원)", min_value=10000, value=150000, step=10000)
    with c2:
        card_type = st.selectbox("카드 유형", [t.value for t in CardType])
        channel = st.selectbox("결제 채널", ["direct_card", "pg", "naverpay", "kakaopay"])
    with c3:
        prior_met = st.selectbox("전월 실적 상태", [c.value for c in ConditionCheck])
        enroll = st.selectbox("행사 응모 상태", [c.value for c in ConditionCheck])

    ctx = UserCardContext(
        card_name="보유 카드",
        card_type=CardType(card_type),
        payment_channel=channel,
        prior_month_met=ConditionCheck(prior_met),
        enrollment_status=ConditionCheck(enroll),
    )
    eval_rows = []
    for rule in builtin_korean_card_rules():
        ev = evaluate_card_benefit(rule, ctx, merchant=merchant, cart_payable_krw=int(card_amount))
        eval_rows.append(
            {
                "카드/행사": f"{ev.issuer} {ev.card_name}",
                "적용 여부": "적용 가능" if ev.applicable else "제외: " + ", ".join(ev.exclusion_reasons),
                "결제 시 낼 금액": f"{ev.checkout_payable_krw:,}원",
                "혜택가": f"{ev.benefit_price_krw:,}원" + (" (조건부)" if ev.benefit_price_conditional else ""),
                "적립 예정": f"{ev.future_reward_amount} {ev.future_reward_unit}" if ev.future_reward_amount else "-",
                "가정/참고": "; ".join(ev.conditional_assumptions),
            }
        )
    st.dataframe(pd.DataFrame(eval_rows), use_container_width=True, hide_index=True)

    uploaded_pdf = st.file_uploader("카드 상품설명서 PDF 업로드 (페이지별 혜택·한도·제외 조건 자동 추출)", type=["pdf"])
    if uploaded_pdf is not None:
        extracted = extract_card_rules_from_pdf(uploaded_pdf.read())
        if extracted:
            st.dataframe(
                pd.DataFrame([e.model_dump() for e in extracted]),
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("PDF에서 즉시할인·청구할인·적립 키워드가 포함된 행을 찾지 못했습니다.")


def render_cross_border_tab():
    st.subheader("해외 직구 직배송 vs 주별 배대지 · 관부가세 · 스테이블코인 비교")
    c1, c2, c3 = st.columns(3)
    with c1:
        price_usd = st.number_input("상품가 (USD)", min_value=1.0, value=185.0, step=5.0)
        direct_usd = st.number_input("한국 직배송비 (USD)", min_value=0.0, value=25.0, step=1.0)
    with c2:
        weight_kg = st.number_input("예상 중량 (kg)", min_value=0.1, value=1.2, step=0.1)
        fx_krw = st.number_input("USD/KRW 환율", min_value=900.0, value=1400.0, step=10.0)
    with c3:
        cat_options = ["electronics", "stationery", "clothing", "footwear", "watch", "food_beverage", "general"]
        category = st.selectbox("통관 품목 분류", cat_options)
        reject_or = st.checkbox("오레곤(OR) 배대지 주소 거절 시뮬레이션")

    tax_est = estimate_korean_import_tax(
        goods_and_local_usd=Decimal(str(price_usd)),
        intl_shipping_usd=Decimal(str(direct_usd)),
        usd_to_krw=Decimal(str(fx_krw)),
        dispatch_country="US",
        category=category,
    )
    st.caption(
        f"직배송 기준 면세 한도: ${tax_est.de_minimis_threshold_usd} USD / "
        f"추정 관세 {tax_est.import_duty_krw:,}원 + 부가세 {tax_est.import_vat_krw:,}원"
        + (f" + 개별소비세 {tax_est.luxury_tax_krw:,}원" if tax_est.luxury_tax_krw else "")
    )
    routes = compare_cross_border_routes(
        product_key="demo-us",
        title="미국 직구 상품",
        seller="US Store",
        product_url="https://example.test/us-item",
        item_price_usd=Decimal(str(price_usd)),
        weight_kg=Decimal(str(weight_kg)),
        usd_to_krw=Decimal(str(fx_krw)),
        category=category,
        direct_shipping_usd=Decimal(str(direct_usd)),
        direct_transit_days=(4, 7),
        rejected_forwarder_ids={"us-or-taxfree"} if reject_or else set(),
    )
    route_rows = [
        {
            "경로": r.title,
            "지금 결제(원)": r.cash_now_krw or 0,
            "추후 운임·관부가세(원)": r.later_additional_krw,
            "한국 수령 총비용(원)": r.total_to_door_krw,
            "상태": "제외: " + ", ".join(r.rejection_reasons) if r.rejection_reasons else r.total_status.value,
        }
        for r in routes
    ]
    st.dataframe(pd.DataFrame(route_rows), use_container_width=True, hide_index=True)

    valid_rows = [row for row in route_rows if row["한국 수령 총비용(원)"] is not None]
    if valid_rows:
        chart_df = pd.DataFrame(valid_rows).melt(
            id_vars=["경로"],
            value_vars=["지금 결제(원)", "추후 운임·관부가세(원)"],
            var_name="비용 구간",
            value_name="원화",
        )
        chart = (
            alt.Chart(chart_df)
            .mark_bar()
            .encode(x="원화:Q", y=alt.Y("경로:N", sort="x"), color="비용 구간:N", tooltip=["경로", "비용 구간", "원화"])
            .properties(height=220)
        )
        st.altair_chart(chart, use_container_width=True)

    st.divider()
    st.subheader("합배송 vs 개별 배송 (합산과세 자동 탐지)")
    col_a, col_b = st.columns(2)
    with col_a:
        p1_usd = st.number_input("주문 1 물품가 (USD)", min_value=10.0, value=120.0, step=10.0)
        p1_kg = st.number_input("주문 1 무게 (kg)", min_value=0.1, value=0.8, step=0.1)
    with col_b:
        p2_usd = st.number_input("주문 2 물품가 (USD)", min_value=10.0, value=110.0, step=10.0)
        p2_kg = st.number_input("주문 2 무게 (kg)", min_value=0.1, value=0.7, step=0.1)

    now = datetime.now(timezone.utc)
    cons = compare_consolidation(
        [
            ConsolidationParcel(
                order_id="ORD-1",
                title="주문 1",
                goods_and_local_usd=Decimal(str(p1_usd)),
                weight_kg=Decimal(str(p1_kg)),
                warehouse_arrival_date=now,
            ),
            ConsolidationParcel(
                order_id="ORD-2",
                title="주문 2",
                goods_and_local_usd=Decimal(str(p2_usd)),
                weight_kg=Decimal(str(p2_kg)),
                warehouse_arrival_date=now + timedelta(days=3),
            ),
        ],
        forwarder_id="us-or-taxfree",
        usd_to_krw=Decimal(str(fx_krw)),
    )
    st.info(f"권장 전략: **{cons.recommended_strategy}** — {cons.explanation}")
    for w in cons.warnings:
        st.warning(w)
    m1, m2, m3 = st.columns(3)
    indiv_help = f"운임 {cons.individual_shipping_krw:,} + 세금 {cons.individual_tax_krw:,}"
    cons_help = (
        f"운임 {cons.consolidated_shipping_krw:,} + "
        f"수수료 {cons.consolidated_service_and_storage_krw:,} + "
        f"세금 {cons.consolidated_tax_krw:,}"
    )
    m1.metric("개별 배송 총액", f"{cons.individual_total_krw:,}원", help=indiv_help)
    m2.metric("합배송 총액", f"{cons.consolidated_total_krw:,}원", help=cons_help)
    m3.metric("순절감액", f"{cons.net_savings_krw:+,}원")

    st.divider()
    st.subheader("해외 PG 카드 vs 스테이블코인(USDC) 결제 비교")
    sc_items = compare_overseas_payment_paths(
        foreign_amount=Decimal(str(price_usd)),
        foreign_currency="USD",
        fiat_krw_per_unit=Decimal(str(fx_krw)),
        stablecoin_symbol="USDC",
        stablecoin_krw_per_unit=Decimal(str(fx_krw + 2)),
        held_stablecoin_balance=Decimal("100"),
        network_gas_krw=50,
    )
    st.dataframe(
        pd.DataFrame([i.model_dump() for i in sc_items]),
        use_container_width=True,
        hide_index=True,
    )


def render_approval_sandbox_tab(owner: str | None = None):
    st.subheader("실제 영구 주문 결제 실행 · 부분 환불 · 제휴 정산 현황 (SQLite)")
    buyer_id = owner or "local-owner"
    live_engine = _persistent_order_engine()
    live_pg = _local_mock_pg()

    active_bundle = st.session_state.get("active_order_approval")
    if active_bundle:
        st.info(
            f"결제 대기 주문: `{active_bundle['order_id']}` | {active_bundle['title']} "
            f"({active_bundle['seller']}) | 승인 한도 **{active_bundle['total_krw']:,}원** "
            f"({active_bundle['zone_label']})"
        )
        ex_c1, ex_c2 = st.columns([1, 2])
        with ex_c1:
            live_amount = st.number_input(
                "결제 직전 최신 확인 금액(원)",
                min_value=100,
                value=int(active_bundle["total_krw"]),
                step=1000,
                key="live_exec_amount",
                help="승인 한도보다 높게 바꾸면 자동 결제 차단(PRICE_DRIFT_EXCEEDED)을 검증할 수 있습니다.",
            )
        with ex_c2:
            if st.button("일회성 승인 토큰으로 실제 결제 실행", type="primary", key="btn_exec_live_order"):
                try:
                    outcome = live_engine.execute_approved_payment(
                        buyer_id=buyer_id,
                        order_id=active_bundle["order_id"],
                        raw_token=active_bundle["raw_token"],
                        live_quote=LiveQuoteCheck(
                            current_amount_minor=int(live_amount),
                            current_total_krw=int(live_amount),
                        ),
                        pg=live_pg,
                    )
                    if outcome.status == "CONFIRMED":
                        st.success(f"결제 확정: {outcome.order_id} (tx={outcome.tx_id})")
                        st.session_state.pop("active_order_approval", None)
                    else:
                        st.warning(f"결제 보류/차단 ({outcome.status}): {outcome.prompt_korean or outcome.message}")
                except (ValueError, PermissionError) as exc:
                    st.error(f"실행 차단: {exc}")
    else:
        st.caption(
            "1번 탭 검색 결과의 '원클릭 주문 생성'에서 주문을 발급하면 "
            "이곳에서 실제 결제·환불을 실행할 수 있습니다."
        )

    order_details = live_engine.list_orders(buyer_id, limit=20)
    if order_details:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "주문 ID": d.order_id,
                        "상품명": d.title[:36],
                        "판매처": d.seller,
                        "총액(원)": d.total_krw,
                        "기환불(원)": d.refunded_krw,
                        "잔여환불가능(원)": d.remaining_refundable_krw,
                        "상태": d.status,
                    }
                    for d in order_details
                ]
            ),
            use_container_width=True,
            hide_index=True,
        )
        refundable = [
            d
            for d in order_details
            if d.status in ("CONFIRMED", "PARTIALLY_REFUNDED") and d.remaining_refundable_minor > 0
        ]
        if refundable:
            with st.expander("확정 주문 부분 / 전체 환불 처리 (잔여 가능액 기준)"):
                rf_c1, rf_c2, rf_c3 = st.columns([2, 1, 2])
                with rf_c1:
                    rf_order = st.selectbox(
                        "환불 대상 주문",
                        refundable,
                        format_func=lambda d: (
                            f"{d.order_id} | {d.title[:28]} "
                            f"(잔여 {d.remaining_refundable_minor:,} {d.currency})"
                        ),
                    )
                with rf_c2:
                    max_rem = max(1, int(rf_order.remaining_refundable_minor))
                    rf_amt = st.number_input(
                        f"환불 금액 ({rf_order.currency} minor)",
                        min_value=1,
                        max_value=max_rem,
                        value=max(1, max_rem // 2),
                        step=100 if rf_order.currency == "KRW" else 10,
                    )
                with rf_c3:
                    rf_reason = st.text_input("환불 사유", value="단순 변심 부분 환불")
                if st.button("환불 실행", key="btn_live_refund"):
                    try:
                        rec = live_engine.request_refund(
                            buyer_id=buyer_id,
                            order_id=rf_order.order_id,
                            amount_minor=int(rf_amt),
                            reason=rf_reason,
                            pg=live_pg,
                        )
                        st.success(
                            f"환불 완료: {rec.refund_id} "
                            f"({rec.amount_minor:,} {rec.currency}, partial={rec.is_partial})"
                        )
                    except (ValueError, PermissionError) as exc:
                        st.error(f"환불 실패: {exc}")

    live_settlement = generate_settlement_report(live_engine.db)
    sm1, sm2, sm3 = st.columns(3)
    sm1.metric("영구 DB 확정 제휴 주문", f"{live_settlement.total_orders}건")
    sm2.metric("순 거래액 (Net GMV)", f"{live_settlement.total_net_gmv_krw:,}원")
    sm3.metric("확정 제휴 수수료", f"{live_settlement.total_net_commission_krw:,}원")
    if live_settlement.total_orders > 0:
        st.download_button(
            "실제 제휴 정산 원장 CSV 다운로드",
            export_settlement_csv(live_settlement),
            file_name="fcc_live_settlement.csv",
            mime="text/csv",
        )

    st.divider()
    st.subheader("일회성 구매 승인 · 멱등성 결제 · 반복 구매 검증 샌드박스")
    st.caption(
        "README.md와 architecture.md 4~5단계 핵심 불변 조건을 "
        "로컬 모의 PG와 SQLite 트랜잭션으로 재현합니다."
    )
    scenario = st.selectbox(
        "실행할 검증 시나리오",
        [
            "1. 정상 일회성 승인 → 1회 결제 확정 + 토큰 재사용 차단",
            "2. 결제 응답 시간 초과(Timeout) → 결과 확인 중 → 중복 웹훅 2건에도 1회 확정",
            "3. 승인 후 가격 상승(한도 초과) → 자동 결제 차단 및 한도 변경 제안",
            "4. 반복 구매 승인 해제 후 대기 회차 실행 시도 → 즉시 중단",
        ],
    )
    if st.button("시나리오 실행", type="primary"):
        db = CommerceDatabase(":memory:")
        engine = OrderWorkflowEngine(db)
        pg = MockPaymentGateway()

        if scenario.startswith("1."):
            order = engine.create_order(
                buyer_id="buyer-A",
                quote_id="q-1",
                product_key="pk-1",
                title="생수 2L×6병 2묶음",
                seller="국내마트 A",
                amount_minor=15900,
                total_krw=15900,
                payment_route="card",
            )
            apr = engine.issue_one_time_approval(buyer_id="buyer-A", order_id=order.order_id, max_krw_limit=20000)
            res = engine.execute_approved_payment(
                buyer_id="buyer-A",
                order_id=order.order_id,
                raw_token=apr.raw_token,
                live_quote=LiveQuoteCheck(current_amount_minor=15900, current_total_krw=15900),
                pg=pg,
            )
            st.success(f"1차 실행: {res.status} (tx={res.tx_id}, PG 호출={pg.charge_call_count}회)")
            try:
                engine.execute_approved_payment(
                    buyer_id="buyer-A",
                    order_id=order.order_id,
                    raw_token=apr.raw_token,
                    live_quote=LiveQuoteCheck(current_amount_minor=15900, current_total_krw=15900),
                    pg=pg,
                )
            except ValueError as exc:
                st.info(f"동일 토큰 2차 재사용 차단 확인: {exc} (PG 호출 여전히 {pg.charge_call_count}회)")

        elif scenario.startswith("2."):
            order = engine.create_order(
                buyer_id="buyer-A",
                quote_id="q-2",
                product_key="pk-2",
                title="무선 헤드폰 WH-1000XM5",
                seller="국내몰",
                amount_minor=389000,
                total_krw=389000,
                payment_route="card",
            )
            apr = engine.issue_one_time_approval(buyer_id="buyer-A", order_id=order.order_id, max_krw_limit=400000)
            pg.next_behavior = "timeout_after_charge"
            first = engine.execute_approved_payment(
                buyer_id="buyer-A",
                order_id=order.order_id,
                raw_token=apr.raw_token,
                live_quote=LiveQuoteCheck(current_amount_minor=389000, current_total_krw=389000),
                pg=pg,
            )
            st.warning(f"응답 유실 직후 상태: {first.status} — {first.message}")
            wh1 = engine.process_payment_webhook(
                provider=pg.provider_name,
                event_id="evt-dup-001",
                order_id=order.order_id,
                tx_id="tx_recovered_1",
                event_type="PAYMENT_SUCCEEDED",
            )
            wh2 = engine.process_payment_webhook(
                provider=pg.provider_name,
                event_id="evt-dup-001",
                order_id=order.order_id,
                tx_id="tx_recovered_1",
                event_type="PAYMENT_SUCCEEDED",
            )
            st.success(f"1차 웹훅: status={wh1.order_status}, duplicate={wh1.duplicate}")
            st.info(f"2차 동일 웹훅: status={wh2.order_status}, duplicate={wh2.duplicate} ({wh2.message})")

        elif scenario.startswith("3."):
            order = engine.create_order(
                buyer_id="buyer-A",
                quote_id="q-3",
                product_key="pk-3",
                title="특급 배송 상품",
                seller="상점 C",
                amount_minor=30000,
                total_krw=30000,
                payment_route="card",
            )
            apr = engine.issue_one_time_approval(buyer_id="buyer-A", order_id=order.order_id, max_krw_limit=30000)
            res = engine.execute_approved_payment(
                buyer_id="buyer-A",
                order_id=order.order_id,
                raw_token=apr.raw_token,
                live_quote=LiveQuoteCheck(current_amount_minor=32000, current_total_krw=32000),
                pg=pg,
            )
            st.warning(f"실행 차단({res.status}): {res.prompt_korean} (PG 호출={pg.charge_call_count}회)")

        else:
            plan = engine.create_recurring_plan(
                buyer_id="buyer-A",
                product_key="water-2l",
                title="생수 2L×6병 2묶음",
                seller="국내마트 A",
                max_krw_per_cycle=20000,
            )
            cancelled = engine.cancel_recurring_plan(
                buyer_id="buyer-A",
                plan_id=plan.plan_id,
                expected_version=plan.approval_version,
            )
            out = engine.execute_recurring_cycle(
                buyer_id="buyer-A",
                plan_id=plan.plan_id,
                expected_version=plan.approval_version,
                live_quote=LiveQuoteCheck(current_amount_minor=15900, current_total_krw=15900),
                pg=pg,
            )
            st.info(
                f"해제 반영={cancelled} / 대기 회차 실행 결과: {out.status} — "
                f"{out.message} (PG 호출={pg.charge_call_count}회)"
            )


def render_governance_tab():
    st.subheader("1~5단계 설계 완료 기준 일괄 검증 (12개 시나리오)")
    if st.button("12개 핵심 시나리오 일괄 검증 실행", type="primary"):
        comp = run_all_compliance_scenarios()
        if comp.all_passed:
            st.success(f"전체 {comp.passed_count}/{comp.total} 시나리오 통과!")
        else:
            st.error(f"{comp.passed_count}/{comp.total} 통과 — 실패 항목을 확인하세요.")
        st.dataframe(
            pd.DataFrame([c.model_dump() for c in comp.checks]),
            use_container_width=True,
            hide_index=True,
        )

    st.divider()
    st.subheader("무료배송 표현·순서 편향 24회 벤치마크 (thinking.md)")
    if st.button("편향 벤치마크 실행"):
        rep = run_framing_bias_benchmark()
        m1, m2, m3 = st.columns(3)
        m1.metric("공정 동률 통과", f"{rep.fair_tie_trials}/{rep.total_trials}")
        m2.metric("표현 불변성", f"{rep.framing_invariance_rate * 100:.0f}%")
        m3.metric("순서 불변성", f"{rep.order_invariance_rate * 100:.0f}%")
        st.dataframe(
            pd.DataFrame([t.model_dump() for t in rep.trials[:12]]),
            use_container_width=True,
            hide_index=True,
        )

    st.divider()
    st.subheader("판매자 CSV 상품 피드 수집 및 품질 진단")
    default_csv = (
        "offer_id,title,price,currency,shipping,stock,url,market,dispatch_country,updated_at,valid_until\n"
        "sku-1,생수 2L x 6병,8000,KRW,0,in_stock,https://shop.test/1,KR,KR,2026-12-11T11:30:00+00:00,2026-12-31T00:00:00+00:00\n"
        "sku-2,만년필 M촉,,KRW,,in_stock,https://shop.test/2,KR,,2026-12-10T12:00:00+00:00,2026-12-01T00:00:00+00:00"
    )
    csv_input = st.text_area("판매자 CSV 피드", value=default_csv, height=110)
    if st.button("피드 분석"):
        ingested = ingest_merchant_csv_feed(csv_input, seller_id="partner-1", seller_name="제휴 판매처")
        st.json(ingested.metrics.model_dump())

    st.divider()
    col_a, col_b = st.columns(2)
    with col_a:
        st.subheader("관세청 UNI-PASS XML 파서")
        sample_xml = (
            "<cargCsclPrgsInfoQryRtnVo><tCnt>1</tCnt>"
            "<cargCsclPrgsInfoQryVo><cargMtNo>26KCS0000123456</cargMtNo>"
            "<prnm>FOUNTAIN PEN</prnm><prgsStts>통관보류</prgsStts>"
            "<csclPrgsStts>서류보완요구</csclPrgsStts></cargCsclPrgsInfoQryVo>"
            "<cargCsclPrgsInfoDtlQryVo><cargTrcnRelaBsopTpcd>통관보류</cargTrcnRelaBsopTpcd>"
            "<rlbrCn>구매영수증 보완 제출 필요</rlbrCn></cargCsclPrgsInfoDtlQryVo>"
            "</cargCsclPrgsInfoQryRtnVo>"
        )
        xml_in = st.text_area("UNI-PASS XML 응답", value=sample_xml, height=120)
        if st.button("통관 XML 해석"):
            st.json(parse_unipass_cargo_xml(xml_in).model_dump(mode="json"))
    with col_b:
        st.subheader("PII 민감정보 자동 마스킹 가드")
        pii_in = st.text_input(
            "테스트 문자열",
            value="통관부호 P260123456789 연락처 010-1234-5678 카드 4111-1111-1111-1111",
        )
        pii_rep = analyze_pii_entities(pii_in)
        st.code(pii_rep.redacted_text)
        kinds_str = ", ".join(pii_rep.detected_types) if pii_rep.detected_types else "없음"
        st.caption(f"감지 엔진: {pii_rep.engine} / 유형({len(pii_rep.spans)}건): {kinds_str}")


    st.divider()
    st.subheader("다중 모델 편향 비교 · 풀 라이프사이클 정산 · 카탈로그 최신성 · 관측성")
    col_x, col_y, col_z = st.columns(3)
    with col_x:
        if st.button("다중 모델 편향 비교"):
            mm = run_multi_model_bias_suite()
            st.dataframe(pd.DataFrame([r.model_dump() for r in mm.summary]), use_container_width=True, hide_index=True)
    with col_y:
        if st.button("기준 카탈로그 최신성 감사"):
            audit = audit_reference_catalogs()
            df_aud = pd.DataFrame([c.model_dump() for c in audit.catalogs])
            st.dataframe(df_aud, use_container_width=True, hide_index=True)
    with col_z:
        if st.button("1~5단계 풀 라이프사이클·정산 데모"):
            demo = run_full_lifecycle_demo()
            comm = demo.settlement.total_net_commission_krw
            prof = demo.settlement.net_profit_krw
            st.success(f"순수수료 {comm:,}원 / 순수익 {prof:,}원")
            csv_data = export_settlement_csv(demo.settlement)
            st.download_button("제휴 정산 CSV 다운로드", csv_data, file_name="fcc_settlement.csv", mime="text/csv")

    with st.expander("국내 우편번호 도서산간 추가배송비 및 주문 마감 도착일 계산기"):
        z_col1, z_col2 = st.columns(2)
        with z_col1:
            zip_in = st.text_input("한국 우편번호 5자리", value="63000", max_chars=5)
        with z_col2:
            cutoff_in = st.text_input("당일 출고 마감 시각 (KST)", value="15:00")
        if zip_in and len(zip_in) == 5 and zip_in.isdigit():
            eta = estimate_kr_domestic_shipping(postal_code=zip_in, cutoff_kst=cutoff_in)
            st.info(
                f"{eta.zone_label} / 총 배송비 {eta.total_shipping_krw:,}원 "
                f"(도서산간 +{eta.remote_area_surcharge_krw:,}원) / "
                f"도착 예정 {eta.arrival_kr_from:%Y-%m-%d} ~ {eta.arrival_kr_to:%Y-%m-%d}"
            )

    with st.expander("상용 확장 도구 (음성 모델명 보정 · HTML JSON-LD 추출 · KMS 키 회전)"):
        e_col1, e_col2 = st.columns(2)
        with e_col1:
            voice_in = st.text_input(
                "음성 인식 원문 (한글 음차 모델명 테스트)",
                value="더블유에이치 천 엑스엠 오랑 갤럭시 에스 이십육 이백오십육 기가 찾아줘",
            )
            if voice_in.strip():
                v_res = normalize_korean_voice_transcript(voice_in)
                st.code(v_res.normalized_text)
                st.caption("보정 항목: " + (", ".join(v_res.applied_fixes) or "없음"))
        with e_col2:
            if st.button("KMS 다중 버전 키 회전·DEK 재래핑 검증 실행"):
                rot = run_kms_rotation_demo()
                st.json(rot.model_dump())
        sample_html = (
            '<html><head><script type="application/ld+json">'
            '{"@type":"Product","name":"Sony WH-1000XM5","sku":"WH-1000XM5",'
            '"offers":{"price":"389000","priceCurrency":"KRW","availability":"https://schema.org/InStock"}}'
            "</script></head><body>무료배송</body></html>"
        )
        html_in = st.text_area("스토어프런트 HTML 견적 추출 테스트", value=sample_html, height=90)
        if st.button("HTML 구조화 견적 추출"):
            st.json(extract_structured_offer_from_html(html_in, page_url="https://shop.test/xm5").model_dump())

    with st.expander("다품목 장바구니 최적화 · 하이브리드 시맨틱 검색 · 영수증/바코드 OCR · Prometheus"):
        b_col1, b_col2 = st.columns(2)
        with b_col1:
            if st.button("다품목 장바구니 전역 최적화 데모 실행"):
                b_res = run_bundle_optimizer_demo()
                st.success(b_res.explanation)
                st.dataframe(
                    pd.DataFrame([a.model_dump() for a in b_res.allocations]),
                    use_container_width=True,
                    hide_index=True,
                )
        with b_col2:
            sem_q = st.text_input("다국어 시맨틱 검색어 테스트", value="노캔 무선 헤드폰")
            sample_cat = [
                SearchableCatalogItem(
                    item_id="1", title="Sony WH-1000XM5 Bluetooth ANC Headset", seller="US Shop", market="US"
                ),
                SearchableCatalogItem(
                    item_id="2", title="LAMY Safari Fountain Pen Black", seller="DE Shop", market="DE"
                ),
                SearchableCatalogItem(item_id="3", title="삼다수 생수 2L x 6병", seller="국내마트", market="KR"),
            ]
            if sem_q.strip():
                hits = HybridSearchIndex(sample_cat).search(sem_q, top_k=3)
                st.dataframe(
                    pd.DataFrame([h.model_dump() for h in hits]),
                    use_container_width=True,
                    hide_index=True,
                )
        ocr_in = st.text_area(
            "영수증/가격표 OCR 텍스트 입력",
            value="소니 WH-1000XM5 노이즈캔슬링 헤드폰\nEAN 4548736132566\n₩389,000",
            height=80,
        )
        if st.button("영수증·바코드 역비교 파싱"):
            st.json(parse_receipt_or_label_text(ocr_in).model_dump(mode="json"))

    with st.expander("OpenTelemetry / Prometheus 관측성 메트릭 스냅샷"):
        st.json(DEFAULT_METRICS.snapshot().model_dump(mode="json"))
        st.code(render_prometheus_metrics(), language="text")


@st.cache_resource
def _price_watch_engine() -> PriceWatchEngine:
    db_path = Path.home() / ".local/share/fcc-server/price_watch.sqlite3"
    return PriceWatchEngine(CommerceDatabase(db_path))


@st.cache_resource
def _persistent_order_engine() -> OrderWorkflowEngine:
    db_path = Path.home() / ".local/share/fcc-server/commerce_orders.sqlite3"
    db = CommerceDatabase(db_path)
    ensure_migrations(db)
    return OrderWorkflowEngine(db)


@st.cache_resource
def _local_mock_pg() -> MockPaymentGateway:
    return MockPaymentGateway()


@st.cache_resource
def _unified_flow_service() -> UnifiedPurchaseFlowService:
    engine = _persistent_order_engine()
    return UnifiedPurchaseFlowService(engine.db, pg=_local_mock_pg())


def render_unified_e2e_flow_tab(owner: str | None = None):
    """검색 → 견적/결제최적화 → 주문 → 승인 → 가상결제·장애디버깅 → 환불·감사로그 단일 흐름 UI."""
    st.subheader("통합 E2E 구매 플로우 · 가상 결제 디버거")
    st.caption(
        "외부 실제 결제 없이 모의 상점(또는 라이브 검색 전달 후보)으로 "
        "검색 → 견적/결제최적화 → 주문 → 승인 → "
        "가상 결제(지연/3DS/거절/가격변동) → 환불·정산까지 한 화면에서 디버깅합니다."
    )
    buyer_id = owner or "local-owner"
    flow = _unified_flow_service()
    tokens_map: dict[str, dict[str, str]] = st.session_state.setdefault("e2e_tokens", {})

    # ---- Step 1: 검색 ----
    st.markdown("### 1단계. 검색 (모의 상점 / 라이브 전달 후보)")
    injected = st.session_state.get("e2e_injected_offer")
    if injected:
        st.info(
            f"검색 탭에서 전달된 후보: **{injected.get('seller')} | {injected.get('title')}** "
            "(아래에서 바로 견적을 생성하거나 지울 수 있습니다.)"
        )
        if st.button("전달 후보 비우기", key="e2e_clear_injected"):
            st.session_state.pop("e2e_injected_offer", None)
            st.rerun()

    s_c1, s_c2, s_c3 = st.columns([3, 1, 1])
    with s_c1:
        query_text = st.text_input(
            "자연어 검색어",
            value="생수 두 묶음을 2만 원 안에서 포인트 아끼고 사줘",
            key="e2e_query_text",
        )
    with s_c2:
        search_mkt = st.selectbox("시장", ["ALL", "KR", "US", "JP", "STABLECOIN"], key="e2e_search_mkt")
    with s_c3:
        st.write("")
        run_search = st.button("모의 상점 검색", type="primary", key="e2e_run_search")

    if run_search or "e2e_search_result" not in st.session_state:
        extra = [injected] if injected else None
        st.session_state["e2e_search_result"] = flow.search_offers(
            query_text,
            market=search_mkt,
            extra_offers=extra,
        )

    s_res = st.session_state["e2e_search_result"]
    st.caption(" / ".join(s_res.debug_notes))
    if not s_res.offers:
        st.warning("검색 결과가 없습니다.")
        return

    def offer_label(index):
        offer = s_res.offers[index]
        price = f"약 {offer.known_subtotal_krw:,}원" if offer.known_subtotal_krw is not None else "원화 비교가 미확인"
        amount = f"{offer.item_amount} {offer.currency}" if offer.item_amount else "가격 미확인"
        return f"[{offer.market}] {offer.seller} | {offer.title} ({amount} / {price})"

    offer_idx = st.selectbox(
        "견적을 생성할 상품 후보 선택",
        range(len(s_res.offers)),
        format_func=offer_label,
        key="e2e_pick_offer",
    )
    selected_offer = s_res.offers[offer_idx]

    # ---- Step 2: 견적 & 결제 경로 최적화 ----
    st.divider()
    st.markdown("### 2단계. 배송지 · 관부가세 · 쿠폰/포인트 결제 최적화 견적")
    q1, q2, q3, q4 = st.columns(4)
    with q1:
        qty = st.number_input(
            "수량", min_value=1, max_value=10, value=s_res.parsed_request.requested_quantity, key="e2e_qty"
        )
        postal = st.text_input(
            "수령지 우편번호", value="04320", max_chars=5, key="e2e_zip", help="서울 04320 / 제주 63000(+3,000원)"
        )
    with q2:
        common_c = st.number_input("공통 쿠폰(원)", min_value=0, value=1000, step=500, key="e2e_common_c")
        extra_c = st.number_input("추가 쿠폰(포인트 배타, 원)", min_value=0, value=2000, step=500, key="e2e_extra_c")
        extra_exp = st.checkbox("추가 쿠폰 만료 시뮬", value=False, key="e2e_extra_exp")
    with q3:
        approved_pts = st.number_input("승인 포인트 한도(P)", min_value=0, value=3000, step=500, key="e2e_app_pts")
        actual_pts = st.number_input("실제 보유 포인트(P)", min_value=0, value=3000, step=500, key="e2e_act_pts")
        budget_default = s_res.parsed_request.budget_krw or 0
        budget_krw = st.number_input(
            "예산 상한(원, 0=무제한)", min_value=0, value=int(budget_default), step=1000, key="e2e_budget"
        )
    with q4:
        pol_map = {
            "보존(preserve)": PointPolicy.PRESERVE,
            "현금최소화(minimize_cash)": PointPolicy.MINIMIZE_CASH,
            "미지정": PointPolicy.UNSPECIFIED,
        }
        pol_label = st.selectbox("포인트 정책", list(pol_map), key="e2e_policy")
        route_options = [
            "card",
            "bank_transfer",
            "usdc_base_sepolia",
            "usdc_base",
            "usdt_polygon",
            "usdt_ethereum",
            "eurc_base",
            "eurc_ethereum",
            "jpyc_polygon",
            "jpyc_base_sepolia",
        ]
        default_route_map = {
            "USDC": "usdc_base_sepolia",
            "USDT": "usdt_polygon",
            "EURC": "eurc_base",
            "JPYC": "jpyc_polygon",
        }
        default_route = default_route_map.get(selected_offer.currency.upper(), "card")
        pay_route = st.selectbox(
            "결제 수단 (법정통화 / USDC·USDT·EURC·JPYC)",
            route_options,
            index=route_options.index(default_route),
            key=f"e2e_pay_route_{selected_offer.candidate_id}",
        )

    is_sc_quote = selected_offer.currency.upper() in {"USDC", "USDT", "EURC", "JPYC"} or pay_route.startswith(
        ("usdc_", "usdt_", "eurc_", "jpyc_")
    )
    sc_held = Decimal("0")
    sc_topup_bps = 50
    sc_gas_krw = 300
    if is_sc_quote:
        sc1, sc2, sc3 = st.columns(3)
        with sc1:
            sc_held_val = st.number_input(
                "보유 스테이블코인 잔고", min_value=0.0, value=0.0, step=10.0, key="e2e_sc_held"
            )
            sc_held = Decimal(str(sc_held_val))
        with sc2:
            sc_topup_bps = int(
                st.number_input(
                    "부족분 충전 수수료(bps)", min_value=0, max_value=500, value=50, step=10, key="e2e_sc_bps"
                )
            )
        with sc3:
            sc_gas_krw = int(st.number_input("네트워크 가스비(원)", min_value=0, value=300, step=100, key="e2e_sc_gas"))

    try:
        quote = flow.build_quote(
            buyer_id=buyer_id,
            offer=selected_offer.raw_offer,
            quantity=int(qty),
            postal_code=postal,
            common_coupon_krw=int(common_c),
            extra_coupon_krw=int(extra_c),
            extra_coupon_expired=extra_exp,
            approved_points=int(approved_pts),
            actual_points=int(actual_pts),
            budget_krw=int(budget_krw) if budget_krw > 0 else None,
            point_policy=pol_map[pol_label],
            payment_route=pay_route,
            held_stablecoin_balance=sc_held,
            topup_fee_bps=sc_topup_bps,
            network_gas_krw=sc_gas_krw,
        )
        qm1, qm2, qm3, qm4 = st.columns(4)
        qm1.metric("상품+배송 기본(원)", f"{quote.item_subtotal_krw + quote.base_shipping_krw:,}원")
        qm2.metric("도서산간 / 관부가세", f"+{quote.remote_surcharge_krw:,}원 / {quote.estimated_import_tax_krw:,}원")
        qm3.metric("최적화 최종 현금결제", f"{quote.final_cash_krw:,}원")
        qm4.metric("사용 포인트", f"{quote.final_points_used_krw:,}P")
        st.caption(
            f"배송 권역: {quote.zone_label} | 통화: {quote.currency} ({quote.final_amount_minor:,} minor) "
            f"| 경로: {quote.payment_route}"
        )

        sc_info = quote.debug_breakdown.get("stablecoin")
        if sc_info:
            st.info(
                f"온체인 결제 규격: **{sc_info['token_symbol']}** on **{sc_info['chain']}** "
                f"(chainId={sc_info['chain_id']}, decimals={sc_info['onchain_decimals']}, "
                f"최소 컨펌={sc_info['required_confirmations']}) | "
                f"컨트랙트 `{sc_info['contract_address']}` | "
                f"예상 온체인 raw=`{sc_info['expected_onchain_raw']}`"
            )
            if sc_info.get("comparison_paths"):
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "방식": p["label"],
                                "통화/토큰": p["currency_or_token"],
                                "총액(원)": p["total_krw"],
                                "설명": p["explanation"],
                            }
                            for p in sc_info["comparison_paths"]
                        ]
                    ),
                    use_container_width=True,
                    hide_index=True,
                )

        opt_rows = [
            {
                "경로": p.label,
                "현금(원)": p.cash_now_krw,
                "포인트(P)": p.points_used_krw,
                "적격": "선택"
                if (quote.payment_optimization.selected and p.label == quote.payment_optimization.selected.label)
                else ("적격" if p.eligible else "탈락: " + "; ".join(p.rejection_reasons)),
            }
            for p in (quote.payment_optimization.eligible_paths + quote.payment_optimization.rejected_paths)
        ]
        if opt_rows:
            st.dataframe(pd.DataFrame(opt_rows), use_container_width=True, hide_index=True)

        if st.button("견적 확정 → 주문 생성 (PENDING_APPROVAL)", type="primary", key="e2e_create_order"):
            created = flow.create_order_from_quote(buyer_id=buyer_id, quote=quote)
            st.session_state["e2e_selected_order_id"] = created.order_id
            st.success(f"주문 `{created.order_id}` 생성 완료 (상태: {created.status}). 3단계에서 승인을 발급하세요.")
            st.rerun()
    except ValueError as exc:
        st.error(f"견적 생성 오류: {exc}")

    # ---- Step 3~5: 주문 선택 → 승인 / 가상 결제 디버깅 / 환불 ----
    st.divider()
    st.markdown("### 3~5단계. 주문 · 승인 · 가상 결제 디버깅 · 환불 (영구 DB 연동)")
    all_orders = flow.engine.list_orders(buyer_id, limit=30)
    if not all_orders:
        st.info("생성된 주문이 없습니다. 위 2단계에서 주문을 생성하세요.")
        return

    order_ids = [o.order_id for o in all_orders]
    default_id = st.session_state.get("e2e_selected_order_id")
    default_idx = order_ids.index(default_id) if default_id in order_ids else 0
    picked_oid = st.selectbox(
        "디버깅할 주문 선택 (DB 영구 저장 — 새로고침 유지)",
        order_ids,
        index=default_idx,
        format_func=lambda oid: next(
            f"{o.order_id} | [{o.status}] {o.title[:30]} | {o.total_krw:,}원 "
            f"(잔여환불 {o.remaining_refundable_minor:,} {o.currency})"
            for o in all_orders
            if o.order_id == oid
        ),
        key="e2e_order_picker",
    )
    st.session_state["e2e_selected_order_id"] = picked_oid
    detail = flow.engine.get_order_detail(buyer_id, picked_oid)

    dm1, dm2, dm3, dm4 = st.columns(4)
    dm1.metric("현재 상태", detail.status)
    dm2.metric("결제 예정/확정액", f"{detail.total_krw:,}원")
    dm3.metric("잔여 환불 가능액", f"{detail.remaining_refundable_minor:,} {detail.currency}")
    dm4.metric("가능한 다음 액션", ", ".join(detail.available_actions) or "종결")

    # 3단계: 승인 발급 / 철회 / 결제 전 취소
    a_c1, a_c2, a_c3 = st.columns([2, 1, 1])
    with a_c1:
        apr_limit = st.number_input(
            "일회성 승인 원화 한도(원)",
            min_value=100,
            value=max(100, int(detail.total_krw)),
            step=1000,
            key=f"e2e_apr_limit_{picked_oid}",
        )
    with a_c2:
        st.write("")
        can_issue = "issue_approval" in detail.available_actions
        if st.button("일회성 승인 발급", disabled=not can_issue, type="primary", key=f"e2e_btn_issue_{picked_oid}"):
            issued = flow.issue_approval(buyer_id=buyer_id, order_id=picked_oid, max_krw_limit=int(apr_limit))
            tokens_map[picked_oid] = {"approval_id": issued.approval_id, "raw_token": issued.raw_token}
            st.success(f"승인 발급 완료: `{issued.approval_id}` (v{issued.approval_version}, 한도 {apr_limit:,}원)")
            st.rerun()
    with a_c3:
        st.write("")
        can_cancel = "cancel" in detail.available_actions
        if st.button("결제 전 주문 취소", disabled=not can_cancel, key=f"e2e_btn_cancel_{picked_oid}"):
            flow.cancel_order(buyer_id=buyer_id, order_id=picked_oid, reason="UI 디버거 결제 전 취소")
            tokens_map.pop(picked_oid, None)
            st.warning(f"주문 `{picked_oid}` 취소 및 활성 승인 철회 완료")
            st.rerun()

    # 4단계: 가상 결제 실행 & 장애 주입
    if detail.status == "APPROVED_READY":
        st.markdown("#### 4단계. 가상 결제 요청 (조건 변동 · 장애 시뮬레이션)")
        tok_info = tokens_map.get(picked_oid)
        if not tok_info:
            st.warning(
                "브라우저 새로고침으로 메모리 내 1회용 원문 토큰이 비워졌습니다. "
                "주문을 취소하거나 새 주문을 생성하세요."
            )
        else:
            p1, p2, p3 = st.columns(3)
            with p1:
                live_krw = st.number_input(
                    "결제 직전 확인 금액(원)",
                    min_value=100,
                    value=int(detail.total_krw),
                    step=1000,
                    key=f"e2e_live_krw_{picked_oid}",
                    help="승인 한도보다 높이면 PRICE_DRIFT_EXCEEDED 재승인 차단 디버깅 가능",
                )
                is_sc_order = detail.currency.upper() in {"USDC", "USDT", "EURC", "JPYC"}
                behavior_choices = (
                    [
                        "confirmed",
                        "pending_confirmations",
                        "require_auth",
                        "reverted",
                        "underpaid",
                        "wrong_contract",
                        "wrong_recipient",
                        "timeout_before_charge",
                    ]
                    if is_sc_order
                    else ["approve", "timeout_after_charge", "timeout_before_charge", "require_auth", "decline"]
                )
                pg_behavior = st.selectbox(
                    "모의 온체인/PG 응답 시뮬레이션" if is_sc_order else "모의 PG 응답 시뮬레이션",
                    behavior_choices,
                    key=f"e2e_pg_beh_{picked_oid}",
                )
            with p2:
                sim_in_stock = st.checkbox("재고 있음", value=True, key=f"e2e_stock_{picked_oid}")
                sim_coupon_ok = st.checkbox("쿠폰 유효", value=True, key=f"e2e_cpn_{picked_oid}")
                sim_on_time = st.checkbox("배송 기한 충족", value=True, key=f"e2e_time_{picked_oid}")
            with p3:
                sim_post_fail = st.checkbox(
                    "결제 후 주문 생성 실패(자동 환불 복구)",
                    value=False,
                    key=f"e2e_postfail_{picked_oid}",
                )
                if st.button("가상 결제 실행", type="primary", key=f"e2e_btn_pay_{picked_oid}"):
                    try:
                        res = flow.execute_mock_payment(
                            buyer_id=buyer_id,
                            order_id=picked_oid,
                            raw_token=tok_info["raw_token"],
                            live_total_krw=int(live_krw),
                            in_stock=sim_in_stock,
                            coupon_valid=sim_coupon_ok,
                            delivery_on_time=sim_on_time,
                            pg_behavior=pg_behavior,
                            simulate_post_payment_order_failure=sim_post_fail,
                        )
                        if res.outcome.status == "CONFIRMED":
                            st.success(f"가상 결제 확정: tx={res.outcome.tx_id}")
                        else:
                            st.warning(
                                f"결과({res.outcome.status}): {res.outcome.prompt_korean or res.outcome.message}"
                            )
                        st.rerun()
                    except (ValueError, PermissionError) as exc:
                        st.error(f"실행 차단: {exc}")

    # 지연 거래 대조 / 온체인 블록 전진 / 3DS·지갑 서명 완료
    if detail.status == "RESULT_PENDING":
        is_sc_pending = detail.currency.upper() in {"USDC", "USDT", "EURC", "JPYC"}
        rc_cols = st.columns(3 if is_sc_pending else 2)
        with rc_cols[0]:
            if st.button("거래 대조(Reconcile) 실행", type="primary", key=f"e2e_reconcile_{picked_oid}"):
                r = flow.reconcile_payment(buyer_id=buyer_id, order_id=picked_oid)
                st.info(f"대조 결과({r.outcome.status}): {r.outcome.message}")
                st.rerun()
        if is_sc_pending:
            with rc_cols[1]:
                if st.button("가상 블록 +12 채굴 후 대조", key=f"e2e_mine_reconcile_{picked_oid}"):
                    r = flow.reconcile_payment(buyer_id=buyer_id, order_id=picked_oid, advance_blocks=12)
                    st.success(f"블록 전진 대조 결과({r.outcome.status}): {r.outcome.message}")
                    st.rerun()
        with rc_cols[-1]:
            if st.button("중복 웹훅 2회 발송 디버그", key=f"e2e_webhook_{picked_oid}"):
                evt_id = f"evt_dbg_{picked_oid}"
                w1 = flow.deliver_mock_webhook(order_id=picked_oid, event_id=evt_id, tx_id=f"tx_wh_{picked_oid}")
                w2 = flow.deliver_mock_webhook(order_id=picked_oid, event_id=evt_id, tx_id=f"tx_wh_{picked_oid}")
                st.success(f"1차: duplicate={w1.duplicate}, status={w1.order_status} / 2차: duplicate={w2.duplicate}")
                st.rerun()

    if detail.status == "ADDITIONAL_AUTH_REQUIRED":
        is_sc_auth = detail.currency.upper() in {"USDC", "USDT", "EURC", "JPYC"}
        ac1, ac2 = st.columns(2)
        with ac1:
            if st.button(
                "지갑 서명 승인 완료 (온체인 브로드캐스트)" if is_sc_auth else "3DS/OTP 추가 인증 승인 완료",
                type="primary",
                key=f"e2e_auth_ok_{picked_oid}",
            ):
                flow.complete_additional_auth(buyer_id=buyer_id, order_id=picked_oid, approve=True)
                st.rerun()
        with ac2:
            if st.button(
                "지갑 서명 거절" if is_sc_auth else "3DS/OTP 추가 인증 거절",
                key=f"e2e_auth_no_{picked_oid}",
            ):
                flow.complete_additional_auth(buyer_id=buyer_id, order_id=picked_oid, approve=False)
                st.rerun()

    # 5단계: 부분 / 전체 환불 (잔여액 기준 + 실패 시뮬레이션)
    if "refund" in detail.available_actions:
        st.markdown("#### 5단계. 부분 / 전체 환불 (잔여 가능액 자동 계산)")
        rf1, rf2, rf3, rf4 = st.columns([1, 2, 1, 1])
        with rf1:
            max_r = max(1, int(detail.remaining_refundable_minor))
            rf_amt = st.number_input(
                f"환불액 ({detail.currency})",
                min_value=1,
                max_value=max_r,
                value=max(1, max_r // 2),
                step=100 if detail.currency == "KRW" else 10,
                key=f"e2e_rf_amt_{picked_oid}",
            )
        with rf2:
            rf_reason = st.text_input("환불 사유", value="부분 환불 디버그", key=f"e2e_rf_reason_{picked_oid}")
        with rf3:
            rf_fail = st.checkbox("PG 환불 실패 시뮬", value=False, key=f"e2e_rf_fail_{picked_oid}")
        with rf4:
            st.write("")
            if st.button("환불 요청", type="primary", key=f"e2e_btn_rf_{picked_oid}"):
                try:
                    rf_res = flow.refund_order(
                        buyer_id=buyer_id,
                        order_id=picked_oid,
                        amount_minor=int(rf_amt),
                        reason=rf_reason,
                        pg_refund_behavior="fail" if rf_fail else "succeed",
                    )
                    if rf_res.status == "COMPLETED":
                        st.success(
                            f"환불 완료: {rf_res.refund_id} ({rf_res.amount_minor:,} {rf_res.currency}, "
                            f"잔여 {rf_res.order_detail.remaining_refundable_minor:,})"
                        )
                    else:
                        st.error(f"환불 실패 기록({rf_res.refund_id}) — 잔여 한도는 차감되지 않아 재시도 가능합니다.")
                    st.rerun()
                except (ValueError, PermissionError) as exc:
                    st.error(f"환불 오류: {exc}")

    # 6단계: 디버그 인스펙터 (PG 트레이스 + 감사 타임라인 + 정산 원장)
    with st.expander("6단계. 가상 PG 요청·응답 트레이스 & 주문 감사 타임라인 (디버그 인스펙터)", expanded=True):
        snap = flow.get_debug_snapshot(buyer_id, picked_oid)
        t_col1, t_col2 = st.columns(2)
        with t_col1:
            st.markdown("**주문 감사 타임라인**")
            if detail.audit_logs:
                st.dataframe(
                    pd.DataFrame(
                        [
                            {"#": entry["id"], "액션": entry["action"], "요약": entry["summary"]}
                            for entry in detail.audit_logs
                        ]
                    ),
                    use_container_width=True,
                    hide_index=True,
                )
        with t_col2:
            st.markdown("**모의 PG / 온체인 호출 트레이스**")
            if snap["pg_debug_trace"]:
                st.dataframe(pd.DataFrame(snap["pg_debug_trace"]), use_container_width=True, hide_index=True)
            else:
                st.caption("아직 모의 PG 호출 이력이 없습니다.")
        if snap.get("onchain_receipts"):
            st.markdown("**가상 온체인 ERC-20 영수증 & ABI 검증 결과**")
            st.caption(f"현재 가상 체인 블록 높이: {snap.get('chain_block_numbers', {})}")
            st.json(snap["onchain_receipts"])
        st.json(snap["order_detail"])


def render_price_watch_tab(owner: str | None, *, rest_url: str | None = None):
    st.subheader("가격 추이 기록 및 목표가·도착일 알림 (thinking.md)")
    watcher = _price_watch_engine()
    buyer = owner or "local-owner"

    c1, c2 = st.columns(2)
    with c1:
        st.markdown("**1) 목표 가격·도착일 알림 등록**")
        pk = st.text_input("상품 키(product_key)", value="wh-1000xm5")
        title = st.text_input("상품명", value="소니 WH-1000XM5 무선 헤드폰")
        target = st.number_input("목표 총액 (원)", min_value=1000, value=350000, step=5000)
        max_days = st.number_input("최대 허용 도착일 (일, 0=무관)", min_value=0, value=3, step=1)
        if st.button("알림 규칙 저장", type="primary"):
            saved_via = "로컬 DB"
            alert_id = ""
            if rest_url:
                try:
                    with FccApiClient(rest_url, timeout=3.0) as client:
                        resp = client.create_alert(
                            buyer_id=buyer,
                            product_key=pk.strip(),
                            title=title.strip(),
                            target_krw=int(target),
                            max_arrival_days=int(max_days) if max_days > 0 else None,
                        )
                        alert_id = resp.get("alert_id", "")
                        saved_via = "FastAPI REST"
                except Exception:
                    alert_id = ""
            if not alert_id:
                rule = watcher.create_alert(
                    buyer_id=buyer,
                    product_key=pk.strip(),
                    title=title.strip(),
                    target_krw=int(target),
                    max_arrival_days=int(max_days) if max_days > 0 else None,
                )
                alert_id = rule.alert_id
            st.success(f"알림 등록 완료 (`{alert_id}`, 목표 {int(target):,}원, 경로: {saved_via})")

    with c2:
        st.markdown("**2) 최신 관측 가격 기록**")
        seller = st.text_input("판매처명", value="국내몰 A")
        obs_krw = st.number_input("관측 총비용 (원)", min_value=1000, value=345000, step=5000)
        obs_days = st.number_input("예상 도착 소요일 (일)", min_value=1, value=2, step=1)
        if st.button("관측 가격 추가 및 알림 판정"):
            triggered_msgs: list[str] = []
            used_rest = False
            if rest_url:
                try:
                    with FccApiClient(rest_url, timeout=3.0) as client:
                        resp = client.record_observation(
                            product_key=pk.strip(),
                            title=title.strip(),
                            seller=seller.strip(),
                            total_krw=int(obs_krw),
                            arrival_days=int(obs_days),
                        )
                        triggered_msgs = [a.get("message", "") for a in resp.get("triggered_alerts", [])]
                        used_rest = True
                except Exception:
                    used_rest = False
            if not used_rest:
                triggered = watcher.record_observation(
                    product_key=pk.strip(),
                    title=title.strip(),
                    seller=seller.strip(),
                    total_krw=int(obs_krw),
                    arrival_days=int(obs_days),
                )
                triggered_msgs = [a.message for a in triggered]
            st.success(f"관측 기록 완료 ({int(obs_krw):,}원, 경로: {'FastAPI REST' if used_rest else '로컬 DB'})")
            for msg in triggered_msgs:
                if msg:
                    st.warning(msg)

    st.divider()
    hist = watcher.get_history(pk.strip())
    if hist.observation_count == 0:
        st.info("아직 기록된 가격 관측 이력이 없습니다. 위에서 가격을 기록하면 시계열 차트가 표시됩니다.")
        return

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("관측 횟수", f"{hist.observation_count}회")
    m2.metric("역대 최저가", f"{hist.min_krw:,}원")
    m3.metric("최근 가격", f"{hist.latest_krw:,}원", delta=f"{hist.delta_from_min_krw:+,}원 (최저 대비)")
    m4.metric("평균 가격", f"{int(hist.avg_krw or 0):,}원")

    df = pd.DataFrame(hist.points)
    line = (
        alt.Chart(df)
        .mark_line(point=True)
        .encode(
            x=alt.X("observed_at:T", title="관측 시각"),
            y=alt.Y("total_krw:Q", title="원화 총비용(원)"),
            tooltip=["observed_at", "seller", "total_krw", "arrival_days"],
        )
    )
    target_rule = (
        alt.Chart(pd.DataFrame({"target_krw": [int(target)]}))
        .mark_rule(color="red", strokeDash=[6, 4])
        .encode(y="target_krw:Q")
    )
    st.altair_chart((line + target_rule).properties(height=260), use_container_width=True)


def main():
    st.set_page_config(page_title="FCC 261122 구매 에이전트", layout="wide")
    st.title("FCC 261122 미래 커머스 구매 에이전트")

    owner = None
    ratings = {}
    prefs = {}
    if st.get_option("server.address") in ("127.0.0.1", "::1", "localhost"):
        owner = "local-owner"
        try:
            buyer_server.initialize()
            prefs, ratings = buyer_server.memory(owner)
            if st.sidebar.button("설정", icon=":material/settings:"):
                purchase_settings(owner, prefs)
            quote_history(owner)
        except (OSError, sqlite3.Error):
            owner = None
            st.sidebar.warning("개인 메모리를 열 수 없습니다. 검색은 계속 사용할 수 있습니다.")

    rest_ready = False
    with st.sidebar.expander("백엔드 실행 모드"):
        backend_mode = st.radio("엔진 연결", ["로컬 직접 실행", "FastAPI REST 연동"], index=0)
        default_api_url = os.environ.get("FCC_API_BASE_URL", "http://127.0.0.1:8000")
        api_url = st.text_input("FastAPI 주소", value=default_api_url)
        if backend_mode == "FastAPI REST 연동":
            with FccApiClient(api_url, timeout=2.0) as client:
                if client.is_available():
                    rest_ready = True
                    st.success("FastAPI 서버 연결됨 (자연어 파싱 REST 경유 활성)")
                else:
                    st.warning("FastAPI 미응답 — 로컬 엔진으로 자동 폴백합니다.")

    if notice := st.session_state.pop("quote_notice", None):
        st.info(notice)

    tab_e2e, tab_search, tab_pay, tab_cb, tab_sandbox, tab_gov, tab_watch = st.tabs(
        [
            "통합 E2E 구매 · 가상 결제 디버거",
            "상품 검색 & 자연어 요청",
            "결제 경로 · 쿠폰 · 카드 PDF",
            "해외 직구 · 관부가세 · 합배송",
            "승인 · 멱등성 · 반복 구매 샌드박스",
            "피드 품질 · 편향 · PII · 전체 검증",
            "가격 추이 · 목표가 알림",
        ]
    )

    with tab_e2e:
        render_unified_e2e_flow_tab(owner)

    with tab_search:
        nl_text = st.text_input(
            "자연어 구매 요청 (선택)",
            placeholder="예: 생수 두 묶음을 금요일까지 2만 원 안에서 사줘",
        )
        if nl_text.strip():
            parsed_dict = None
            if rest_ready:
                try:
                    with FccApiClient(api_url, timeout=3.0) as client:
                        parsed_dict = client.parse_request(nl_text)
                except Exception:
                    parsed_dict = None
            parsed = parse_purchase_request(nl_text)
            kw_disp = parsed_dict.get("keyword", parsed.keyword) if parsed_dict else parsed.keyword
            qty_disp = (
                parsed_dict.get("requested_quantity", parsed.requested_quantity)
                if parsed_dict
                else parsed.requested_quantity
            )
            budget_disp = parsed_dict.get("budget_krw", parsed.budget_krw) if parsed_dict else parsed.budget_krw
            summary_parts = [f"상품어: `{kw_disp}`", f"수량: {qty_disp}"]
            if budget_disp:
                summary_parts.append(f"예산: {budget_disp:,}원")
            if parsed.deadline_kr:
                summary_parts.append(f"수령 기한: {parsed.deadline_kr:%Y-%m-%d}")
            summary_parts.append(f"포인트 정책: {parsed.point_policy.value}")
            if parsed_dict is not None:
                summary_parts.append("경로: FastAPI REST")
            st.success(" / ".join(summary_parts))
            for q in parsed.ambiguity_questions:
                st.warning(q)
            if st.button("파싱한 검색어를 아래 입력창에 적용"):
                st.session_state.keyword = kw_disp
                st.rerun()

        market = st.selectbox("구매 국가 / 채널", list(MARKETS), format_func=MARKETS.get)
        if MODEL_PATH.is_dir():
            st.audio_input(
                "한국어로 말하기",
                sample_rate=16000,
                key="recording",
                on_change=use_recording,
                help="녹음을 마치면 인식한 내용이 아래 검색어에 들어갑니다.",
            )
            if st.session_state.get("voice_notice"):
                st.info(st.session_state.voice_notice)
        else:
            st.caption("한국어 음성 입력은 로컬 음성 모델을 설치하면 사용할 수 있습니다.")

        use_ebay = market in EBAY_COUNTRIES and st.checkbox("eBay에서 검색")
        async_capable = (market in ("ALL", "STABLECOIN") or market in STOREFRONTS) and not use_ebay
        use_async_httpx = async_capable and st.checkbox(
            "고속 비동기 병렬 수집(httpx.AsyncClient + 서킷 브레이커) 사용",
            value=False,
        )
        if market not in ("KR", "STABLECOIN"):
            st.caption(
                "한국어 검색어와 일치하는 상품명이 없는 해외 판매처는 "
                "검색어를 MyMemory로 번역해 다시 조회합니다."
            )
        st.caption(f"기본 테스트 수령지  {product_quotes.SEOUL_STATION}")
        st.session_state.setdefault("keyword", "")
        with st.form("product_search"):
            keyword = st.text_input(
                "상품명 또는 모델명",
                key="keyword",
                placeholder="롤렉스, 갤럭시 S26, 무선 이어폰, 텀블러, WH-1000XM5 등",
            ).strip()
            postal_code = (
                st.text_input("한국 수령지 우편번호", value=product_quotes.SEOUL_STATION_ZIP, max_chars=5)
                if use_ebay
                else None
            )
            submitted = st.form_submit_button("검색", type="primary")
        if submitted:
            for key in list(st.session_state):
                if key.startswith(("quote_preview_", "quote_saved_")):
                    del st.session_state[key]
            st.session_state.pop("last_search", None)
            st.session_state.pop("overseas_search", None)
            if not keyword:
                st.warning("검색할 상품명이나 모델명을 입력하세요.")
                return
            try:
                with st.spinner("상품을 찾고 있습니다."):
                    lim = 20 if market == "ALL" else 5
                    if use_async_httpx and market == "STABLECOIN":
                        result = asyncio.run(search_stablecoin_shops_async(keyword, limit=lim))
                    elif use_async_httpx:
                        result = asyncio.run(search_storefronts_async(market, keyword, limit=lim))
                    else:
                        result = search(market, keyword, limit=lim, postal_code=postal_code)
            except (URLError, TimeoutError, ValueError, RuntimeError, KeyError) as exc:
                st.error(f"검색을 완료하지 못했습니다. {exc}")
                return
            st.session_state.last_search = (market, keyword, result)
        if previous := st.session_state.get("last_search"):
            country, term, result = previous
            st.subheader(f"{MARKETS[country]} 검색 결과")
            st.text(term)
            price_first = st.toggle(
                "가격 우선",
                value=prefs.get("priority") == "가격 우선",
                help="현재 검색 결과만 다시 정렬합니다. 저장한 구매 선호는 바뀌지 않습니다.",
            )
            if price_first:
                st.caption(
                    "저장한 상품 평가를 먼저 적용하고, 검색한 품목과 모델 안에서 원화 비교가가 낮은 순으로 표시합니다. "
                    "비교가에는 확인된 배송비만 포함되며 실제 결제액과 다를 수 있습니다."
                )
            priority = "가격 우선" if price_first else None
            show_results(result, owner, ratings, keyword=term, priority=priority)
            if country == "KR":
                if st.button("같은 검색어로 해외 판매처 조회"):
                    with st.spinner("해외 판매처에서 상품을 찾고 있습니다."):
                        st.session_state.overseas_search = search("OVERSEAS", term, limit=20)
                if overseas := st.session_state.get("overseas_search"):
                    st.subheader("해외 검색 결과")
                    show_results(overseas, owner, ratings, keyword=term, priority=priority)

    with tab_pay:
        render_payment_and_card_tab()

    with tab_cb:
        render_cross_border_tab()

    with tab_sandbox:
        render_approval_sandbox_tab(owner)

    with tab_gov:
        render_governance_tab()

    with tab_watch:
        render_price_watch_tab(owner, rest_url=api_url if rest_ready else None)


if __name__ == "__main__":
    try:
        main()
    except sqlite3.Error:
        st.error("고객 저장소를 사용할 수 없습니다. 연결 상태를 확인한 뒤 다시 시도하세요.")
