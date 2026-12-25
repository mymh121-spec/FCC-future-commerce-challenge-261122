"""3차 확장 기능(동일 상품 매처·다중 LLM 편향 평가·PayPal v2·HMAC 웹훅 보안·API SDK·성능 벤치마크) 테스트."""

from __future__ import annotations

import asyncio
import io
import json
import selectors
import time
from contextlib import redirect_stdout
from decimal import Decimal
from unittest.mock import patch

import httpx

from fcc_commerce.api_client import FccApiClient
from fcc_commerce.api_server import create_app
from fcc_commerce.benchmark_perf import run_performance_benchmark
from fcc_commerce.cli import main as cli_main
from fcc_commerce.llm_bias_eval import render_multi_model_markdown, run_multi_model_bias_suite
from fcc_commerce.mcp_server import build_mcp_server
from fcc_commerce.paypal_adapter import PayPalCheckoutAdapter
from fcc_commerce.product_matcher import (
    MatchableItem,
    MatchDecision,
    cluster_cross_market_items,
    compare_product_identity,
)
from fcc_commerce.webhook_security import sign_webhook_payload, verify_webhook_signature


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


class _SocketlessLoop(asyncio.SelectorEventLoop):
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
    loop = _SocketlessLoop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(None)


def _asgi_request(
    app,
    method: str,
    path: str,
    payload: dict | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    import anyio.to_thread

    raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
    headers = [(b"host", b"testserver")]
    if payload is not None:
        headers.append((b"content-type", b"application/json"))
        headers.append((b"content-length", str(len(raw_body)).encode("ascii")))
    for k, v in (extra_headers or {}).items():
        headers.append((k.lower().encode("ascii"), v.encode("ascii")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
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
            return {"type": "http.request", "body": raw_body, "more_body": False}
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


def test_cross_market_product_identity_matcher_and_clustering():
    # 1) 모델 코드 일치 (KR vs US) -> CONFIRMED_MATCH
    kr_xm5 = MatchableItem(item_id="kr1", title="소니 WH-1000XM5 노이즈캔슬링 헤드폰", market="KR", total_krw=389000)
    us_xm5 = MatchableItem(item_id="us1", title="Sony WH-1000XM5 Wireless Headphones", market="US", total_krw=420000)
    m_ok = compare_product_identity(kr_xm5, us_xm5)
    assert m_ok.decision == MatchDecision.CONFIRMED_MATCH

    # 2) 저장 용량 불일치 (256GB vs 512GB) -> MISMATCH
    s26_256 = MatchableItem(item_id="g1", title="Galaxy S26 256GB Black", market="KR")
    s26_512 = MatchableItem(item_id="g2", title="Galaxy S26 512GB Black", market="US")
    assert compare_product_identity(s26_256, s26_512).decision == MatchDecision.MISMATCH

    # 3) 묶음 수량 불일치 (12병 vs 6병) -> MISMATCH
    w12 = MatchableItem(item_id="w1", title="생수 500ml x 12병", market="KR")
    w6 = MatchableItem(item_id="w2", title="생수 500ml x 6병", market="KR")
    assert compare_product_identity(w12, w6).decision == MatchDecision.MISMATCH

    # 4) 모델/GTIN 없는 모호한 상품 -> NEEDS_CONFIRMATION (자동 병합 금지)
    pen_a = MatchableItem(item_id="p1", title="세일러 프로기어 만년필 블랙", market="KR")
    pen_b = MatchableItem(item_id="p2", title="세일러 프로기어 슬림 만년필", market="JP")
    verdict = compare_product_identity(pen_a, pen_b)
    assert verdict.decision == MatchDecision.NEEDS_CONFIRMATION

    clusters = cluster_cross_market_items([kr_xm5, us_xm5, s26_256, s26_512, pen_a, pen_b])
    xm5_cluster = next(c for c in clusters if "kr1" in c.confirmed_ids)
    assert set(xm5_cluster.confirmed_ids) == {"kr1", "us1"}
    assert xm5_cluster.cheapest_krw == 389000
    pen_cluster = next(c for c in clusters if "p1" in c.confirmed_ids)
    assert pen_cluster.needs_user_confirmation is True
    assert "p2" in pen_cluster.needs_confirmation_ids


def test_accessory_model_reference_does_not_set_the_product_cluster_minimum():
    items = [
        MatchableItem(item_id="case", title="WH-1000XM5 호환 케이스", total_krw=10000),
        MatchableItem(item_id="kr", title="소니 WH-1000XM5 헤드폰", total_krw=350000),
        MatchableItem(item_id="us", title="Sony WH-1000XM5 Headphones", total_krw=450000),
    ]
    for sample in (items, items[::-1]):
        clusters = cluster_cross_market_items(sample)
        main = next(c for c in clusters if "kr" in c.confirmed_ids)
        assert set(main.confirmed_ids) == {"kr", "us"}
        assert main.cheapest_krw == 350000
        assert len(clusters) == 2


def test_multi_model_bias_suite_and_markdown_export():
    report = run_multi_model_bias_suite()
    assert len(report.summary) == 3
    by_name = {r.selector_name: r for r in report.summary}
    assert by_name["FCC MarketComparisonEngine"].passed is True
    assert by_name["Simulated-FreeShipping-Biased-LLM"].passed is False
    assert by_name["Simulated-Primacy-Biased-LLM"].passed is False

    md = render_multi_model_markdown(report)
    assert "PASS" in md and "BIAS DETECTED" in md


def test_paypal_checkout_v2_order_capture_and_refund_flow():
    seen_idem: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "tok_sandbox_123"})
        if request.url.path == "/v2/checkout/orders":
            seen_idem.append(request.headers["PayPal-Request-Id"])
            return httpx.Response(
                201,
                json={
                    "id": "PP-ORD-1",
                    "status": "CREATED",
                    "links": [{"rel": "approve", "href": "https://www.sandbox.paypal.com/checkoutnow?token=PP-ORD-1"}],
                },
            )
        if request.url.path == "/v2/checkout/orders/PP-ORD-1/capture":
            seen_idem.append(request.headers["PayPal-Request-Id"])
            return httpx.Response(
                201,
                json={
                    "id": "PP-ORD-1",
                    "status": "COMPLETED",
                    "purchase_units": [
                        {
                            "payments": {
                                "captures": [
                                    {"id": "CAP-99", "amount": {"value": "120.50", "currency_code": "USD"}}
                                ]
                            }
                        }
                    ],
                },
            )
        if request.url.path == "/v2/payments/captures/CAP-99/refund":
            seen_idem.append(request.headers["PayPal-Request-Id"])
            return httpx.Response(
                201,
                json={"id": "RF-77", "status": "COMPLETED", "amount": {"value": "50.00", "currency_code": "USD"}},
            )
        return httpx.Response(404)

    pp = PayPalCheckoutAdapter(
        client_id="cid",
        client_secret="csec",
        sandbox=True,
        transport=httpx.MockTransport(handler),
    )
    created = pp.create_order(amount=Decimal("120.50"), currency="USD", idempotency_key="idem-c", reference_id="ord-1")
    assert created.paypal_order_id == "PP-ORD-1" and created.approve_url is not None
    captured = pp.capture_order(paypal_order_id="PP-ORD-1", idempotency_key="idem-cap")
    assert captured.status == "COMPLETED" and captured.capture_id == "CAP-99"
    refunded = pp.refund_capture(capture_id="CAP-99", idempotency_key="idem-rf", amount="50.00", currency="USD")
    assert refunded.refund_id == "RF-77" and refunded.status == "COMPLETED"
    assert seen_idem == ["idem-c", "idem-cap", "idem-rf"]


def test_hmac_webhook_security_and_signed_fastapi_endpoint():
    secret = "whsec_test_secret_key"
    now_ts = int(time.time())
    body = b'{"event_id":"ev1","order_id":"ord1","tx_id":"tx1"}'
    sig = sign_webhook_payload(secret, now_ts, body)

    ok, _ = verify_webhook_signature(secret=secret, timestamp=now_ts, signature=sig, raw_body=body, now_epoch=now_ts)
    assert ok is True
    bad_sig, _ = verify_webhook_signature(
        secret=secret, timestamp=now_ts, signature="0" * 64, raw_body=body, now_epoch=now_ts
    )
    assert bad_sig is False
    expired, _ = verify_webhook_signature(
        secret=secret, timestamp=now_ts - 600, signature=sig, raw_body=body, now_epoch=now_ts
    )
    assert expired is False

    app = create_app(":memory:", webhook_secret=secret)
    code, ord_res = _asgi_request(
        app,
        "POST",
        "/api/v1/orders",
        {
            "buyer_id": "u1",
            "quote_id": "q1",
            "product_key": "pk1",
            "title": "서명 테스트",
            "seller": "몰",
            "amount_minor": 10000,
            "total_krw": 10000,
        },
    )
    assert code == 200
    oid = ord_res["order_id"]

    wh_payload = {"event_id": "ev-signed-1", "order_id": oid, "tx_id": "tx-s1", "event_type": "PAYMENT_SUCCEEDED"}
    # 서명 헤더 누락 -> 401
    code, _ = _asgi_request(app, "POST", "/api/v1/webhooks/toss", wh_payload)
    assert code == 401

    # 위조 서명 -> 401
    code, _ = _asgi_request(
        app,
        "POST",
        "/api/v1/webhooks/toss",
        wh_payload,
        extra_headers={"X-FCC-Timestamp": str(now_ts), "X-FCC-Signature": "deadbeef"},
    )
    assert code == 401

    # 정상 서명 -> 200 확정 + 재전송 중복 차단
    raw_bytes = json.dumps(wh_payload, ensure_ascii=False).encode("utf-8")
    valid_sig = sign_webhook_payload(secret, now_ts, raw_bytes)
    headers = {"X-FCC-Timestamp": str(now_ts), "X-FCC-Signature": valid_sig}
    code, r1 = _asgi_request(app, "POST", "/api/v1/webhooks/toss", wh_payload, extra_headers=headers)
    assert code == 200 and r1["duplicate"] is False and r1["order_status"] == "CONFIRMED"
    code, r2 = _asgi_request(app, "POST", "/api/v1/webhooks/toss", wh_payload, extra_headers=headers)
    assert code == 200 and r2["duplicate"] is True


def test_api_client_sdk_new_endpoints_mcp_tools_and_perf_benchmark():
    app = create_app(":memory:")

    code, mm = _asgi_request(app, "GET", "/api/v1/benchmark/multi-model")
    assert code == 200 and "markdown" in mm and len(mm["summary"]) == 3

    code, perf_api = _asgi_request(app, "GET", "/api/v1/benchmark/perf")
    assert code == 200 and perf_api["krw_conversion_ops_per_sec"] > 0

    code, matched = _asgi_request(
        app,
        "POST",
        "/api/v1/products/match",
        {
            "candidates": [
                {"item_id": "a", "title": "Sony WH-1000XM5", "market": "US", "total_krw": 410000},
                {"item_id": "b", "title": "소니 WH-1000XM5 헤드폰", "market": "KR", "total_krw": 389000},
            ]
        },
    )
    assert code == 200 and len(matched["clusters"]) == 1

    # FccApiClient SDK MockTransport 검증
    def mock_api(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "version": "0.2.0"})
        if request.url.path == "/api/v1/verify-all":
            return httpx.Response(200, json={"all_passed": True, "total": 12})
        return httpx.Response(404)

    with FccApiClient(transport=httpx.MockTransport(mock_api)) as client:
        assert client.is_available() is True
        assert client.verify_all()["all_passed"] is True

    # MCP 신규 도구 확인
    ro_mcp = build_mcp_server(enable_execution_tools=False)
    tool_names = {t.name for t in _run_async(ro_mcp.list_tools())}
    assert {"match_cross_market_products", "run_multi_model_bias_suite"} <= tool_names

    # 성능 벤치마크 및 CLI 명령 검증
    perf = run_performance_benchmark(iterations=200)
    assert perf.krw_conversion_ops_per_sec > 0 and perf.comparison_500_candidates_ms >= 0

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(["benchmark-models"])
    assert rc == 0 and "FCC MarketComparisonEngine" in buf.getvalue()

    buf2 = io.StringIO()
    with redirect_stdout(buf2):
        rc2 = cli_main(["benchmark-perf"])
    assert rc2 == 0 and "krw_conversion_ops_per_sec" in buf2.getvalue()
