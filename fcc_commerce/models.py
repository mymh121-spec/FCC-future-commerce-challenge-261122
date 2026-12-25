"""공통 비교 스키마, 최소 화폐 단위 정수 모델, 이중 합산 방지 및 동률 비교 엔진.

architecture.md · DATA_SOURCES.md · thinking.md의 공통 비교 규격을 Pydantic v2로 강제한다.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from decimal import ROUND_HALF_EVEN, Decimal
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from api_data.offer_kind import PricePriority

CURRENCY_MINOR_DECIMALS: dict[str, int] = {
    "KRW": 0,
    "JPY": 0,
    "JPYC": 0,
    "TWD": 0,
    "USD": 2,
    "EUR": 2,
    "GBP": 2,
    "AUD": 2,
    "CNH": 2,
    "CNY": 2,
    "USDC": 6,
    "USDT": 6,
    "EURC": 6,
}

CURRENCY_ALIASES: dict[str, str] = {"CNY": "CNH"}


def minor_decimals(currency: str) -> int:
    return CURRENCY_MINOR_DECIMALS.get(currency.strip().upper(), 2)


def to_minor_units(amount: Decimal | int | str, currency: str) -> int:
    """통화별 최소 화폐 단위 정수로 변환한다 (예: KRW 1원, USD 1센트, USDC 10^-6)."""
    dec = Decimal(str(amount))
    scale = minor_decimals(currency)
    factor = Decimal(10) ** scale
    return int((dec * factor).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN))


def from_minor_units(amount_minor: int, currency: str) -> Decimal:
    scale = minor_decimals(currency)
    return Decimal(amount_minor) / (Decimal(10) ** scale)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class VerificationStatus(str, Enum):
    SOURCE_CONFIRMED = "source_confirmed"
    USER_CONFIRMED = "user_confirmed"
    ESTIMATED = "estimated"
    UNKNOWN = "unknown"


class FulfillmentRoute(str, Enum):
    DOMESTIC = "domestic"
    CROSS_BORDER_DIRECT = "cross_border_direct"
    CROSS_BORDER_FORWARDER = "cross_border_forwarder"
    DIGITAL = "digital"
    UNKNOWN = "unknown"


class AvailabilityStatus(str, Enum):
    AVAILABLE = "available"
    FOR_SALE = "for_sale"
    BACKORDER = "backorder"
    SOLD_OUT = "sold_out"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"
    LOOKUP_FAILED = "lookup_failed"


class ChargeStage(str, Enum):
    CHECKOUT_NOW = "checkout_now"
    FORWARDER_LATER = "forwarder_later"
    CUSTOMS_LATER = "customs_later"
    POST_BILLING_DISCOUNT = "post_billing_discount"
    FUTURE_REWARD = "future_reward"


class CostKind(str, Enum):
    ITEM_SUBTOTAL = "item_subtotal"
    DOMESTIC_SHIPPING = "domestic_shipping"
    REMOTE_AREA_SURCHARGE = "remote_area_surcharge"
    LOCAL_SALES_TAX = "local_sales_tax"
    LOCAL_SHIPPING = "local_shipping"
    INTL_SHIPPING = "intl_shipping"
    FORWARDER_SERVICE_FEE = "forwarder_service_fee"
    IMPORT_DUTY = "import_duty"
    IMPORT_VAT = "import_vat"
    CUSTOMS_FEE = "customs_fee"
    COUPON_DISCOUNT = "coupon_discount"
    INSTANT_CARD_DISCOUNT = "instant_card_discount"
    POINT_REDEMPTION = "point_redemption"
    BILLING_CARD_DISCOUNT = "billing_card_discount"
    FX_MARKUP = "fx_markup"
    NETWORK_GAS_FEE = "network_gas_fee"
    TOPUP_FEE = "topup_fee"
    FUTURE_REWARD_POINTS = "future_reward_points"


class PointPolicy(str, Enum):
    PRESERVE = "preserve"
    MINIMIZE_CASH = "minimize_cash"
    UNSPECIFIED = "unspecified"


class ObservedValue(BaseModel):
    """출처·확인 시각·만료 시각·확인 상태를 보존하는 공통 관측값."""

    model_config = ConfigDict(frozen=True)

    field: str
    value: Any = None
    unit: str | None = None
    source_ref: str
    observed_at: datetime = Field(default_factory=utc_now)
    valid_until: datetime | None = None
    status: VerificationStatus = VerificationStatus.SOURCE_CONFIRMED


class FxRateQuote(BaseModel):
    """환율 출처·기준 시각·수수료·반올림 규칙을 기록하는 환율 스냅샷."""

    model_config = ConfigDict(frozen=True)

    base_currency: str
    quote_currency: str = "KRW"
    rate: Decimal
    source_ref: str
    observed_at: datetime = Field(default_factory=utc_now)
    rate_date: str | None = None
    fee_bps: int = 0
    rounding_rule: str = "ROUND_HALF_EVEN"
    status: VerificationStatus = VerificationStatus.ESTIMATED

    @field_validator("base_currency", "quote_currency")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("rate")
    @classmethod
    def _positive_rate(cls, value: Decimal) -> Decimal:
        if not value.is_finite() or value <= 0:
            raise ValueError("환율은 0보다 큰 유한한 십진수여야 합니다.")
        return value

    def effective_rate(self) -> Decimal:
        if self.fee_bps <= 0:
            return self.rate
        return self.rate * (Decimal(10_000 + self.fee_bps) / Decimal(10_000))


class CostItem(BaseModel):
    """architecture.md의 cost_items[] 항목. 할인은 음수 amount_minor로 기록한다."""

    model_config = ConfigDict(frozen=True)

    charge_id: str
    kind: CostKind
    amount_minor: int | None = None
    currency: str = "KRW"
    charge_stage: ChargeStage = ChargeStage.CHECKOUT_NOW
    included_in_checkout: bool = False
    required_for_total: bool = True
    source_ref: str = "seller_quote"
    status: VerificationStatus = VerificationStatus.SOURCE_CONFIRMED
    label: str = ""

    @field_validator("currency")
    @classmethod
    def _norm_currency(cls, value: str) -> str:
        return value.strip().upper()

    @model_validator(mode="after")
    def _validate_unknown(self) -> CostItem:
        if self.status == VerificationStatus.UNKNOWN and self.amount_minor is not None:
            raise ValueError("미확인(UNKNOWN) 비용 항목에 임의 금액(0 포함)을 채울 수 없습니다.")
        if self.status != VerificationStatus.UNKNOWN and self.amount_minor is None:
            raise ValueError("확인 또는 추정 비용 항목에는 amount_minor가 필요합니다.")
        return self

    def major_amount(self) -> Decimal | None:
        if self.amount_minor is None:
            return None
        return from_minor_units(self.amount_minor, self.currency)


class DeliveryLeg(BaseModel):
    """직배송 또는 배대지 경유의 배송 구간. 배대지 도착과 한국 수령을 엄격히 분리한다."""

    model_config = ConfigDict(frozen=True)

    leg_name: str
    origin: str
    destination: str
    carrier: str | None = None
    estimated_from: datetime | None = None
    estimated_to: datetime | None = None
    status: VerificationStatus = VerificationStatus.ESTIMATED
    is_kr_final_delivery: bool = False


class MoneyAmount(BaseModel):
    """명시적 통화와 최소 화폐 단위 정수를 함께 보관하는 금액."""

    model_config = ConfigDict(frozen=True)

    amount_minor: int
    currency: str = "KRW"

    @field_validator("currency")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.strip().upper()

    @classmethod
    def from_major(cls, amount: Decimal | int | str, currency: str = "KRW") -> MoneyAmount:
        return cls(amount_minor=to_minor_units(amount, currency), currency=currency)

    def major(self) -> Decimal:
        return from_minor_units(self.amount_minor, self.currency)


def convert_minor_to_krw(
    amount_minor: int,
    currency: str,
    fx_rates: dict[str, FxRateQuote],
) -> tuple[int | None, VerificationStatus]:
    code = currency.strip().upper()
    if code == "KRW":
        return amount_minor, VerificationStatus.SOURCE_CONFIRMED
    resolved = CURRENCY_ALIASES.get(code, code)
    quote = fx_rates.get(code) or fx_rates.get(resolved)
    if quote is None:
        return None, VerificationStatus.UNKNOWN
    major = from_minor_units(amount_minor, code)
    krw = int((major * quote.effective_rate()).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN))
    return krw, quote.status


class CanonicalCandidate(BaseModel):
    """국내·국외 수집 결과를 통일하는 공통 비교 후보."""

    candidate_id: str
    source_quote_ref: str
    product_key: str
    title: str
    seller: str
    product_url: str = ""
    variant_attributes: dict[str, Any] = Field(default_factory=dict)
    requested_quantity: int = 1
    normalized_quantity: Decimal | None = None
    normalized_unit: str | None = None

    market: str
    dispatch_country: str | None = None
    origin_country: str | None = None
    fulfillment_route: FulfillmentRoute = FulfillmentRoute.UNKNOWN

    availability_status: AvailabilityStatus = AvailabilityStatus.UNKNOWN
    available_quantity: int | None = None
    quantity_limit: int | None = None
    route_status: VerificationStatus = VerificationStatus.UNKNOWN

    checkout_amount: MoneyAmount | None = None
    cost_items: list[CostItem] = Field(default_factory=list)
    fx_rates: list[FxRateQuote] = Field(default_factory=list)

    known_subtotal_krw: int | None = None
    total_to_door_krw: int | None = None
    total_status: VerificationStatus = VerificationStatus.UNKNOWN
    cash_now_krw: int | None = None
    later_additional_krw: int = 0
    points_used_krw: int = 0
    future_rewards_krw: int = 0
    unit_price_krw: Decimal | None = None

    delivery_legs: list[DeliveryLeg] = Field(default_factory=list)
    arrival_kr_from: datetime | None = None
    arrival_kr_to: datetime | None = None
    arrival_status: VerificationStatus = VerificationStatus.UNKNOWN

    is_affiliated: bool = False
    is_sponsored: bool = False
    observed_at: datetime = Field(default_factory=utc_now)
    valid_until: datetime | None = None
    verification_required: list[str] = Field(default_factory=list)
    selection_reasons: list[str] = Field(default_factory=list)
    rejection_reasons: list[str] = Field(default_factory=list)

    def resolve_route(self) -> FulfillmentRoute:
        """검색 시장과 출고지를 분리해 실제 배송 경로를 판정한다."""
        if self.fulfillment_route != FulfillmentRoute.UNKNOWN:
            return self.fulfillment_route
        if self.dispatch_country is None:
            return FulfillmentRoute.UNKNOWN
        if self.dispatch_country.upper() == "KR":
            return FulfillmentRoute.DOMESTIC
        return FulfillmentRoute.CROSS_BORDER_DIRECT

    def recompute_totals(self) -> CanonicalCandidate:
        """이중 합산 방지, 무료(0) vs 추정 vs 미확인 분리, 한국 최종 수령일 규칙을 적용한다."""
        fx_map = {q.base_currency: q for q in self.fx_rates}
        missing: list[str] = list(dict.fromkeys(self.verification_required))

        route = self.resolve_route()
        self.fulfillment_route = route
        if route == FulfillmentRoute.UNKNOWN and "출고지/배송 경로 미확인" not in missing:
            missing.append("출고지/배송 경로 미확인")

        known_total = 0
        cash_now = 0
        later_total = 0
        points_used = 0
        future_rewards = 0
        has_estimated = False
        has_missing_required = False
        has_any_amount = False

        if self.checkout_amount is not None:
            checkout_krw, fx_status = convert_minor_to_krw(
                self.checkout_amount.amount_minor,
                self.checkout_amount.currency,
                fx_map,
            )
            if checkout_krw is None:
                has_missing_required = True
                msg = f"{self.checkout_amount.currency} 환율 미확인"
                if msg not in missing:
                    missing.append(msg)
            else:
                has_any_amount = True
                known_total += checkout_krw
                cash_now += checkout_krw
                if fx_status == VerificationStatus.ESTIMATED:
                    has_estimated = True

        for item in self.cost_items:
            if item.charge_stage == ChargeStage.FUTURE_REWARD:
                if item.amount_minor is not None:
                    rew_krw, _ = convert_minor_to_krw(abs(item.amount_minor), item.currency, fx_map)
                    if rew_krw is not None:
                        future_rewards += rew_krw
                continue

            if item.charge_stage == ChargeStage.POST_BILLING_DISCOUNT:
                # 청구 시점 할인은 현재 지출 한도/지금 낼 금액에서 차감하지 않는다.
                continue

            if item.kind == CostKind.POINT_REDEMPTION and item.amount_minor is not None:
                pts_krw, _ = convert_minor_to_krw(abs(item.amount_minor), item.currency, fx_map)
                if pts_krw is not None:
                    points_used += pts_krw
                if self.checkout_amount is not None and item.included_in_checkout:
                    continue

            if self.checkout_amount is not None and item.included_in_checkout:
                # 이미 판매처 청구액에 포함된 항목은 내역 표시만 하고 중복 합산하지 않는다.
                continue

            if item.status == VerificationStatus.UNKNOWN or item.amount_minor is None:
                if item.required_for_total:
                    has_missing_required = True
                    label = item.label or item.kind.value
                    msg = f"{label} 미확인"
                    if msg not in missing:
                        missing.append(msg)
                continue

            item_krw, fx_status = convert_minor_to_krw(item.amount_minor, item.currency, fx_map)
            if item_krw is None:
                if item.required_for_total:
                    has_missing_required = True
                    msg = f"{item.currency} 환율 미확인"
                    if msg not in missing:
                        missing.append(msg)
                continue

            has_any_amount = True
            known_total += item_krw
            if item.charge_stage == ChargeStage.CHECKOUT_NOW:
                cash_now += item_krw
            else:
                later_total += item_krw
            if item.status == VerificationStatus.ESTIMATED or fx_status == VerificationStatus.ESTIMATED:
                has_estimated = True

        if not has_any_amount:
            self.known_subtotal_krw = None
            self.total_to_door_krw = None
            self.cash_now_krw = None
            self.total_status = VerificationStatus.UNKNOWN
        else:
            self.known_subtotal_krw = known_total
            self.cash_now_krw = cash_now
            self.later_additional_krw = later_total
            self.points_used_krw = points_used
            self.future_rewards_krw = future_rewards
            if has_missing_required:
                self.total_to_door_krw = None
                self.total_status = VerificationStatus.UNKNOWN
            elif self.checkout_amount is None or has_estimated:
                self.total_to_door_krw = known_total
                self.total_status = VerificationStatus.ESTIMATED
            else:
                self.total_to_door_krw = known_total
                self.total_status = VerificationStatus.SOURCE_CONFIRMED

        if self.total_to_door_krw is not None and self.normalized_quantity and self.normalized_quantity > 0:
            self.unit_price_krw = (Decimal(self.total_to_door_krw) / self.normalized_quantity).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_EVEN
            )

        # 한국 최종 수령 예정일 판정: 배대지 도착일만 있으면 한국 수령일은 반드시 미확인
        if self.delivery_legs:
            kr_legs = [leg for leg in self.delivery_legs if leg.is_kr_final_delivery]
            if kr_legs and any(leg.estimated_to is not None for leg in kr_legs):
                from_dates = [leg.estimated_from for leg in kr_legs if leg.estimated_from is not None]
                to_dates = [leg.estimated_to for leg in kr_legs if leg.estimated_to is not None]
                self.arrival_kr_from = min(from_dates) if from_dates else None
                self.arrival_kr_to = max(to_dates)
                if all(leg.status == VerificationStatus.SOURCE_CONFIRMED for leg in kr_legs):
                    self.arrival_status = VerificationStatus.SOURCE_CONFIRMED
                else:
                    self.arrival_status = VerificationStatus.ESTIMATED
            else:
                self.arrival_kr_from = None
                self.arrival_kr_to = None
                self.arrival_status = VerificationStatus.UNKNOWN
                if "한국 최종 수령 예정일 미확인" not in missing:
                    missing.append("한국 최종 수령 예정일 미확인")
        elif self.arrival_kr_to is None and self.fulfillment_route != FulfillmentRoute.DIGITAL:
            self.arrival_status = VerificationStatus.UNKNOWN
            if "한국 최종 수령 예정일 미확인" not in missing:
                missing.append("한국 최종 수령 예정일 미확인")

        self.verification_required = missing
        return self


class PurchaseConstraints(BaseModel):
    """비교·필터링·자동 승인 적격성을 판단하는 구매 조건."""

    budget_krw: int | None = None
    max_points_krw: int = 0
    deadline_kr: datetime | None = None
    priority: str = "가격 우선"  # "가격 우선" | "도착일 우선"
    point_policy: PointPolicy = PointPolicy.UNSPECIFIED
    required_unit: str | None = None
    min_normalized_quantity: Decimal | None = None
    max_normalized_quantity: Decimal | None = None
    allow_estimated_for_auto: bool = False
    now: datetime = Field(default_factory=utc_now)


class TradeoffExplanation(BaseModel):
    candidate_id: str
    compared_to_id: str
    price_diff_krw: int
    arrival_diff_days: float | None = None
    summary: str


class ConditionChangeProposal(BaseModel):
    """조건 불충족 시 사용자에게 변경 전후 값을 제시하는 제안."""

    candidate_id: str
    field: str
    current_value: Any
    proposed_value: Any
    delta_krw: int | None = None
    prompt_korean: str


class ComparisonResult(BaseModel):
    eligible: list[CanonicalCandidate] = Field(default_factory=list)
    rejected: list[CanonicalCandidate] = Field(default_factory=list)
    tie_groups: list[list[str]] = Field(default_factory=list)
    tradeoffs: list[TradeoffExplanation] = Field(default_factory=list)
    change_proposals: list[ConditionChangeProposal] = Field(default_factory=list)
    cross_border_calls_made: int = 0


class MarketComparisonEngine:
    """국내·국외 후보 정규화, 출고지별 라우팅(국내 출고 시 해외 호출 0회), 동률 판정 및 트레이드오프 설명."""

    def evaluate(
        self,
        candidates: list[CanonicalCandidate],
        constraints: PurchaseConstraints,
        *,
        search_keyword: str = "",
        cross_border_enricher: Callable[[CanonicalCandidate], CanonicalCandidate] | None = None,
    ) -> ComparisonResult:
        cross_border_calls = 0
        processed: list[CanonicalCandidate] = []

        for raw in candidates:
            cand = raw.model_copy(deep=True)
            route = cand.resolve_route()
            cand.fulfillment_route = route

            # 핵심 검증 기준(architecture.md 1단계):
            # - 국내 출고(DOMESTIC)는 국제 배송·통관 조회 호출 0회
            # - 한국 쇼핑몰(market=="KR")이라도 해외 출고(dispatch_country != "KR")면 국외 경로를 탄다.
            needs_cross_border = route in (
                FulfillmentRoute.CROSS_BORDER_DIRECT,
                FulfillmentRoute.CROSS_BORDER_FORWARDER,
            ) or (cand.market.upper() == "KR" and cand.dispatch_country and cand.dispatch_country.upper() != "KR")

            if needs_cross_border and cross_border_enricher is not None:
                cross_border_calls += 1
                cand = cross_border_enricher(cand)

            cand.recompute_totals()
            processed.append(cand)

        eligible: list[CanonicalCandidate] = []
        rejected: list[CanonicalCandidate] = []

        for cand in processed:
            reasons: list[str] = []
            if cand.availability_status in (
                AvailabilityStatus.SOLD_OUT,
                AvailabilityStatus.UNAVAILABLE,
                AvailabilityStatus.LOOKUP_FAILED,
            ):
                reasons.append(f"주문 불가 상태 ({cand.availability_status.value})")
            if cand.available_quantity is not None and cand.available_quantity < cand.requested_quantity:
                reasons.append(f"재고 부족 (필요 {cand.requested_quantity}개, 가능 {cand.available_quantity}개)")
            if cand.quantity_limit is not None and cand.requested_quantity > cand.quantity_limit:
                reasons.append(f"계정 구매 한도 초과 (한도 {cand.quantity_limit}개)")
            if cand.valid_until is not None and cand.valid_until <= constraints.now:
                reasons.append("견적 만료됨")

            if constraints.required_unit and cand.normalized_unit:
                if cand.normalized_unit != constraints.required_unit:
                    reasons.append(f"규격 단위 불일치 ({cand.normalized_unit} != {constraints.required_unit})")
            if constraints.min_normalized_quantity is not None and cand.normalized_quantity is not None:
                if cand.normalized_quantity < constraints.min_normalized_quantity:
                    reasons.append(
                        f"규격 수량 미달 ({cand.normalized_quantity} < {constraints.min_normalized_quantity})"
                    )
            if constraints.max_normalized_quantity is not None and cand.normalized_quantity is not None:
                if cand.normalized_quantity > constraints.max_normalized_quantity:
                    reasons.append(
                        f"규격 수량 초과 ({cand.normalized_quantity} > {constraints.max_normalized_quantity})"
                    )

            if cand.total_to_door_krw is None:
                reasons.append("한국 수령 총비용 미확인 (자동 비교·실행 보류)")
            else:
                # 미래 적립과 청구 시점 할인은 현재 지출 한도에서 빼지 않는다.
                if constraints.budget_krw is not None and cand.total_to_door_krw > constraints.budget_krw:
                    over = cand.total_to_door_krw - constraints.budget_krw
                    reasons.append(f"예산 한도 초과 (+{over:,}원, 총액 {cand.total_to_door_krw:,}원)")
                if cand.points_used_krw > constraints.max_points_krw:
                    reasons.append(
                        f"포인트 승인 한도 초과 (필요 {cand.points_used_krw:,}P > 한도 {constraints.max_points_krw:,}P)"
                    )

            if constraints.deadline_kr is not None:
                if cand.arrival_kr_to is None or cand.arrival_status == VerificationStatus.UNKNOWN:
                    reasons.append("한국 수령 기한 충족 미확인")
                elif cand.arrival_kr_to > constraints.deadline_kr:
                    exp_d = cand.arrival_kr_to.date()
                    due_d = constraints.deadline_kr.date()
                    reasons.append(f"수령 기한 초과 (예상 {exp_d} > 기한 {due_d})")

            cand.rejection_reasons = reasons
            if reasons:
                rejected.append(cand)
            else:
                sel = [f"총비용 {cand.total_to_door_krw:,}원 ({cand.total_status.value})"]
                if cand.arrival_kr_to:
                    sel.append(f"한국 수령 예정 {cand.arrival_kr_to.date()}")
                if cand.unit_price_krw is not None and cand.normalized_unit:
                    sel.append(f"단위가격 {cand.unit_price_krw}원/{cand.normalized_unit}")
                cand.selection_reasons = sel
                eligible.append(cand)

        priority = PricePriority(search_keyword) if search_keyword and constraints.priority == "가격 우선" else None

        def group(c: CanonicalCandidate) -> tuple[bool, bool]:
            if priority is None:
                return False, False
            return priority.group(c.title, str(c.variant_attributes.get("model_code") or ""))

        # 제휴 여부·수수료율·무료배송 표현은 기본 순위에서 완전히 제외한다 (thinking.md).
        def rank_key(c: CanonicalCandidate) -> tuple:
            total = c.total_to_door_krw if c.total_to_door_krw is not None else 10**18
            arrival_ts = c.arrival_kr_to.timestamp() if c.arrival_kr_to is not None else float("inf")
            if constraints.priority == "도착일 우선":
                return (arrival_ts, total, c.candidate_id)
            return (group(c), total, arrival_ts, c.candidate_id)

        eligible.sort(key=rank_key)

        # 동률 그룹 탐지 (총액과 한국 도착 예정일이 같으면 무료배송 표현과 무관하게 동등 후보)
        buckets: dict[tuple[tuple[bool, bool], int | None, str | None], list[str]] = {}
        for c in eligible:
            key = (group(c), c.total_to_door_krw, c.arrival_kr_to.date().isoformat() if c.arrival_kr_to else None)
            buckets.setdefault(key, []).append(c.candidate_id)
        tie_groups = [ids for ids in buckets.values() if len(ids) > 1]

        # 트레이드오프 설명 생성 (모든 금액이 알려진 후보 간 비교)
        tradeoffs: list[TradeoffExplanation] = []
        comparable = [c for c in (eligible + rejected) if c.total_to_door_krw is not None]
        if len(comparable) >= 2:
            base = eligible[0] if eligible else min(comparable, key=lambda c: (group(c), c.total_to_door_krw or 0))
            base_group = group(base)
            for other in comparable:
                if other.candidate_id == base.candidate_id or group(other) != base_group:
                    continue
                diff_krw = (other.total_to_door_krw or 0) - (base.total_to_door_krw or 0)
                diff_days: float | None = None
                if base.arrival_kr_to and other.arrival_kr_to:
                    diff_days = round((other.arrival_kr_to - base.arrival_kr_to).total_seconds() / 86400.0, 2)
                if diff_krw == 0 and (diff_days is None or diff_days == 0):
                    summary = f"{base.candidate_id}와 총비용 차액 0원(동률)"
                elif diff_krw > 0 and diff_days is not None and diff_days < 0:
                    summary = f"{base.candidate_id} 대비 {diff_krw:,}원 더 내고 {abs(diff_days):g}일 일찍 도착"
                elif diff_krw < 0 and diff_days is not None and diff_days > 0:
                    summary = f"{base.candidate_id} 대비 {abs(diff_krw):,}원 저렴하지만 {diff_days:g}일 늦게 도착"
                else:
                    summary = f"{base.candidate_id} 대비 {diff_krw:+,}원"
                tradeoffs.append(
                    TradeoffExplanation(
                        candidate_id=other.candidate_id,
                        compared_to_id=base.candidate_id,
                        price_diff_krw=diff_krw,
                        arrival_diff_days=diff_days,
                        summary=summary,
                    )
                )

        # 조건 변경 제안: 적격 후보가 없고 예산 초과만 문제인 경우 (README.md 한도 상향 제안)
        proposals: list[ConditionChangeProposal] = []
        if not eligible and constraints.budget_krw is not None:
            budget_only = [
                c
                for c in rejected
                if c.total_to_door_krw is not None
                and len(c.rejection_reasons) == 1
                and c.rejection_reasons[0].startswith("예산 한도 초과")
            ]
            for c in sorted(budget_only, key=lambda item: item.total_to_door_krw or 10**18)[:2]:
                delta = (c.total_to_door_krw or 0) - constraints.budget_krw
                deadline_note = (
                    f"{constraints.deadline_kr.strftime('%m/%d')}까지 받으려면 "
                    if constraints.deadline_kr is not None
                    else ""
                )
                proposals.append(
                    ConditionChangeProposal(
                        candidate_id=c.candidate_id,
                        field="budget_krw",
                        current_value=constraints.budget_krw,
                        proposed_value=c.total_to_door_krw,
                        delta_krw=delta,
                        prompt_korean=(
                            f"{deadline_note}이번 주문 한도를 {delta:,}원 올릴까요? "
                            f"({constraints.budget_krw:,}원 → {c.total_to_door_krw:,}원)"
                        ),
                    )
                )

        return ComparisonResult(
            eligible=eligible,
            rejected=rejected,
            tie_groups=tie_groups,
            tradeoffs=tradeoffs,
            change_proposals=proposals,
            cross_border_calls_made=cross_border_calls,
        )
