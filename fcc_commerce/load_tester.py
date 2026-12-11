"""외부 소켓 없이도 동시 주문·일회성 승인 경합·처리량(TPS)·지연(p95)을 계측하는 인프로세스 부하 테스트 엔진."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from pydantic import BaseModel

from fcc_commerce.order_engine import LiveQuoteCheck, OrderWorkflowEngine
from fcc_commerce.pg_adapters import MockPaymentGateway
from fcc_commerce.repository import CommerceDatabase


class LoadBenchmarkReport(BaseModel):
    workers: int
    total_orders_attempted: int
    orders_confirmed: int
    duplicate_token_attacks_blocked: int
    pg_charge_calls: int
    duration_sec: float
    throughput_ops_per_sec: float
    p95_latency_ms: float
    zero_double_charge: bool


def run_inprocess_load_benchmark(*, workers: int = 6, ops_per_worker: int = 15) -> LoadBenchmarkReport:
    """멀티스레드 환경에서 주문 생성·일회성 승인·동시 중복 결제 공격 차단을 부하 테스트한다."""
    latencies: list[float] = []
    lat_lock = threading.Lock()
    confirmed = 0
    blocked = 0
    stat_lock = threading.Lock()

    with CommerceDatabase(":memory:") as db:
        engine = OrderWorkflowEngine(db)
        pg = MockPaymentGateway()

        def _worker(wid: int) -> None:
            nonlocal confirmed, blocked
            for idx in range(ops_per_worker):
                t0 = time.perf_counter()
                buyer = f"load-buyer-{wid}"
                order = engine.create_order(
                    buyer_id=buyer,
                    quote_id=f"q-{wid}-{idx}",
                    product_key=f"pk-{idx % 5}",
                    title=f"부하 테스트 상품 {idx}",
                    seller="국내마트",
                    amount_minor=15000,
                    total_krw=15000,
                    payment_route="card",
                )
                apr = engine.issue_one_time_approval(
                    buyer_id=buyer,
                    order_id=order.order_id,
                    max_krw_limit=15000,
                )
                out = engine.execute_approved_payment(
                    buyer_id=buyer,
                    order_id=order.order_id,
                    raw_token=apr.raw_token,
                    live_quote=LiveQuoteCheck(current_amount_minor=15000, current_total_krw=15000),
                    pg=pg,
                )
                replayed_blocked = False
                try:
                    engine.execute_approved_payment(
                        buyer_id=buyer,
                        order_id=order.order_id,
                        raw_token=apr.raw_token,
                        live_quote=LiveQuoteCheck(current_amount_minor=15000, current_total_krw=15000),
                        pg=pg,
                    )
                except ValueError:
                    replayed_blocked = True

                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                with lat_lock:
                    latencies.append(elapsed_ms)
                with stat_lock:
                    if out.status == "CONFIRMED":
                        confirmed += 1
                    if replayed_blocked:
                        blocked += 1

        t_start = time.perf_counter()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_worker, w) for w in range(workers)]
            for f in futs:
                f.result()
        duration = max(1e-6, time.perf_counter() - t_start)

        latencies.sort()
        p95 = latencies[int(0.95 * (len(latencies) - 1))] if latencies else 0.0
        total_ops = workers * ops_per_worker
        return LoadBenchmarkReport(
            workers=workers,
            total_orders_attempted=total_ops,
            orders_confirmed=confirmed,
            duplicate_token_attacks_blocked=blocked,
            pg_charge_calls=pg.charge_call_count,
            duration_sec=round(duration, 3),
            throughput_ops_per_sec=round(total_ops / duration, 1),
            p95_latency_ms=round(p95, 2),
            zero_double_charge=(pg.charge_call_count == confirmed == total_ops and blocked == total_ops),
        )
