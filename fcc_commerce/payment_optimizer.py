"""장바구니별 쿠폰·포인트·결제수단 조합 최적화 엔진.

README.md(가상 견적 표)와 DATA_SOURCES.md(포인트 잔액 부족·미래 적립 한도 제외) 규칙을 순수 함수로 구현한다.
"""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_FLOOR, Decimal
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field

from fcc_commerce.models import PointPolicy, utc_now


class CouponKind(str, Enum):
    UNIVERSAL = "universal"  # 공통/장바구니 쿠폰
    ADDITIONAL = "additional"  # 중복/추가 쿠폰
    PAYMENT_EXCLUSIVE = "payment_exclusive"  # 특정 결제수단 전용(일부 쿠폰과 배타)


class Coupon(BaseModel):
    model_config = ConfigDict(frozen=True)

    coupon_id: str
    name: str
    kind: CouponKind = CouponKind.UNIVERSAL
    flat_discount_krw: int = 0
    rate_bps: int = 0  # 예: 500 = 5%
    max_discount_krw: int | None = None
    min_order_krw: int = 0
    apply_order: int = 10  # 낮을수록 먼저 적용
    stackable: bool = True
    exclusive_with_ids: list[str] = Field(default_factory=list)
    exclusive_with_points: bool = False
    allowed_payment_methods: list[str] = Field(default_factory=list)  # 비어있으면 전체 허용
    valid_until: datetime | None = None
    already_applied_in_cart: bool = False

    def compute_discount(self, base_krw: int, now: datetime) -> tuple[int, str | None]:
        if self.valid_until is not None and self.valid_until <= now:
            return 0, f"쿠폰 만료 ({self.name})"
        if base_krw < self.min_order_krw:
            return 0, f"최소 구매액 미달 ({self.name}: {self.min_order_krw:,}원 필요)"
        raw = self.flat_discount_krw
        if self.rate_bps > 0:
            pct = int(
                (Decimal(base_krw) * Decimal(self.rate_bps) / Decimal(10_000)).quantize(
                    Decimal("1"), rounding=ROUND_FLOOR
                )
            )
            raw += pct
        if self.max_discount_krw is not None:
            raw = min(raw, self.max_discount_krw)
        return max(0, min(raw, base_krw)), None


class PaymentMethodSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    method_id: str
    name: str
    channel: str = "card"  # card | naverpay | kakaopay | tosspay | foreign_pg | stablecoin
    min_payable_krw: int = 0
    instant_discount_krw: int = 0
    instant_discount_bps: int = 0
    instant_discount_cap_krw: int | None = None
    exclusive_with_coupon_ids: list[str] = Field(default_factory=list)
    billing_discount_krw: int = 0
    billing_discount_conditional: bool = True
    future_reward_krw: int = 0
    supports_point_split: bool = True


class PointAccountState(BaseModel):
    """사용자 승인 한도와 실제 계정 잔액을 분리해 보관한다 (DATA_SOURCES.md)."""

    model_config = ConfigDict(frozen=True)

    approved_limit_points: int = 0
    actual_available_points: int = 0
    min_redeem_unit: int = 1
    max_redeem_ratio_bps: int = 10_000  # 100%
    allow_partial_redemption: bool = True
    requested_points: int | None = None  # 특정 포인트 차감 시나리오 지정 시


class PaymentPathQuote(BaseModel):
    path_id: str
    label: str
    payment_method_id: str
    payment_method_name: str
    base_total_krw: int
    applied_coupons: list[str] = Field(default_factory=list)
    coupon_discount_krw: int = 0
    instant_payment_discount_krw: int = 0
    points_used_krw: int = 0
    cash_now_krw: int  # 지금 낼 금액 (승인 한도 판정 기준)
    total_spend_with_points_krw: int  # 지금 낼 금액 + 사용 보유 포인트
    conditional_billing_discount_krw: int = 0
    effective_benefit_price_krw: int  # 참고용 혜택가 (청구할인 반영, 한도 차감 불가)
    future_rewards_krw: int = 0  # 추후 적립 (한도 차감 불가)
    eligible: bool = True
    rejection_reasons: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class PaymentOptimizationResult(BaseModel):
    selected: PaymentPathQuote | None = None
    eligible_paths: list[PaymentPathQuote] = Field(default_factory=list)
    rejected_paths: list[PaymentPathQuote] = Field(default_factory=list)
    needs_user_decision: bool = False
    decision_prompt: str | None = None


