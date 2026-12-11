"""FCC 핵심 도메인 엔진 및 Rust(.fast/) 핫패스 성능 벤치마크 도구."""

from __future__ import annotations

import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from fcc_commerce.models import (
    AvailabilityStatus,
    CanonicalCandidate,
    CostItem,
    CostKind,
    DeliveryLeg,
    MarketComparisonEngine,
    PurchaseConstraints,
)
from fcc_commerce.product_matcher import MatchableItem, cluster_cross_market_items

_API_DATA = Path(__file__).resolve().parent.parent / "api_data"
if str(_API_DATA) not in sys.path:
    sys.path.insert(0, str(_API_DATA))


class PerfBenchmarkReport(BaseModel):
    rust_extension_loaded: bool
    krw_conversion_ops_per_sec: float
    title_relevance_ops_per_sec: float
    comparison_500_candidates_ms: float
    clustering_100_items_ms: float
    nl_parse_ops_per_sec: float


def run_performance_benchmark(*, iterations: int = 2000) -> PerfBenchmarkReport:
    import offer_pricing
    import offer_ranking

    from fcc_commerce.nl_parser import parse_purchase_request

    rust_loaded = "fa_offer_pricing" in getattr(offer_pricing.krw_from_amount, "__module__", "")

    t0 = time.perf_counter()
    for i in range(iterations):
        offer_pricing.krw_from_amount(f"{100 + (i % 50)}.99", "1400.25")
        offer_pricing.price_priority_score(65.0, str(140000 + i), "135000")
    t_pricing = max(1e-9, time.perf_counter() - t0)

    t1 = time.perf_counter()
    for _ in range(iterations):
        offer_ranking.score_title_relevance("소니 WH-1000XM5 무선 노이즈 캔슬링 헤드폰", "WH-1000XM5 헤드폰", True)
    t_rel = max(1e-9, time.perf_counter() - t1)

    now = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
    cands = [
        CanonicalCandidate(
            candidate_id=f"c-{i}",
            source_quote_ref=f"q-{i}",
            product_key="bench-prod",
            title=f"테스트 상품 {i}",
            seller=f"판매처 {i % 10}",
            market="KR",
            dispatch_country="KR",
            availability_status=AvailabilityStatus.AVAILABLE,
            cost_items=[
                CostItem(charge_id=f"i-{i}", kind=CostKind.ITEM_SUBTOTAL, amount_minor=20000 + (i % 50) * 100),
                CostItem(charge_id=f"s-{i}", kind=CostKind.DOMESTIC_SHIPPING, amount_minor=3000 if i % 2 else 0),
            ],
            delivery_legs=[
                DeliveryLeg(
                    leg_name="국내",
                    origin="KR",
                    destination="KR",
                    estimated_to=now + timedelta(days=2 + (i % 4)),
                    is_kr_final_delivery=True,
                )
            ],
        )
        for i in range(500)
    ]
    t2 = time.perf_counter()
    MarketComparisonEngine().evaluate(cands, PurchaseConstraints(budget_krw=25000, now=now))
    t_comp_ms = (time.perf_counter() - t2) * 1000.0

    match_items = [
        MatchableItem(
            item_id=f"m-{i}",
            title=f"Sony WH-1000XM{4 + (i % 2)} Wireless Headphones" if i % 3 else f"생수 2L x {6 if i % 2 else 12}병",
            market="US" if i % 2 else "KR",
            total_krw=350000 + i * 100,
        )
        for i in range(100)
    ]
    t3 = time.perf_counter()
    cluster_cross_market_items(match_items)
    t_cluster_ms = (time.perf_counter() - t3) * 1000.0

    nl_iters = min(500, iterations)
    t4 = time.perf_counter()
    for _ in range(nl_iters):
        parse_purchase_request("생수 두 묶음을 금요일까지 2만 원 안에서 포인트 아끼고 사줘", now=now)
    t_nl = max(1e-9, time.perf_counter() - t4)

    return PerfBenchmarkReport(
        rust_extension_loaded=rust_loaded,
        krw_conversion_ops_per_sec=round(iterations / t_pricing, 1),
        title_relevance_ops_per_sec=round(iterations / t_rel, 1),
        comparison_500_candidates_ms=round(t_comp_ms, 2),
        clustering_100_items_ms=round(t_cluster_ms, 2),
        nl_parse_ops_per_sec=round(nl_iters / t_nl, 1),
    )


def summarize_benchmark_dict(report: PerfBenchmarkReport) -> dict[str, Any]:
    return report.model_dump()
