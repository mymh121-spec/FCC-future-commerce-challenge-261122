"""Phase 4~5 승인·멱등성·반복구매·부분환불·봉투암호화·온체인·FastAPI·MCP·api_data 통합 테스트."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import direct_shipping
import market_rates
import pytest
import stablecoin_shops

from fcc_commerce.api_server import create_app
from fcc_commerce.bridge import offer_dict_to_canonical
from fcc_commerce.envelope_crypto import (
    InvalidTag,
    LocalAesGcmKeyWrapper,
    open_order_pii,
    seal_order_pii,
)
from fcc_commerce.mcp_server import build_mcp_server
from fcc_commerce.order_engine import LiveQuoteCheck, OrderWorkflowEngine
from fcc_commerce.pg_adapters import (
    BASE_SEPOLIA_USDC,
    ERC20_TRANSFER_TOPIC,
    MockPaymentGateway,
    verify_erc20_transfer_receipt,
)
from fcc_commerce.repository import CommerceDatabase


def test_aead_envelope_encryption_blocks_tampering_and_cross_order_copy():
    wrapper = LocalAesGcmKeyWrapper()
    env = seal_order_pii(
        "서울특별시 용산구 한강대로 405",
        buyer_id="buyer-A",
        order_id="ord-1",
        field_purpose="shipping_address",
        wrapper=wrapper,
    )
    assert (
        open_order_pii(env, buyer_id="buyer-A", order_id="ord-1", field_purpose="shipping_address", wrapper=wrapper)
        == "서울특별시 용산구 한강대로 405"
    )
    # 다른 주문이나 다른 구매자로 암호문 복사 시 즉시 실패
    with pytest.raises(InvalidTag):
        open_order_pii(env, buyer_id="buyer-A", order_id="ord-2", field_purpose="shipping_address", wrapper=wrapper)
    with pytest.raises(InvalidTag):
        open_order_pii(env, buyer_id="buyer-B", order_id="ord-1", field_purpose="shipping_address", wrapper=wrapper)


def test_one_time_approval_security_timeout_duplicate_webhooks_and_consolidated_partial_refund():
    db = CommerceDatabase(":memory:")
    engine = OrderWorkflowEngine(db)
    pg = MockPaymentGateway()
    now = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)

    # 1) 소유자 분리 및 토큰 보안
    order1 = engine.create_order(
        buyer_id="buyer-A",
        quote_id="q-1",
        product_key="pk-1",
        title="해외 주문 1",
        seller="US Shop",
        amount_minor=10000,
        total_krw=140000,
        currency="USD",
        payment_route="foreign_pg",
        is_affiliated=True,
        commission_bps=300,
    )
    with pytest.raises(PermissionError):
        engine.get_order("buyer-B", order1.order_id)

    apr = engine.issue_one_time_approval(
        buyer_id="buyer-A",
        order_id=order1.order_id,
        max_krw_limit=145000,
        ttl_seconds=120,
        now=now,
    )
    # 원문 토큰이 감사 로그에 노출되지 않아야 한다.
    logs = engine.get_audit_logs("buyer-A", order1.order_id)
    assert all(apr.raw_token not in (log.summary + log.details_json) for log in logs)

    # 타 사용자 재사용 차단
    with pytest.raises(PermissionError):
        engine.execute_approved_payment(
            buyer_id="buyer-B",
            order_id=order1.order_id,
            raw_token=apr.raw_token,
            live_quote=LiveQuoteCheck(current_amount_minor=10000, current_total_krw=140000, currency="USD"),
            pg=pg,
            now=now,
        )

    # 승인 후 가격 상승 차단 (PG 호출 0회)
    drift = engine.execute_approved_payment(
        buyer_id="buyer-A",
        order_id=order1.order_id,
        raw_token=apr.raw_token,
        live_quote=LiveQuoteCheck(current_amount_minor=11000, current_total_krw=154000, currency="USD"),
        pg=pg,
        now=now,
    )
    assert drift.status == "PRICE_DRIFT_EXCEEDED"
    assert pg.charge_call_count == 0

    # 2) 결제 응답 유실(Timeout) 후 동일 성공 웹훅 2건 수신 -> 주문은 단 1회만 확정
    pg.next_behavior = "timeout_after_charge"
    pending = engine.execute_approved_payment(
        buyer_id="buyer-A",
        order_id=order1.order_id,
        raw_token=apr.raw_token,
        live_quote=LiveQuoteCheck(current_amount_minor=10000, current_total_krw=140000, currency="USD"),
        pg=pg,
        now=now,
    )
    assert pending.status == "RESULT_PENDING"
    assert pg.charge_call_count == 1

    # 이미 소비된 토큰 재사용 차단
    with pytest.raises(ValueError, match="이미 사용된"):
        engine.execute_approved_payment(
            buyer_id="buyer-A",
            order_id=order1.order_id,
            raw_token=apr.raw_token,
            live_quote=LiveQuoteCheck(current_amount_minor=10000, current_total_krw=140000, currency="USD"),
            pg=pg,
            now=now,
        )

    wh1 = engine.process_payment_webhook(
        provider=pg.provider_name,
        event_id="evt-999",
        order_id=order1.order_id,
        tx_id="tx_001",
        event_type="PAYMENT_SUCCEEDED",
    )
    wh2 = engine.process_payment_webhook(
        provider=pg.provider_name,
        event_id="evt-999",
        order_id=order1.order_id,
        tx_id="tx_001",
        event_type="PAYMENT_SUCCEEDED",
    )
    assert wh1.duplicate is False and wh1.order_status == "CONFIRMED"
    assert wh2.duplicate is True and wh2.order_status == "CONFIRMED"

    # 3) 합배송된 두 주문 중 하나만 부분 환불 (architecture.md 3단계)
    pg.next_behavior = "approve"
    order2 = engine.create_order(
        buyer_id="buyer-A",
        quote_id="q-2",
        product_key="pk-2",
        title="해외 주문 2",
        seller="US Shop",
        amount_minor=5000,
        total_krw=70000,
        currency="USD",
        payment_route="foreign_pg",
    )
    apr2 = engine.issue_one_time_approval(buyer_id="buyer-A", order_id=order2.order_id, max_krw_limit=75000, now=now)
    res2 = engine.execute_approved_payment(
        buyer_id="buyer-A",
        order_id=order2.order_id,
        raw_token=apr2.raw_token,
        live_quote=LiveQuoteCheck(current_amount_minor=5000, current_total_krw=70000, currency="USD"),
        pg=pg,
        now=now,
    )
    assert res2.status == "CONFIRMED"

    shipment = engine.create_consolidated_shipment(
        buyer_id="buyer-A",
        order_ids=[order1.order_id, order2.order_id],
        forwarder_id="us-or-taxfree",
    )
    assert shipment.route_type == "forwarder_consolidated"

    rf = engine.request_refund(
        buyer_id="buyer-A",
        order_id=order1.order_id,
        amount_minor=4000,
        reason="파손 부분 환불",
        pg=pg,
    )
    assert rf.is_partial is True
    assert engine.get_order("buyer-A", order1.order_id).status == "PARTIALLY_REFUNDED"
    assert engine.get_order("buyer-A", order2.order_id).status == "CONFIRMED"


def test_post_payment_order_failure_auto_refunds_and_recurring_cancel_race():
    db = CommerceDatabase(":memory:")
    engine = OrderWorkflowEngine(db)
    pg = MockPaymentGateway()
    now = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)

    # 결제 후 주문 생성 실패 -> 자동 취소/환불
    ord_fail = engine.create_order(
        buyer_id="buyer-A",
        quote_id="qf",
        product_key="pkf",
        title="복구 테스트",
        seller="몰",
        amount_minor=20000,
        total_krw=20000,
        payment_route="card",
    )
    apr = engine.issue_one_time_approval(buyer_id="buyer-A", order_id=ord_fail.order_id, max_krw_limit=20000, now=now)
    out = engine.execute_approved_payment(
        buyer_id="buyer-A",
        order_id=ord_fail.order_id,
        raw_token=apr.raw_token,
        live_quote=LiveQuoteCheck(current_amount_minor=20000, current_total_krw=20000),
        pg=pg,
        simulate_post_payment_order_failure=True,
        now=now,
    )
    assert out.status == "CANCELLED_REFUNDED"
    assert len(pg.refunds) == 1

    # 반복 구매: 1회차 성공 -> 2회차 "이번에는 다른 걸로" 보류 -> 승인 해제 후 실행 시도 차단
    plan = engine.create_recurring_plan(
        buyer_id="buyer-A",
        product_key="water",
        title="생수 2L×6병",
        seller="마트",
        max_krw_per_cycle=20000,
        expires_at=now + timedelta(days=90),
    )
    c1 = engine.execute_recurring_cycle(
        buyer_id="buyer-A",
        plan_id=plan.plan_id,
        expected_version=1,
        live_quote=LiveQuoteCheck(current_amount_minor=15900, current_total_krw=15900),
        pg=pg,
        now=now,
    )
    assert c1.status == "EXECUTED" and c1.cycle_number == 1

    engine.hold_current_recurring_cycle(buyer_id="buyer-A", plan_id=plan.plan_id)
    c2_held = engine.execute_recurring_cycle(
        buyer_id="buyer-A",
        plan_id=plan.plan_id,
        expected_version=1,
        live_quote=LiveQuoteCheck(current_amount_minor=15900, current_total_krw=15900),
        pg=pg,
        now=now,
    )
    assert c2_held.status == "HELD_ONE_OFF"

    assert engine.cancel_recurring_plan(buyer_id="buyer-A", plan_id=plan.plan_id, expected_version=1) is True
    calls_before = pg.charge_call_count
    c_cancelled = engine.execute_recurring_cycle(
        buyer_id="buyer-A",
        plan_id=plan.plan_id,
        expected_version=1,
        live_quote=LiveQuoteCheck(current_amount_minor=15900, current_total_krw=15900),
        pg=pg,
        now=now,
    )
    assert c_cancelled.status == "CANCELLED"
    assert pg.charge_call_count == calls_before


def test_erc20_base_sepolia_receipt_verifier():
    merchant = "0x1111111111111111111111111111111111111111"
    # 25.50 USDC = 25_500_000 (6 decimals) = 0x1851960
    receipt = {
        "transactionHash": "0xabc123",
        "status": "0x1",
        "blockNumber": "0x100",
        "logs": [
            {
                "address": BASE_SEPOLIA_USDC,
                "topics": [
                    ERC20_TRANSFER_TOPIC,
                    "0x" + "0" * 24 + "2222222222222222222222222222222222222222",
                    "0x" + "0" * 24 + merchant.removeprefix("0x"),
                ],
                "data": hex(25_500_000),
            }
        ],
    }
    ok = verify_erc20_transfer_receipt(
        receipt,
        expected_recipient=merchant,
        expected_amount_minor=25_500_000,
        latest_block_number=0x105,
    )
    assert ok.verified is True and ok.confirmations == 6

    bad = verify_erc20_transfer_receipt(
        receipt,
        expected_recipient=merchant,
        expected_amount_minor=30_000_000,
        latest_block_number=0x105,
    )
    assert bad.verified is False
    assert any("부족" in r for r in bad.reasons)


def test_api_data_frankfurter_fallback_and_stablecoin_router_and_bridge():
    # ECOS 실패 시 Frankfurter 폴백 동작 검증
    ff_payload = {"date": "2026-12-11", "rates": {"USD": Decimal("0.0007142857"), "EUR": Decimal("0.00065")}}
    with patch.object(market_rates, "fiat_rates", side_effect=OSError("ECOS down")), \
            patch.object(market_rates, "fetch", return_value=ff_payload), \
            patch.object(market_rates, "stablecoin_prices", return_value={"USDC": {"krw_per_unit": "1401"}}):
        snap = market_rates.get_market_rates()
    assert snap["errors"] == {}
    assert "Frankfurter" in snap["sources"]["fiat"]
    assert Decimal(snap["fiat"]["USD"]["krw_per_unit"]) > Decimal("1399")

    # StablecoinMarketProvider 통합 라우터 + 부분 실패 보존 검증
    cb_item = {
        "title": "Coinbase World Tour Hoodie",
        "url": "https://coinbaseshop.com/products/hoodie",
        "price": {"amount": "85.00", "currency": "USD"},
        "shipping": None,
        "seller": "Coinbase Shop",
        "market": "US",
        "merchant_tokens": ["USDC"],
        "kr_direct_shipping": "unverified",
    }
    with patch.object(stablecoin_shops, "coinbase_shop", return_value=[cb_item]), \
            patch.object(stablecoin_shops, "jpyc_ec", side_effect=RuntimeError("jpyc timeout")), \
            patch.object(stablecoin_shops, "kstore", return_value=[]), \
            patch.object(stablecoin_shops, "nihon_chokuhan", return_value=[]):
        res = direct_shipping.search("STABLECOIN", "hoodie")
    assert len(res["items"]) == 1
    assert "JPYC EC (JPYC)" in res["errors"]

    cand = offer_dict_to_canonical(cb_item, rates_payload=snap)
    assert cand.known_subtotal_krw is not None and cand.known_subtotal_krw > 110000
    assert cand.total_to_door_krw is None  # 배송비 미확인


def _run_sync_coro(coro):
    """소켓 없는 샌드박스 환경에서도 순수 코루틴(FastAPI ASGI / MCPServer)을 완료까지 실행한다."""
    try:
        while True:
            coro.send(None)
    except StopIteration as stop:
        return stop.value


def _asgi_request(app, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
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
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    sent_body = False
    status_code = 500
    chunks: list[bytes] = []

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    # FastAPI sync endpoints execute inside anyio.to_thread.run_sync; override with direct execution for socketless test
    import anyio.to_thread

    async def _inline_run_sync(func, *args, **kwargs):
        return func(*args)

    with patch.object(anyio.to_thread, "run_sync", _inline_run_sync):
        _run_sync_coro(app(scope, receive, send))
    return status_code, json.loads(b"".join(chunks).decode("utf-8"))


def test_fastapi_rest_server_and_mcp_server_permission_boundaries():
    app = create_app(":memory:")

    code, health = _asgi_request(app, "GET", "/health")
    assert code == 200 and health["status"] == "ok"

    # OpenAPI 스키마 자동 생성 확인
    schema = app.openapi()
    assert "/api/v1/parse-request" in schema["paths"]
    assert "/api/v1/orders/{order_id}/execute" in schema["paths"]

    code, parsed = _asgi_request(app, "POST", "/api/v1/parse-request", {"text": "생수 두 묶음을 2만원 안에서 사줘"})
    assert code == 200 and parsed["budget_krw"] == 20000 and parsed["requested_quantity"] == 2

    code, ord_resp = _asgi_request(
        app,
        "POST",
        "/api/v1/orders",
        {
            "buyer_id": "api-user",
            "quote_id": "q-api",
            "product_key": "pk-api",
            "title": "테스트 상품",
            "seller": "테스트몰",
            "amount_minor": 30000,
            "total_krw": 30000,
        },
    )
    assert code == 200
    oid = ord_resp["order_id"]

    # 타 사용자 승인 발급 시 403 거부
    code, _ = _asgi_request(
        app,
        "POST",
        f"/api/v1/orders/{oid}/approvals",
        {"buyer_id": "intruder", "max_krw_limit": 30000},
    )
    assert code == 403

    code, apr_resp = _asgi_request(
        app,
        "POST",
        f"/api/v1/orders/{oid}/approvals",
        {"buyer_id": "api-user", "max_krw_limit": 30000},
    )
    assert code == 200

    code, exec_resp = _asgi_request(
        app,
        "POST",
        f"/api/v1/orders/{oid}/execute",
        {
            "buyer_id": "api-user",
            "raw_token": apr_resp["raw_token"],
            "live_quote": {"current_amount_minor": 30000, "current_total_krw": 30000},
        },
    )
    assert code == 200 and exec_resp["status"] == "CONFIRMED"

    # MCP 2.0 서버: 기본 조회 전용 모드에서는 실행 도구가 노출되지 않음
    import anyio.to_thread

    async def _inline_run_sync(func, *args, **kwargs):
        return func(*args)

    ro_server = build_mcp_server(enable_execution_tools=False)
    ro_tools = {t.name for t in _run_sync_coro(ro_server.list_tools())}
    assert "parse_korean_purchase_request" in ro_tools
    assert "estimate_korean_customs_tax" in ro_tools
    assert "execute_approved_order_payment" not in ro_tools

    with patch.object(anyio.to_thread, "run_sync", _inline_run_sync):
        call_res = _run_sync_coro(
            ro_server.call_tool(
                "estimate_korean_customs_tax",
                {
                    "goods_and_local_usd": "180",
                    "intl_shipping_usd": "20",
                    "usd_to_krw": "1400",
                    "category": "electronics",
                },
            )
        )
    payload = json.loads(call_res.content[0].text)
    assert payload["is_duty_free"] is True

    exec_server = build_mcp_server(enable_execution_tools=True)
    exec_tools = {t.name for t in _run_sync_coro(exec_server.list_tools())}
    assert "execute_approved_order_payment" in exec_tools