def _valid_coupon_subsets(coupons: list[Coupon], now: datetime) -> list[list[Coupon]]:
    """유효하고 서로 충돌하지 않는 쿠폰 조합(공집합 포함)을 생성한다."""
    active = [c for c in coupons if c.valid_until is None or c.valid_until > now]
    active.sort(key=lambda c: (c.apply_order, c.coupon_id))
    subsets: list[list[Coupon]] = [[]]

    for coupon in active:
        new_sets: list[list[Coupon]] = []
        for existing in subsets:
            if not existing:
                new_sets.append([coupon])
                continue
            can_stack = coupon.stackable and all(prev.stackable for prev in existing)
            conflict = any(
                coupon.coupon_id in prev.exclusive_with_ids or prev.coupon_id in coupon.exclusive_with_ids
                for prev in existing
            )
            if can_stack and not conflict:
                new_sets.append([*existing, coupon])
        subsets.extend(new_sets)

    # 중복 조합 제거
    deduped: list[list[Coupon]] = []
    seen: set[tuple[str, ...]] = set()
    for combo in subsets:
        key = tuple(c.coupon_id for c in combo)
        if key not in seen:
            seen.add(key)
            deduped.append(combo)
    return deduped


def _apply_coupons(base_krw: int, combo: list[Coupon], now: datetime) -> tuple[int, list[str], list[str]]:
    remaining = base_krw
    total_discount = 0
    applied: list[str] = []
    errors: list[str] = []
    for coupon in sorted(combo, key=lambda c: (c.apply_order, c.coupon_id)):
        if coupon.already_applied_in_cart:
            applied.append(f"{coupon.name}(장바구니 기적용)")
            continue
        disc, err = coupon.compute_discount(remaining, now)
        if err:
            errors.append(err)
            return 0, [], errors
        total_discount += disc
        remaining = max(0, remaining - disc)
        applied.append(coupon.name)
    return total_discount, applied, errors


