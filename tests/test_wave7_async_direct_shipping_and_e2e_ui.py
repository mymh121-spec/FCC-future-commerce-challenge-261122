"""Wave 7 통합 테스트: 비동기 direct_shipping 수집, 검색→주문→결제→부분환불→정산 E2E, 성능 지표, 검증 스크립트."""

from __future__ import annotations

import asyncio
import selectors
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest

_API_DATA = Path(__file__).resolve().parent.parent / "api_data"
if str(_API_DATA) not in sys.path:
    sys.path.insert(0, str(_API_DATA))

import direct_shipping  # noqa: E402

from fcc_commerce.benchmark_perf import run_performance_benchmark, summarize_benchmark_dict  # noqa: E402
from fcc_commerce.buyer_bridge import create_order_from_search_offer, hydrate_buyer_context  # noqa: E402
from fcc_commerce.order_engine import LiveQuoteCheck, OrderWorkflowEngine  # noqa: E402
from fcc_commerce.pg_adapters import MockPaymentGateway  # noqa: E402
from fcc_commerce.repository import CommerceDatabase  # noqa: E402
from fcc_commerce.settlement import export_settlement_csv, generate_settlement_report  # noqa: E402
from fcc_commerce.sqlite_migrations import ensure_migrations  # noqa: E402


class _NoSocketSelector(selectors.BaseSelector):
    def register(self, fileobj, events, data=None):
        return selectors.SelectorKey(fileobj, 0, events, data)

    def unregister(self, fileobj):
        return selectors.SelectorKey(fileobj, 0, 0, None)

    def select(self, timeout=None):
        if timeout and timeout > 0:
            time.sleep(min(timeout, 0.02))
        return []

    def get_map(self):
        return {}


class _SocketlessSelectorLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        super().__init__(selector=_NoSocketSelector())

    def _make_self_pipe(self):
        self._ssock = None
        self._csock = None

    def _close_self_pipe(self):
        pass

    def _write_to_self(self, data=b"\0"):
        pass


def _run_async(coro):
    loop = _SocketlessSelectorLoop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(None)


def _shopify_node(title: str, host: str, amount: str, currency: str) -> dict:
    return {
        "data": {
            "search": {
                "nodes": [
                    {
                        "id": f"gid://shopify/Product/{host}",
                        "title": title,
                        "onlineStoreUrl": f"https://{host}/products/fountain-pen",
                        "availableForSale": True,
                        "priceRange": {
                            "minVariantPrice": {"amount": amount, "currencyCode": currency},
                        },
                    }
                ]
            }
        }
    }


def test_direct_shipping_search_storefronts_async_parallel_retry_and_cn_split():
    """비동기 스토어프런트 병렬 수집 + 429 재시도 복구 + 일부 판매처 실패 격리 + 중국 미확인 분리."""
    attempts: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        attempts[host] = attempts.get(host, 0) + 1
        if host == "yokorea.store" and attempts[host] == 1:
            return httpx.Response(429, json={"error": "rate_limited"})
        if host == "pesado585.co.kr":
            return httpx.Response(500, json={"error": "upstream_down"})
        if host == "yokorea.store":
            return httpx.Response(200, json=_shopify_node("Pilot Fountain Pen M", host, "45000", "KRW"))
        if host == "lapsangstore.com":
            return httpx.Response(200, json=_shopify_node("CN Fountain Pen Fine", host, "28.00", "USD"))
        return httpx.Response(200, json={"data": {"search": {"nodes": []}}})

    transport = httpx.MockTransport(handler)
    res = _run_async(direct_shipping.search_storefronts_async("ALL", "Fountain Pen", limit=10, transport=transport))

    assert res["mode"] == "async_httpx"
    assert attempts["yokorea.store"] == 2  # 429 후 tenacity 재시도 성공
    assert "Pesado Korea" in res["errors"]  # 장애 상점 격리
    assert any(it["seller"] == "Yo! Korea" and it["dispatch_country"] == "KR" for it in res["items"])
    # 중국 스토어프런트(출고지 미확인)는 items가 아닌 dispatch_unverified_items로 분리된다.
    assert all(it["market"] != "CN" for it in res["items"])
    assert any(it["seller"] == "LAPSANGSTORE" for it in res["dispatch_unverified_items"])


def test_direct_shipping_search_storefronts_async_rejects_unsupported_market():
    with pytest.raises(ValueError, match="지원하지 않는 시장"):
        _run_async(direct_shipping.search_storefronts_async("STABLECOIN", "pen", limit=5))


