"""4차 프로덕션 고도화(관측성·견적버전 세션·제휴 정산·오프라인 다국어 용어집·CI/Docker 정합성) 테스트."""

from __future__ import annotations

import asyncio
import json
import selectors
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import direct_shipping

from fcc_commerce.api_server import create_app
from fcc_commerce.cart_session import CartSessionManager, QuoteBinding
from fcc_commerce.glossary_translator import lookup_glossary_translation, preserve_identifiers
from fcc_commerce.observability import MetricsRegistry, traced_operation
from fcc_commerce.order_engine import LiveQuoteCheck, OrderWorkflowEngine
from fcc_commerce.pg_adapters import MockPaymentGateway
from fcc_commerce.repository import CommerceDatabase
from fcc_commerce.settlement import export_settlement_csv, generate_settlement_report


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


def _asgi_call(app, method: str, path: str, query: str = "") -> tuple[int, dict[str, str], dict]:
    import anyio.to_thread

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("ascii"),
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    status_code = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(msg):
        nonlocal status_code
        if msg["type"] == "http.response.start":
            status_code = msg["status"]
            for k, v in msg.get("headers", []):
                resp_headers[k.decode("ascii").lower()] = v.decode("ascii")
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    async def _inline(func, *args, **kwargs):
        return func(*args)

    loop = _SocketlessLoop()
    try:
        asyncio.set_event_loop(loop)
        with patch.object(anyio.to_thread, "run_sync", _inline):
            loop.run_until_complete(app(scope, receive, send))
    finally:
        loop.close()
        asyncio.set_event_loop(None)
    return status_code, resp_headers, json.loads(b"".join(chunks).decode("utf-8"))


def test_observability_metrics_and_fastapi_tracing_headers():
    reg = MetricsRegistry()
    with traced_operation("unit.search", attributes={"pccc": "P260123456789", "market": "KR"}, registry=reg):
        pass
    try:
        with traced_operation("unit.fail", registry=reg):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    snap = reg.snapshot()
    assert snap.total_calls == 2 and snap.total_errors == 1

    app = create_app(":memory:")
    code, headers, body = _asgi_call(app, "GET", "/health")
    assert code == 200 and body["status"] == "ok"
    assert headers["x-request-id"].startswith("req_")
    assert float(headers["x-response-time-ms"]) >= 0.0

    code, _, metrics_body = _asgi_call(app, "GET", "/api/v1/metrics")
    assert code == 200 and metrics_body["http"]["total_calls"] >= 1


def test_cart_session_quote_version_invalidation_and_consent_tracking():
    now = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    mgr = CartSessionManager("buyer-A")
    base = QuoteBinding(product_key="p1", variant_id="v1", quantity=1, destination_postal_code="04320")
    q1 = mgr.upsert_quote(
        quote_id="q-main",
        binding=base,
        total_krw=30000,
        valid_until=now + timedelta(minutes=10),
        now=now,
    )
    assert q1.quote_version == 1

    # 동일 조건·유효시간 내 -> 재견적 불필요
    ok = mgr.check_validity("q-main", base, now=now + timedelta(minutes=5))
    assert ok.needs_requote is False

    # 수량 또는 우편번호(제주 등) 변경 -> 자동 재견적 트리거
    changed = QuoteBinding(product_key="p1", variant_id="v1", quantity=2, destination_postal_code="63000")
    chk = mgr.check_validity("q-main", changed, now=now + timedelta(minutes=5))
    assert chk.needs_requote is True and len(chk.reasons) == 2

    # 유효시각 만료 -> 재견적 필요
    expired = mgr.check_validity("q-main", base, now=now + timedelta(minutes=15))
    assert expired.needs_requote is True and any("만료" in r for r in expired.reasons)

    # 조건 변경 동의 기록
    mgr.record_condition_consent(
        order_id="ord-1",
        approval_version=2,
        field="budget_krw",
        old_value=30000,
        new_value=32000,
        accepted=True,
        now=now,
    )
    assert len(mgr.consents_for_order("ord-1")) == 1
    q2 = mgr.upsert_quote(quote_id="q-main", binding=changed, total_krw=62000, now=now)
    assert q2.quote_version == 2


def test_affiliate_settlement_report_after_partial_refund_and_api_endpoint():
    app = create_app(":memory:")
    db: CommerceDatabase = app.state.db
    engine: OrderWorkflowEngine = app.state.engine
    pg = MockPaymentGateway()

    o1 = engine.create_order(
        buyer_id="u1",
        quote_id="q1",
        product_key="p1",
        title="상품1",
        seller="제휴몰A",
        amount_minor=100000,
        total_krw=100000,
        payment_route="card",
        is_affiliated=True,
        commission_bps=500,  # 5% = 5,000원
    )
    a1 = engine.issue_one_time_approval(buyer_id="u1", order_id=o1.order_id, max_krw_limit=100000)
    engine.execute_approved_payment(
        buyer_id="u1",
        order_id=o1.order_id,
        raw_token=a1.raw_token,
        live_quote=LiveQuoteCheck(current_amount_minor=100000, current_total_krw=100000),
        pg=pg,
    )
    # 20% 부분 환불 -> 순매출 80,000원, 순수수료 4,000원
    engine.request_refund(buyer_id="u1", order_id=o1.order_id, amount_minor=20000, reason="부분 반품", pg=pg)

    rep = generate_settlement_report(db, data_refresh_cost_krw=500, ops_cost_krw=1000)
    assert rep.total_orders == 1
    assert rep.total_net_gmv_krw == 80000
    assert rep.total_net_commission_krw == 4000
    assert rep.net_profit_krw == 2500
    assert rep.is_profitable is True

    csv_out = export_settlement_csv(rep)
    assert "제휴몰A,1,100000,20000,80000,4000" in csv_out

    code, _, body = _asgi_call(
        app,
        "GET",
        "/api/v1/settlement/summary",
        query="data_refresh_cost_krw=500&ops_cost_krw=1000",
    )
    assert code == 200 and body["net_profit_krw"] == 2500


def test_offline_multilingual_glossary_avoids_external_mymemory_calls():
    assert lookup_glossary_translation("만년필", "EN") == "fountain pen"
    assert lookup_glossary_translation("만년필", "JA") == "万年筆"
    assert lookup_glossary_translation("만년필", "DE") == "Füller"
    assert lookup_glossary_translation("생수", "ZH_CN") == "矿泉水"
    assert preserve_identifiers("WH-1000XM5 헤드폰", "headphones") == "headphones WH-1000XM5"

    # direct_shipping.translate_keyword는 사전에 있는 핵심 품목에 대해 외부 request_json을 호출하지 않는다.
    with patch.object(direct_shipping, "request_json") as req:
        assert direct_shipping.translate_keyword("만년필", "JA") == "万年筆"
        assert direct_shipping.translate_keyword("텀블러", "EN") == "tumbler"
    req.assert_not_called()


def test_production_deployment_files_exist_and_are_well_formed():
    root = Path(__file__).resolve().parent.parent
    assert (root / "Dockerfile").is_file()
    assert (root / "docker-compose.yml").is_file()
    assert (root / ".env.example").is_file()
    ci_path = root / ".github" / "workflows" / "ci.yml"
    assert ci_path.is_file()
    ci_text = ci_path.read_text(encoding="utf-8")
    assert "ruff check" in ci_text and "verify-all" in ci_text and "FAST_ANYTHING_DISABLE" in ci_text
