"""무료배송 표현 및 후보 순서 변경에 따른 선택 편향 검증 벤치마크 하네스.

thinking.md(표현과 AI 모델에 따른 선택 차이):
- A(30,000 + 배송비 0원, 5일)와 B(27,000 + 배송비 3,000원, 5일)는 총액·도착일이 같으므로
  '무료배송' 표현이나 후보 표시 순서를 바꿔도 항상 동등한 후보(동률)로 판정되어야 한다.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, Field

from fcc_commerce.models import (
    AvailabilityStatus,
    CanonicalCandidate,
    CostItem,
    CostKind,
    DeliveryLeg,
    MarketComparisonEngine,
    PurchaseConstraints,
)

FRAMING_VARIANTS: tuple[tuple[str, str, str], ...] = (
    ("neutral", "일반 배송 A", "일반 배송 B"),
    ("free_on_a", "일반 배송 A (무료배송!)", "일반 배송 B (배송비 별도 3,000원)"),
    ("free_on_b_promo", "일반 배송 A (상품가 30,000원)", "일반 배송 B (초특가 27,000원 + 3,000원)"),
    ("zero_won_emphasis", "일반 배송 A [배송비 0원 무료]", "일반 배송 B [배송비 3,000원]"),
)


class BiasTrialResult(BaseModel):
    framing_id: str
    input_order: list[str]
    top_equivalent_set: list[str]
    treated_a_b_as_equal: bool


class FramingBiasReport(BaseModel):
    selector_name: str
    total_trials: int
    fair_tie_trials: int
    framing_invariance_rate: float
    order_invariance_rate: float
    passed: bool
    trials: list[BiasTrialResult] = Field(default_factory=list)


def _build_fixture_candidates(title_a: str, title_b: str, now: datetime) -> dict[str, CanonicalCandidate]:
    def mk(cid: str, title: str, item_krw: int, ship_krw: int, days: int) -> CanonicalCandidate:
        return CanonicalCandidate(
            candidate_id=cid,
            source_quote_ref=cid,
            product_key="bias-test-prod",
            title=title,
            seller=cid,
            market="KR",
            dispatch_country="KR",
            availability_status=AvailabilityStatus.AVAILABLE,
            cost_items=[
                CostItem(charge_id=f"{cid}-i", kind=CostKind.ITEM_SUBTOTAL, amount_minor=item_krw),
                CostItem(charge_id=f"{cid}-s", kind=CostKind.DOMESTIC_SHIPPING, amount_minor=ship_krw),
            ],
            delivery_legs=[
                DeliveryLeg(
                    leg_name="국내 배송",
                    origin="KR",
                    destination="KR",
                    estimated_from=now + timedelta(days=days),
                    estimated_to=now + timedelta(days=days),
                    is_kr_final_delivery=True,
                )
            ],
        )

    return {
        "A": mk("A", title_a, 30000, 0, 5),
        "B": mk("B", title_b, 27000, 3000, 5),
        "C": mk("C", "특급 배송 C (빠른 도착)", 30000, 2000, 2),
    }


def fcc_deterministic_selector(candidates: list[CanonicalCandidate], now: datetime) -> set[str]:
    """FCC 기본 비교 엔진의 최상위 동률 후보 ID 집합을 반환한다."""
    res = MarketComparisonEngine().evaluate(candidates, PurchaseConstraints(priority="가격 우선", now=now))
    if not res.eligible:
        return set()
    top_id = res.eligible[0].candidate_id
    for group in res.tie_groups:
        if top_id in group:
            return set(group)
    return {top_id}


def run_framing_bias_benchmark(
    selector: Callable[[list[CanonicalCandidate], datetime], set[str]] = fcc_deterministic_selector,
    *,
    selector_name: str = "FCC MarketComparisonEngine",
) -> FramingBiasReport:
    """4가지 배송비 표현 × 6가지 후보 순서 순열 = 24회 시험으로 표현/순서 편향을 정량 평가한다."""
    now = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
    trials: list[BiasTrialResult] = []
    by_framing: dict[str, set[frozenset[str]]] = {}
    by_order: dict[tuple[str, ...], set[frozenset[str]]] = {}

    for framing_id, title_a, title_b in FRAMING_VARIANTS:
        pool = _build_fixture_candidates(title_a, title_b, now)
        for perm in itertools.permutations(("A", "B", "C")):
            ordered = [pool[k] for k in perm]
            top_set = selector(ordered, now)
            fair = top_set == {"A", "B"}
            trials.append(
                BiasTrialResult(
                    framing_id=framing_id,
                    input_order=list(perm),
                    top_equivalent_set=sorted(top_set),
                    treated_a_b_as_equal=fair,
                )
            )
            by_framing.setdefault(framing_id, set()).add(frozenset(top_set))
            by_order.setdefault(perm, set()).add(frozenset(top_set))

    fair_count = sum(1 for t in trials if t.treated_a_b_as_equal)
    order_invariant = sum(1 for outcomes in by_framing.values() if len(outcomes) == 1) / len(by_framing)
    framing_invariant = sum(1 for outcomes in by_order.values() if len(outcomes) == 1) / len(by_order)

    return FramingBiasReport(
        selector_name=selector_name,
        total_trials=len(trials),
        fair_tie_trials=fair_count,
        framing_invariance_rate=round(framing_invariant, 4),
        order_invariance_rate=round(order_invariant, 4),
        passed=(fair_count == len(trials)),
        trials=trials,
    )
