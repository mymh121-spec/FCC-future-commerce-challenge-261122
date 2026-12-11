"""6차 동시성 경합 스트레스 테스트 및 화폐·관세·규격·자연어 경계값 파라미터화 테스트."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from fcc_commerce.cross_border import estimate_korean_import_tax
from fcc_commerce.models import from_minor_units, to_minor_units
from fcc_commerce.nl_parser import parse_purchase_request
from fcc_commerce.observability import MetricsRegistry
from fcc_commerce.order_engine import LiveQuoteCheck, OrderWorkflowEngine
from fcc_commerce.pg_adapters import MockPaymentGateway
from fcc_commerce.repository import CommerceDatabase
from fcc_commerce.unit_normalizer import normalize_product_spec


def test_10_thread_concurrent_race_on_single_one_time_approval_token():
    """10개 스레드가 동일 일회성 승인 토큰으로 동시 결제를 시도해도 단 1건만 승인되고 PG는 1회만 호출된다."""
    db = CommerceDatabase(":memory:")
    engine = OrderWorkflowEngine(db)
    pg = MockPaymentGateway()
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)

    order = engine.create_order(
        buyer_id="race-buyer",
        quote_id="q-race",
        product_key="pk-race",
        title="한정판 상품",
        seller="한정몰",
        amount_minor=50000,
        total_krw=50000,
        payment_route="card",
    )
    apr = engine.issue_one_time_approval(
        buyer_id="race-buyer",
        order_id=order.order_id,
        max_krw_limit=50000,
        now=now,
    )

    n_threads = 10
    barrier = threading.Barrier(n_threads, timeout=5)
    successes: list[str] = []
    failures: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        try:
            out = engine.execute_approved_payment(
                buyer_id="race-buyer",
                order_id=order.order_id,
                raw_token=apr.raw_token,
                live_quote=LiveQuoteCheck(current_amount_minor=50000, current_total_krw=50000),
                pg=pg,
                now=now,
            )
            with lock:
                successes.append(out.status)
        except Exception as exc:
            with lock:
                failures.append(str(exc))

    with ThreadPoolExecutor(max_workers=n_threads) as pool:
        futs = [pool.submit(worker) for _ in range(n_threads)]
        for f in futs:
            f.result()

    assert successes == ["CONFIRMED"]
    assert len(failures) == n_threads - 1
    assert pg.charge_call_count == 1


def test_concurrent_recurring_cancel_vs_execute_serializes_safely():
    """반복 구매 승인 해제와 회차 실행이 동시에 경합해도 이중 결제나 버전 오염 없이 직렬화된다."""
    for _ in range(5):
        db = CommerceDatabase(":memory:")
        engine = OrderWorkflowEngine(db)
        pg = MockPaymentGateway()
        plan = engine.create_recurring_plan(
            buyer_id="u1",
            product_key="water",
            title="생수",
            seller="마트",
            max_krw_per_cycle=20000,
        )
        barrier = threading.Barrier(2, timeout=5)

        def do_cancel(b=barrier, eng=engine, pid=plan.plan_id):
            b.wait()
            return eng.cancel_recurring_plan(buyer_id="u1", plan_id=pid, expected_version=1)

        def do_exec(b=barrier, eng=engine, pid=plan.plan_id, gw=pg):
            b.wait()
            return eng.execute_recurring_cycle(
                buyer_id="u1",
                plan_id=pid,
                expected_version=1,
                live_quote=LiveQuoteCheck(current_amount_minor=15000, current_total_krw=15000),
                pg=gw,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_cancel = pool.submit(do_cancel)
            f_exec = pool.submit(do_exec)
            cancelled = f_cancel.result()
            exec_res = f_exec.result()

        # PG 과금은 최대 1회이며, 해제가 먼저 반영됐으면 반드시 0회
        assert pg.charge_call_count <= 1
        if exec_res.status == "CANCELLED":
            assert cancelled is True and pg.charge_call_count == 0
        else:
            assert exec_res.status == "EXECUTED" and pg.charge_call_count == 1


def test_metrics_registry_thread_safety_under_load():
    reg = MetricsRegistry(max_samples_per_op=2000)

    def push(tid: int) -> None:
        for i in range(200):
            reg.record(f"op-{tid % 4}", float(i), error=(i % 10 == 0))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(push, range(8)))

    snap = reg.snapshot()
    assert snap.total_calls == 1600
    assert snap.total_errors == 160


@pytest.mark.parametrize(
    ("country", "category", "usd", "expect_duty_free"),
    [
        ("US", "electronics", "199.99", True),
        ("US", "electronics", "200.00", True),
        ("US", "electronics", "200.01", False),
        ("US", "food_beverage", "150.00", True),
        ("US", "food_beverage", "150.01", False),
        ("JP", "clothing", "150.00", True),
        ("JP", "clothing", "150.01", False),
        ("DE", "stationery", "149.99", True),
        ("DE", "stationery", "155.00", False),
    ],
)
def test_import_tax_de_minimis_exact_boundaries(country, category, usd, expect_duty_free):
    est = estimate_korean_import_tax(
        goods_and_local_usd=Decimal(usd),
        intl_shipping_usd=Decimal("15"),
        usd_to_krw=Decimal("1400"),
        dispatch_country=country,
        category=category,
    )
    assert est.is_duty_free is expect_duty_free
    if expect_duty_free:
        assert est.total_import_tax_krw == 0
    else:
        assert est.total_import_tax_krw > 0


@pytest.mark.parametrize(
    ("amount", "currency", "expected_minor"),
    [
        ("50000", "KRW", 50000),
        ("12800", "JPY", 12800),
        ("3500", "TWD", 3500),
        ("199.99", "USD", 19999),
        ("85.50", "EUR", 8550),
        ("12.345678", "USDC", 12345678),
        ("0.000001", "EURC", 1),
    ],
)
def test_currency_minor_unit_exact_roundtrips(amount, currency, expected_minor):
    minor = to_minor_units(amount, currency)
    assert minor == expected_minor
    assert from_minor_units(minor, currency) == Decimal(amount)


@pytest.mark.parametrize(
    ("title", "expected_unit", "expected_total"),
    [
        ("삼다수 2L x 6병", "ml", Decimal("12000")),
        ("생수 500mL 20개입", "ml", Decimal("10000")),
        ("원두커피 1.5kg", "g", Decimal("1500")),
        ("텀블러 16 fl oz", "ml", Decimal("473.1760")),
        ("양말 5켤레 10개입", "count", Decimal("10")),
    ],
)
def test_unit_normalizer_diverse_formats(title, expected_unit, expected_total):
    spec = normalize_product_spec(title)
    assert spec.base_unit == expected_unit
    assert spec.total_base_quantity == expected_total


@pytest.mark.parametrize(
    ("text", "expected_budget", "expected_date"),
    [
        ("생수 내일까지 1만 5천원 안에서 사줘", 15000, "2026-12-08"),
        ("커피 모레까지 3.5만원 이하로", 35000, "2026-12-09"),
        ("텀블러 3일 안에 25,000원 이내", 25000, "2026-12-10"),
        ("키보드 다음 주 수요일까지 15만원 한도", 150000, "2026-12-16"),
        ("만년필 12월 25일까지 20만원 안에서", 200000, "2026-12-25"),
    ],
)
def test_nl_parser_korean_budget_and_relative_date_variants(text, expected_budget, expected_date):
    monday = datetime(2026, 12, 7, 10, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    parsed = parse_purchase_request(text, now=monday)
    assert parsed.budget_krw == expected_budget
    assert parsed.deadline_kr is not None
    assert parsed.deadline_kr.date().isoformat() == expected_date
