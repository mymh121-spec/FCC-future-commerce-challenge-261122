"""5차 확장(도서산간·주문마감·카드 카탈로그 감사·SQLite 마이그레이션/백업·구매자 브리지·풀 라이프사이클) 테스트."""

from __future__ import annotations

import asyncio
import io
import json
import os
import selectors
import tempfile
import time
from contextlib import redirect_stdout
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import buyer_server
import pytest

from fcc_commerce.api_server import create_app
from fcc_commerce.buyer_bridge import create_order_from_saved_quote, hydrate_buyer_context
from fcc_commerce.card_catalog_loader import audit_reference_catalogs, load_korean_card_catalog
from fcc_commerce.checkout_pipeline import run_full_lifecycle_demo
from fcc_commerce.cli import main as cli_main
from fcc_commerce.kr_shipping_rules import estimate_kr_domestic_shipping, lookup_remote_zone
from fcc_commerce.mcp_server import build_mcp_server
from fcc_commerce.order_engine import OrderWorkflowEngine
from fcc_commerce.repository import CommerceDatabase
from fcc_commerce.sqlite_migrations import (
    CURRENT_SCHEMA_VERSION,
    backup_sqlite_file,
    check_database_health,
)

KST = ZoneInfo("Asia/Seoul")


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


def _asgi(app, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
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


def test_kr_remote_area_surcharge_cutoff_weekend_and_holiday_rollover():
    is_rem, _, fee, _ = lookup_remote_zone("04320")
    assert not is_rem and fee == 0
    is_jeju, label, j_fee, j_days = lookup_remote_zone("63000")
    assert is_jeju and "제주" in label and j_fee == 3000 and j_days == 1
    is_ul, _, u_fee, u_days = lookup_remote_zone("40200")
    assert is_ul and u_fee == 5000 and u_days == 2

    with pytest.raises(ValueError):
        lookup_remote_zone("ABC12")

    # 2026-12-11(금) 14:00 KST (마감 15:00 이전) -> 당일 출고
    fri_before = datetime(2026, 12, 11, 14, 0, tzinfo=KST)
    est_before = estimate_kr_domestic_shipping(postal_code="04320", base_shipping_krw=3000, now=fri_before)
    assert est_before.same_day_dispatch is True
    assert est_before.dispatch_date_kst == date(2026, 12, 11)
    assert est_before.arrival_kr_from.date() == date(2026, 12, 14)  # 주말 건너뛰고 월요일

    # 2026-12-11(금) 16:00 KST (마감 15:00 이후) -> 익영업일(월요일) 출고
    fri_after = datetime(2026, 12, 11, 16, 0, tzinfo=KST)
    est_after = estimate_kr_domestic_shipping(
        postal_code="63000",
        base_shipping_krw=3000,
        free_shipping_threshold_krw=30000,
        item_subtotal_krw=50000,
        now=fri_after,
    )
    assert est_after.same_day_dispatch is False
    assert est_after.dispatch_date_kst == date(2026, 12, 14)
    # 기본 무료배송이나 제주 도서산간 추가비 3,000원은 유지
    assert est_after.base_shipping_krw == 0 and est_after.remote_area_surcharge_krw == 3000
    assert est_after.total_shipping_krw == 3000

    # 2026-12-24(목) 16:00 KST -> 2026-12-25(크리스마스 공휴일) + 주말 건너뛰고 12-28(월) 출고
    eve_after = datetime(2026, 12, 24, 16, 0, tzinfo=KST)
    est_hol = estimate_kr_domestic_shipping(postal_code="04320", now=eve_after)
    assert est_hol.dispatch_date_kst == date(2026, 12, 28)


def test_card_catalog_loader_and_freshness_audit():
    rules = load_korean_card_catalog()
    assert len(rules) >= 4
    fresh = audit_reference_catalogs(today=date(2026, 12, 11))
    assert fresh.all_fresh is True and len(fresh.catalogs) == 4

    stale = audit_reference_catalogs(today=date(2027, 2, 1))
    assert stale.all_fresh is False
    card_audit = next(c for c in stale.catalogs if c.catalog_name == "kr_card_benefits_2026.json")
    assert card_audit.needs_review is True and len(card_audit.expired_rule_ids) >= 2


def test_sqlite_migrations_integrity_and_online_backup():
    with tempfile.TemporaryDirectory() as tmp:
        src_path = Path(tmp) / "commerce.sqlite3"
        bak_path = Path(tmp) / "backups" / "commerce_bak.sqlite3"
        with CommerceDatabase(src_path) as db:
            health = check_database_health(db)
            assert health.schema_version == CURRENT_SCHEMA_VERSION
            assert health.integrity_ok is True

        backup_sqlite_file(src_path, bak_path)
        assert bak_path.is_file() and bak_path.stat().st_size > 0
        with CommerceDatabase(bak_path) as bak_db:
            assert check_database_health(bak_db).integrity_ok is True


def test_buyer_bridge_unifies_scoped_memory_and_promotes_saved_quote():
    with tempfile.TemporaryDirectory() as tmp:
        with patch.dict(os.environ, {"FCC_BUYER_DB_DIR": tmp}):
            buyer_server.initialize()
            buyer_server.set_preference("buyer-A", "priority", "가격 우선")
            buyer_server.set_preference("buyer-B", "priority", "도착일 우선")
            saved_snap = {
                "seller": "나이키 코리아",
                "title": "에어 포스 1",
                "option": "270 mm",
                "url": "https://www.nike.com/kr/t/af1",
                "quantity": 1,
                "stock": "available",
                "price": "139000",
                "shipping": "0",
                "estimated_total": "139000",
                "currency": "KRW",
            }
            buyer_server.save_quote("buyer-A", "rev1:sku270", saved_snap)

            db = CommerceDatabase(":memory:")
            engine = OrderWorkflowEngine(db)
            order = create_order_from_saved_quote(
                buyer_id="buyer-A",
                quote_id="rev1:sku270",
                saved_quote=saved_snap,
                engine=engine,
            )
            assert order.total_krw == 139000

            ctx_a = hydrate_buyer_context("buyer-A", db)
            ctx_b = hydrate_buyer_context("buyer-B", db)
            assert ctx_a.preferences["priority"] == "가격 우선"
            assert ctx_a.saved_quotes_count == 1 and len(ctx_a.recent_orders) == 1
            assert ctx_b.preferences["priority"] == "도착일 우선"
            assert ctx_b.saved_quotes_count == 0 and len(ctx_b.recent_orders) == 0


def test_full_lifecycle_demo_and_new_api_mcp_cli_surfaces():
    demo = run_full_lifecycle_demo()
    assert demo.jeju_requote_triggered is True
    assert demo.domestic_order_status == "CONFIRMED"
    assert demo.consolidated_order1_status == "PARTIALLY_REFUNDED"
    assert demo.consolidated_order2_status == "CONFIRMED"
    assert demo.settlement.is_profitable is True

    app = create_app(":memory:")
    code, dbh = _asgi(app, "GET", "/api/v1/db/health")
    assert code == 200 and dbh["integrity_ok"] is True

    code, aud = _asgi(app, "GET", "/api/v1/catalogs/audit")
    assert code == 200 and len(aud["catalogs"]) == 4

    code, ship = _asgi(app, "POST", "/api/v1/shipping/kr-estimate", {"postal_code": "63000"})
    assert code == 200 and ship["remote_area_surcharge_krw"] == 3000

    code, lc = _asgi(app, "POST", "/api/v1/checkout/lifecycle-demo")
    assert code == 200 and lc["domestic_order_status"] == "CONFIRMED"

    ro_mcp = build_mcp_server(enable_execution_tools=False)
    tools = {t.name for t in _run_async(ro_mcp.list_tools())}
    assert {"estimate_kr_domestic_shipping_eta", "audit_reference_catalogs", "run_full_lifecycle_demo"} <= tools

    for argv, expected in (
        (["shipping-eta", "63000"], '"remote_area_surcharge_krw": 3000'),
        (["audit-catalogs"], '"catalogs"'),
        (["lifecycle-demo"], '"PARTIALLY_REFUNDED"'),
    ):
        buf = io.StringIO()
        with redirect_stdout(buf):
            assert cli_main(argv) == 0
        assert expected in buf.getvalue()
