"""2차 확장 모듈(멀티 에이전트 오케스트레이터·비동기 httpx 수집기·가격 알림·12개 검증·확장 API/MCP) 테스트."""

from __future__ import annotations

import asyncio
import base64
import json
import selectors
import time
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import fitz
import httpx

from fcc_commerce.agent_orchestrator import MainCommerceAgent
from fcc_commerce.api_server import create_app
from fcc_commerce.async_collectors import AsyncCommerceCollector, StorefrontTarget
from fcc_commerce.customs_unipass import PcccVerificationRecord
from fcc_commerce.mcp_server import build_mcp_server
from fcc_commerce.payment_optimizer import Coupon, CouponKind, PaymentMethodSpec, PointAccountState
from fcc_commerce.price_watcher import PriceWatchEngine
from fcc_commerce.repository import CommerceDatabase
from fcc_commerce.scenario_runner import run_all_compliance_scenarios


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
    """소켓 없는 Windows 샌드박스에서도 asyncio.gather + httpx.MockTransport를 실행하는 테스트 루프."""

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


def _asgi_call(app, method: str, path: str, payload: dict | None = None, query: str = "") -> tuple[int, dict | list]:
    import anyio.to_thread

    body = json.dumps(payload).encode("utf-8") if payload is not None else b""
    headers = [(b"host", b"testserver")]
    if payload is not None:
        headers.append((b"content-type", b"application/json"))
        headers.append((b"content-length", str(len(body)).encode("ascii")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("ascii"),
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    sent = False
    status_code = 500
    chunks: list[bytes] = []

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg):
        nonlocal status_code
        if msg["type"] == "http.response.start":
            status_code = msg["status"]
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    async def _inline(func, *args, **kwargs):
        return func(*args)

    with patch.object(anyio.to_thread, "run_sync", _inline):
        _run_async(app(scope, receive, send))
    return status_code, json.loads(b"".join(chunks).decode("utf-8"))


def test_main_agent_orchestrator_parallel_graceful_degradation_and_customs():
    now = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    calls: list[str] = []

    def search_stub(market: str, keyword: str, limit: int = 5):
        calls.append(market)
        if market == "KR":
            return {
                "market": "KR",
                "items": [
                    {
                        "title": "제주 삼다수 2L x 6병",
                        "url": "https://mart.kr/water",
                        "price": {"amount": "7500", "currency": "KRW"},
                        "shipping": {"amount": "0", "currency": "KRW"},
                        "seller": "국내마트",
                        "market": "KR",
                        "dispatch_country": "KR",
                        "kr_direct_shipping": "not_applicable",
                    }
                ],
                "errors": {},
            }
        raise TimeoutError("해외 API 시간 초과")

    agent = MainCommerceAgent(
        search_fn=search_stub,
        rates_fn=lambda: {"fiat": {"USD": {"krw_per_unit": "1400"}}, "stablecoins": {}},
    )

    # 1) 국내 전용 요청: 해외 에이전트 스킵 + 해외 호출 0회
    rep_kr = agent.plan_and_compare("생수 두 묶음을 2만원 안에서 사줘", now=now)
    assert calls == ["KR"]
    assert rep_kr.comparison.cross_border_calls_made == 0
    assert any(t.agent_name == "OverseasCollectorAgent" and t.status == "skipped" for t in rep_kr.traces)

    # 2) 국내+해외 병렬 요청 시 해외 장애가 나도 국내 결과 보존 + 결제 최적화 + 통관/PCCC 상태 반환
    unipass_xml = (
        "<cargCsclPrgsInfoQryRtnVo><tCnt>1</tCnt>"
        "<cargCsclPrgsInfoQryVo><cargMtNo>26KCS111</cargMtNo>"
        "<prgsStts>통관완료</prgsStts><csclPrgsStts>반출신고</csclPrgsStts></cargCsclPrgsInfoQryVo>"
        "</cargCsclPrgsInfoQryRtnVo>"
    )
    rep_all = agent.plan_and_compare(
        "생수 두 묶음을 2만원 안에서 포인트 아끼고 사줘",
        explicit_markets=["KR", "US"],
        payment_methods=[PaymentMethodSpec(method_id="card", name="카드")],
        coupons=[Coupon(coupon_id="c1", name="할인", kind=CouponKind.UNIVERSAL, flat_discount_krw=1000)],
        points=PointAccountState(approved_limit_points=3000, actual_available_points=3000),
        hbl_no="HBL-123",
        pccc_record=PcccVerificationRecord(
            buyer_id="u1",
            verified_valid=True,
            expires_on=date.today() + timedelta(days=10),
        ),
        unipass_fetcher=lambda _url, _params: unipass_xml,
        now=now,
    )
    assert len(rep_all.comparison.eligible) == 1
    assert any(ms.market == "US" and ms.status == "failed" for ms in rep_all.market_statuses)
    assert rep_all.payment_optimization is not None
    assert rep_all.payment_optimization.selected is not None
    assert rep_all.payment_optimization.selected.cash_now_krw == 14000
    assert rep_all.customs_status is not None and rep_all.customs_status.cargo_mgmt_no == "26KCS111"
    assert rep_all.pccc_notice is not None and "만료" in rep_all.pccc_notice


def test_async_httpx_collector_retries_429_and_isolates_failures():
    attempts = {"shop1": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "shop1.example":
            attempts["shop1"] += 1
            if attempts["shop1"] == 1:
                return httpx.Response(429, json={"error": "rate_limited"})
            return httpx.Response(
                200,
                json={
                    "data": {
                        "search": {
                            "nodes": [
                                {
                                    "id": "gid://shopify/Product/1",
                                    "title": "Fountain Pen M",
                                    "onlineStoreUrl": "https://shop1.example/p/1",
                                    "availableForSale": True,
                                    "priceRange": {"minVariantPrice": {"amount": "45.00", "currencyCode": "USD"}},
                                }
                            ]
                        }
                    }
                },
            )
        if host == "shop2.example":
            return httpx.Response(503, text="unavailable")
        if host == "api.frankfurter.dev":
            return httpx.Response(200, json={"date": "2026-12-11", "rates": {"USD": 0.0007142857}})
        if host == "api.upbit.com":
            return httpx.Response(200, json=[{"market": "KRW-USDC", "trade_price": 1402}])
        if host == "woo.example":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 9,
                        "name": "Woo Pen",
                        "sku": "WP-9",
                        "permalink": "https://woo.example/p/9",
                        "is_in_stock": True,
                        "is_purchasable": True,
                        "prices": {"price": "3000", "currency_code": "USD", "currency_minor_unit": 2},
                    }
                ],
            )
        return httpx.Response(404)

    collector = AsyncCommerceCollector(
        retry_attempts=2,
        transport=httpx.MockTransport(handler),
    )

    batch = _run_async(
        collector.fetch_shopify_storefronts(
            [
                StorefrontTarget(market="US", host="shop1.example", seller="Shop1", language="EN"),
                StorefrontTarget(market="GB", host="shop2.example", seller="Shop2", language="EN"),
            ],
            "fountain pen",
        )
    )
    assert attempts["shop1"] == 2  # 429 재시도 후 성공
    assert len(batch.items) == 1 and batch.items[0]["seller"] == "Shop1"
    assert "Shop2" in batch.errors

    rates = _run_async(collector.fetch_frankfurter_and_upbit_rates())
    assert rates["errors"] == {}
    assert rates["stablecoins"]["USDC"]["krw_per_unit"] == "1402"
    assert float(rates["fiat"]["USD"]["krw_per_unit"]) > 1399.0

    woo = _run_async(collector.fetch_woocommerce_products("https://woo.example", "pen"))
    assert len(woo) == 1 and woo[0].product_key == "WP-9"