def test_search_offer_to_persistent_order_payment_partial_refund_and_settlement():
    """검색 결과 → 국내 도서산간(제주) 반영 주문·일회성 승인 → 결제 → 부분 환불 → 정산 → 디스크 재로드 검증."""
    kr_item = {
        "title": "국산 프리미엄 텀블러 500ml",
        "seller": "Yo! Korea",
        "url": "https://yokorea.store/products/tumbler-500",
        "market": "KR",
        "dispatch_country": "KR",
        "price": {"amount": "32000", "currency": "KRW"},
        "shipping": {"amount": "0", "currency": "KRW"},
        "kr_direct_shipping": "not_applicable",
    }
    us_item = {
        "title": "Yoseka Fountain Pen",
        "seller": "Yoseka Stationery",
        "url": "https://yosekastationery.com/products/pen",
        "market": "US",
        "dispatch_country": "US",
        "price": {"amount": "100.00", "currency": "USD"},
        "shipping": {"amount": "10.00", "currency": "USD"},
        "kr_direct_shipping": "verified",
    }
    rates = {"fiat": {"USD": {"krw_per_unit": "1400"}}}

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "live_ui_orders.sqlite3"
        pg = MockPaymentGateway()

        with CommerceDatabase(db_path) as db:
            ensure_migrations(db)
            engine = OrderWorkflowEngine(db)

            # 1) 서울(도서산간 0원) vs 제주(도서산간 +3,000원) 비교
            seoul_bundle = create_order_from_search_offer(
                buyer_id="buyer-ui",
                item=kr_item,
                engine=engine,
                postal_code="04320",
            )
            jeju_bundle = create_order_from_search_offer(
                buyer_id="buyer-ui",
                item=kr_item,
                engine=engine,
                postal_code="63000",
            )
            assert seoul_bundle.remote_surcharge_krw == 0
            assert seoul_bundle.total_krw == 32000
            assert jeju_bundle.remote_surcharge_krw == 3000
            assert jeju_bundle.total_krw == 35000

            # 2) 해외 USD 상품 원화 환산 주문 생성 (도서산간 미중복)
            us_bundle = create_order_from_search_offer(
                buyer_id="buyer-ui",
                item=us_item,
                engine=engine,
                postal_code="63000",
                rates=rates,
            )
            assert us_bundle.base_krw == 154000
            assert us_bundle.remote_surcharge_krw == 0
            assert us_bundle.total_krw == 154000

            # 3) 제주 주문 일회성 토큰으로 결제 실행
            pay_out = engine.execute_approved_payment(
                buyer_id="buyer-ui",
                order_id=jeju_bundle.order_id,
                raw_token=jeju_bundle.raw_token,
                live_quote=LiveQuoteCheck(current_amount_minor=35000, current_total_krw=35000),
                pg=pg,
            )
            assert pay_out.status == "CONFIRMED"

            # 동일 토큰 재사용은 차단되어야 한다.
            with pytest.raises(ValueError, match="이미 사용된"):
                engine.execute_approved_payment(
                    buyer_id="buyer-ui",
                    order_id=jeju_bundle.order_id,
                    raw_token=jeju_bundle.raw_token,
                    live_quote=LiveQuoteCheck(current_amount_minor=35000, current_total_krw=35000),
                    pg=pg,
                )

            # 4) 10,000원 부분 환불 실행 및 정산 반영 확인
            refund = engine.request_refund(
                buyer_id="buyer-ui",
                order_id=jeju_bundle.order_id,
                amount_minor=10000,
                reason="부분 반품",
                pg=pg,
            )
            assert refund.is_partial is True
            assert refund.status == "COMPLETED"

            report = generate_settlement_report(db)
            assert report.total_orders == 1
            assert report.total_gross_krw == 35000
            assert report.total_refunded_krw == 10000
            assert report.total_net_gmv_krw == 25000
            assert report.total_net_commission_krw == 750  # 25,000 * 3%
            assert "Yo! Korea" in export_settlement_csv(report)

        # 5) DB를 새로 열어 영구 저장 확인
        with CommerceDatabase(db_path) as reopened:
            ctx = hydrate_buyer_context("buyer-ui", reopened)
            statuses = {o["order_id"]: o["status"] for o in ctx.recent_orders}
            assert statuses[jeju_bundle.order_id] == "PARTIALLY_REFUNDED"
            assert statuses[seoul_bundle.order_id] == "APPROVED_READY"
            assert statuses[us_bundle.order_id] == "APPROVED_READY"


def test_perf_benchmark_includes_nl_parse_and_fast_clustering():
    report = run_performance_benchmark(iterations=200)
    summary = summarize_benchmark_dict(report)
    assert report.nl_parse_ops_per_sec > 0
    assert report.krw_conversion_ops_per_sec > 0
    assert report.title_relevance_ops_per_sec > 0
    assert report.clustering_100_items_ms < 100.0
    assert "nl_parse_ops_per_sec" in summary


def test_verify_all_powershell_script_exists_and_has_core_checks():
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "verify_all.ps1"
    assert script_path.is_file()
    content = script_path.read_text(encoding="utf-8")
    for expected in (
        "ruff check fcc_commerce tests api_data",
        "FAST_ANYTHING_DISABLE",
        "verify-all",
        "audit-catalogs",
        "benchmark-perf",
        "lifecycle-demo",
    ):
        assert expected in content