def optimize_payment_paths(
    *,
    item_subtotal_krw: int,
    shipping_krw: int,
    payment_methods: list[PaymentMethodSpec],
    coupons: list[Coupon] | None = None,
    points: PointAccountState | None = None,
    budget_krw: int | None = None,
    point_policy: PointPolicy = PointPolicy.UNSPECIFIED,
    now: datetime | None = None,
) -> PaymentOptimizationResult:
    """장바구니 총액에서 가능한 모든 쿠폰·포인트·결제수단 조합을 평가하고 최적 경로를 선택한다."""
    ts = now or utc_now()
    base_total = item_subtotal_krw + shipping_krw
    coupon_list = coupons or []
    pts = points or PointAccountState()
    subsets = _valid_coupon_subsets(coupon_list, ts)

    all_paths: list[PaymentPathQuote] = []
    seen_signatures: set[tuple] = set()

    for method in payment_methods:
        for combo in subsets:
            # 결제수단 제한/배타성 검사
            if any(c.allowed_payment_methods and method.method_id not in c.allowed_payment_methods for c in combo):
                continue
            if any(c.coupon_id in method.exclusive_with_coupon_ids for c in combo):
                continue

            coupon_disc, applied_names, combo_errors = _apply_coupons(base_total, combo, ts)
            if combo_errors:
                continue

            after_coupon = max(0, base_total - coupon_disc)
            inst_disc = method.instant_discount_krw
            if method.instant_discount_bps > 0:
                inst_disc += int(
                    (Decimal(after_coupon) * Decimal(method.instant_discount_bps) / Decimal(10_000)).quantize(
                        Decimal("1"), rounding=ROUND_FLOOR
                    )
                )
            if method.instant_discount_cap_krw is not None:
                inst_disc = min(inst_disc, method.instant_discount_cap_krw)
            inst_disc = min(inst_disc, after_coupon)
            after_instant = max(0, after_coupon - inst_disc)

            # 포인트 사용 후보 시나리오: 0P(보존) + 가능한 포인트 차감
            point_candidates: list[tuple[int, list[str], list[str]]] = [(0, [], [])]
            points_blocked = any(c.exclusive_with_points for c in combo) or not method.supports_point_split
            if not points_blocked and (pts.approved_limit_points > 0 or pts.requested_points):
                max_by_ratio = int(
                    (Decimal(after_instant) * Decimal(pts.max_redeem_ratio_bps) / Decimal(10_000)).quantize(
                        Decimal("1"), rounding=ROUND_FLOOR
                    )
                )
                unit = max(1, pts.min_redeem_unit)
                desired = pts.requested_points if pts.requested_points is not None else pts.approved_limit_points
                desired = min(desired, pts.approved_limit_points, max_by_ratio, after_instant)
                desired = (desired // unit) * unit

                if desired > 0:
                    if pts.actual_available_points >= desired:
                        point_candidates.append((desired, [], []))
                    else:
                        # DATA_SOURCES.md: 승인 6,000P, 실제 잔액 2,000P -> 6,000P 제외, 부분 사용 재계산
                        point_candidates.append(
                            (
                                desired,
                                [
                                    f"보유 포인트 잔액 부족 "
                                    f"(필요 {desired:,}P, 실제 잔액 {pts.actual_available_points:,}P)"
                                ],
                                [],
                            )
                        )
                        if pts.allow_partial_redemption:
                            partial = min(pts.actual_available_points, max_by_ratio, after_instant)
                            partial = (partial // unit) * unit
                            if partial > 0:
                                point_candidates.append(
                                    (
                                        partial,
                                        [],
                                        [f"잔액에 맞춰 {partial:,}P 부분 사용으로 재계산함"],
                                    )
                                )

            for used_pts, extra_rej, notes in point_candidates:
                cash_now = max(0, after_instant - used_pts)
                reasons = list(extra_rej)

                # 포인트 차감 후 남은 금액을 해당 결제수단으로 낼 수 있는지 검사
                if cash_now > 0 and cash_now < method.min_payable_krw:
                    reasons.append(
                        f"결제수단 최소 결제액 미달 (잔액 {cash_now:,}원 < 최소 {method.min_payable_krw:,}원)"
                    )

                # 핵심 규칙: 미래 적립과 청구 시점 할인은 현재 지출 한도에서 빼지 않는다.
                if budget_krw is not None and cash_now > budget_krw:
                    over = cash_now - budget_krw
                    reasons.append(
                        f"현재 지출 한도 초과 (+{over:,}원, 지금 낼 금액 {cash_now:,}원 > 한도 {budget_krw:,}원)"
                    )

                billing_disc = min(method.billing_discount_krw, cash_now)
                benefit_price = max(0, cash_now - billing_disc)

                sig = (
                    method.method_id,
                    tuple(applied_names),
                    used_pts,
                    cash_now,
                    bool(reasons),
                )
                if sig in seen_signatures:
                    continue
                seen_signatures.add(sig)

                parts = [method.name]
                if applied_names:
                    parts.append(" + ".join(applied_names))
                if used_pts > 0:
                    parts.append(f"포인트 {used_pts:,}P 사용")
                label = " / ".join(parts)

                all_paths.append(
                    PaymentPathQuote(
                        path_id=f"{method.method_id}:{'+'.join(c.coupon_id for c in combo) or 'none'}:{used_pts}p",
                        label=label,
                        payment_method_id=method.method_id,
                        payment_method_name=method.name,
                        base_total_krw=base_total,
                        applied_coupons=applied_names,
                        coupon_discount_krw=coupon_disc,
                        instant_payment_discount_krw=inst_disc,
                        points_used_krw=used_pts,
                        cash_now_krw=cash_now,
                        total_spend_with_points_krw=cash_now + used_pts,
                        conditional_billing_discount_krw=billing_disc,
                        effective_benefit_price_krw=benefit_price,
                        future_rewards_krw=method.future_reward_krw,
                        eligible=len(reasons) == 0,
                        rejection_reasons=reasons,
                        notes=notes,
                    )
                )

    eligible = [p for p in all_paths if p.eligible]
    rejected = [p for p in all_paths if not p.eligible]

    def sort_key(p: PaymentPathQuote) -> tuple:
        if point_policy == PointPolicy.MINIMIZE_CASH:
            return (p.cash_now_krw, p.points_used_krw, -p.future_rewards_krw, p.path_id)
        if point_policy == PointPolicy.PRESERVE:
            return (p.total_spend_with_points_krw, p.points_used_krw, p.cash_now_krw, -p.future_rewards_krw, p.path_id)
        return (p.total_spend_with_points_krw, p.cash_now_krw, p.points_used_krw, p.path_id)

    eligible.sort(key=sort_key)

    needs_decision = False
    decision_prompt: str | None = None
    if point_policy == PointPolicy.UNSPECIFIED and len(eligible) >= 2:
        preserve_best = min(eligible, key=lambda p: (p.total_spend_with_points_krw, p.points_used_krw, p.cash_now_krw))
        cash_best = min(eligible, key=lambda p: (p.cash_now_krw, p.points_used_krw))
        if preserve_best.path_id != cash_best.path_id:
            cash_saved = preserve_best.cash_now_krw - cash_best.cash_now_krw
            extra_pts = cash_best.points_used_krw - preserve_best.points_used_krw
            needs_decision = True
            decision_prompt = (
                f"현금 지출을 {cash_saved:,}원 줄이기 위해 보유 포인트 {extra_pts:,}P를 사용하시겠습니까? "
                f"(보존 시 {preserve_best.cash_now_krw:,}원+{preserve_best.points_used_krw:,}P / "
                f"포인트 사용 시 {cash_best.cash_now_krw:,}원+{cash_best.points_used_krw:,}P)"
            )

    selected = eligible[0] if eligible else None
    return PaymentOptimizationResult(
        selected=selected,
        eligible_paths=eligible,
        rejected_paths=rejected,
        needs_user_decision=needs_decision,
        decision_prompt=decision_prompt,
    )