def test_price_watch_history_and_target_alerts():
    db = CommerceDatabase(":memory:")
    watcher = PriceWatchEngine(db)
    t0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)

    rule = watcher.create_alert(
        buyer_id="buyer-A",
        product_key="xm5",
        title="소니 WH-1000XM5",
        target_krw=350000,
        max_arrival_days=3,
    )
    # 1) 가격 미달성(380,000원) -> 알림 없음
    assert watcher.record_observation(
        product_key="xm5", title="소니 WH-1000XM5", seller="몰A", total_krw=380000, arrival_days=2, observed_at=t0
    ) == []
    # 2) 가격 달성(345,000원)이나 도착일 5일(>3일) -> 알림 없음
    assert watcher.record_observation(
        product_key="xm5",
        title="소니 WH-1000XM5",
        seller="해외몰",
        total_krw=345000,
        arrival_days=5,
        observed_at=t0 + timedelta(days=1),
    ) == []
    # 3) 가격+도착일 동시 충족(340,000원, 2일) -> 알림 발동
    alerts = watcher.record_observation(
        product_key="xm5",
        title="소니 WH-1000XM5",
        seller="국내몰B",
        total_krw=340000,
        arrival_days=2,
        observed_at=t0 + timedelta(days=2),
    )
    assert len(alerts) == 1 and alerts[0].alert_id == rule.alert_id and alerts[0].savings_vs_target_krw == 10000

    hist = watcher.get_history("xm5")
    assert hist.observation_count == 3 and hist.min_krw == 340000 and hist.is_historical_low is True
    # 타 사용자는 알림 취소 불가
    assert watcher.cancel_alert(buyer_id="buyer-B", alert_id=rule.alert_id) is False


def test_compliance_runner_and_extended_fastapi_and_mcp_endpoints():
    comp = run_all_compliance_scenarios()
    assert comp.total == 12
    assert comp.passed_count == 12
    assert comp.all_passed is True

    app = create_app(":memory:")
    code, v_all = _asgi_call(app, "GET", "/api/v1/verify-all")
    assert code == 200 and v_all["all_passed"] is True

    code, bias = _asgi_call(app, "GET", "/api/v1/benchmark/framing-bias")
    assert code == 200 and bias["passed"] is True

    code, pii = _asgi_call(app, "POST", "/api/v1/pii/redact", {"text": "P260123456789 010-1234-5678"})
    assert code == 200 and "P260123456789" not in pii["redacted_text"]

    # Base64 PDF 업로드 → PyMuPDF 파싱 API 검증
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "온라인 5% 즉시할인 최대 2만원 (법인카드 제외)", fontname="korea")
    pdf_b64 = base64.b64encode(doc.tobytes()).decode("ascii")
    doc.close()
    code, extracted = _asgi_call(app, "POST", "/api/v1/card-benefits/parse-pdf", {"pdf_base64": pdf_b64})
    assert code == 200 and len(extracted) >= 1 and extracted[0]["rate_bps"] == 500

    # 가격 알림 API + 관측 + 추이 조회
    code, _ = _asgi_call(
        app,
        "POST",
        "/api/v1/alerts",
        {"buyer_id": "u1", "product_key": "k1", "title": "상품", "target_krw": 10000},
    )
    assert code == 200
    code, trig = _asgi_call(
        app,
        "POST",
        "/api/v1/observations",
        {"product_key": "k1", "title": "상품", "seller": "몰", "total_krw": 9500},
    )
    assert code == 200 and len(trig["triggered_alerts"]) == 1
    code, hist = _asgi_call(app, "GET", "/api/v1/price-history/k1")
    assert code == 200 and hist["min_krw"] == 9500

    # 주문 → 승인 → 실행 → 조회(소유자 확인) → 부분 환불
    code, o = _asgi_call(
        app,
        "POST",
        "/api/v1/orders",
        {
            "buyer_id": "u1",
            "quote_id": "q1",
            "product_key": "pk",
            "title": "상품",
            "seller": "몰",
            "amount_minor": 20000,
            "total_krw": 20000,
        },
    )
    oid = o["order_id"]
    code, a = _asgi_call(app, "POST", f"/api/v1/orders/{oid}/approvals", {"buyer_id": "u1", "max_krw_limit": 20000})
    code, _ = _asgi_call(
        app,
        "POST",
        f"/api/v1/orders/{oid}/execute",
        {
            "buyer_id": "u1",
            "raw_token": a["raw_token"],
            "live_quote": {"current_amount_minor": 20000, "current_total_krw": 20000},
        },
    )
    assert code == 200
    code, _ = _asgi_call(app, "GET", f"/api/v1/orders/{oid}", query="buyer_id=intruder")
    assert code == 403
    code, rf = _asgi_call(
        app,
        "POST",
        f"/api/v1/orders/{oid}/refund",
        {"buyer_id": "u1", "amount_minor": 5000, "reason": "부분 환불"},
    )
    assert code == 200 and rf["is_partial"] is True

    # MCP 확장 도구 목록 검증
    ro_mcp = build_mcp_server(enable_execution_tools=False)
    names = {t.name for t in _run_async(ro_mcp.list_tools())}
    expected_new = {
        "run_framing_bias_benchmark",
        "run_compliance_verification",
        "ingest_merchant_csv_feed",
        "redact_sensitive_text",
    }
    assert expected_new <= names
