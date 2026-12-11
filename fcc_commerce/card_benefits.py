"""국내 기업·판매처 한정 카드 혜택 평가 엔진 및 PyMuPDF 기반 상품설명서 PDF 규칙 추출기.

DATA_SOURCES.md(국내 기업 한정 카드 혜택가)와 .agents/skills/korean-card-benefit-research/SKILL.md 기준을 구현한다.
카드번호·전체 명세서·사원 정보는 절대 수집하지 않는다.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_FLOOR, Decimal
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class CardType(str, Enum):
    PERSONAL = "personal"
    CORPORATE = "corporate"
    BUSINESS = "business"
    EMPLOYEE = "employee"


class BenefitKind(str, Enum):
    INSTANT_DISCOUNT = "instant_discount"
    BILLING_DISCOUNT = "billing_discount"
    REWARD_POINTS = "reward_points"
    REWARD_MILEAGE = "reward_mileage"
    CORPORATE_CREDIT = "corporate_credit"


class ConditionCheck(str, Enum):
    MET = "met"
    UNMET = "unmet"
    UNKNOWN = "unknown"


class CardBenefitRule(BaseModel):
    model_config = ConfigDict(frozen=True)

    rule_id: str
    issuer: str
    card_name: str
    card_types: list[CardType] = Field(default_factory=lambda: [CardType.PERSONAL])
    excluded_card_types: list[CardType] = Field(default_factory=list)
    merchant_names: list[str] = Field(default_factory=list)  # 비어있으면 전 가맹점
    allowed_channels: list[str] = Field(default_factory=lambda: ["direct_card"])
    excluded_channels: list[str] = Field(default_factory=list)
    benefit_kind: BenefitKind
    flat_amount_krw: int = 0
    rate_bps: int = 0
    reward_per_unit_krw: int | None = None  # 예: 3,000원당 1 크레딧
    reward_unit_name: str = "P"
    min_payment_krw: int = 0
    prior_month_spend_req_krw: int = 0
    per_tx_cap_krw: int | None = None
    monthly_cap_krw: int | None = None
    cap_scope: str = "card"  # card | member | corporation
    enrollment_required: bool = False
    stackable: bool = True
    valid_from: date | None = None
    valid_until: date | None = None
    source_url: str = ""
    pdf_url: str | None = None
    pdf_page: int | None = None
    doc_version: str = ""
    checked_on: date = Field(default_factory=date.today)
    notes: str = ""


class UserCardContext(BaseModel):
    """개인정보 최소화 원칙에 따라 카드번호 없이 자격·실적 상태만 받는다."""

    model_config = ConfigDict(frozen=True)

    card_name: str
    card_type: CardType = CardType.PERSONAL
    payment_channel: str = "direct_card"
    prior_month_met: ConditionCheck = ConditionCheck.UNKNOWN
    enrollment_status: ConditionCheck = ConditionCheck.UNKNOWN
    employee_eligibility: ConditionCheck = ConditionCheck.UNKNOWN
    remaining_monthly_cap_krw: int | None = None
    already_applied_cart_discount_krw: int = 0


class EvaluatedCardBenefit(BaseModel):
    rule_id: str
    card_name: str
    issuer: str
    checkout_payable_krw: int  # 결제 시 낼 금액 (즉시할인 반영)
    instant_discount_krw: int = 0
    billing_discount_krw: int = 0
    benefit_price_krw: int  # 혜택가 (결제 시 낼 금액 - 청구할인)
    benefit_price_conditional: bool = False
    conditional_assumptions: list[str] = Field(default_factory=list)
    future_reward_amount: Decimal = Decimal("0")
    future_reward_unit: str = ""
    applicable: bool = True
    exclusion_reasons: list[str] = Field(default_factory=list)
    citation: str = ""


def builtin_korean_card_rules() -> list[CardBenefitRule]:
    """DATA_SOURCES.md 및 대표 국내 기업/판매처 행사 기준 규칙 세트를 반환한다."""
    return [
        CardBenefitRule(
            rule_id="kb-koreanair-corp-credit-2025",
            issuer="KB국민카드",
            card_name="KB국민 대한항공 법인크레딧 기업카드",
            card_types=[CardType.CORPORATE],
            merchant_names=[],
            allowed_channels=["direct_card", "pg"],
            benefit_kind=BenefitKind.CORPORATE_CREDIT,
            reward_per_unit_krw=3_000,
            reward_unit_name="대한항공 법인크레딧",
            source_url="https://biz.kbcard.com/CXERCCACD0014.cms?cooperationcode=03267",
            pdf_url="https://img2.kbcard.com/obj/card/download/03267__prdctOpmn_20250619.pdf",
            pdf_page=1,
            doc_version="2025-06-19",
            checked_on=date(2026, 11, 23),
            notes="법인 발급 대상 전용. 3,000원당 1 법인크레딧 향후 적립 (세금/상품권 등 일부 업종 제외).",
        ),
        CardBenefitRule(
            rule_id="sample-merchant-instant-5pct",
            issuer="신한카드",
            card_name="신한카드 온라인몰 즉시할인 행사",
            card_types=[CardType.PERSONAL],
            excluded_card_types=[CardType.CORPORATE, CardType.BUSINESS],
            merchant_names=["다나와 가격비교", "나이키 코리아", "Yo! Korea", "Samsung"],
            allowed_channels=["direct_card", "pg"],
            excluded_channels=["kakaopay"],
            benefit_kind=BenefitKind.INSTANT_DISCOUNT,
            rate_bps=500,
            min_payment_krw=50_000,
            per_tx_cap_krw=30_000,
            monthly_cap_krw=50_000,
            valid_from=date(2026, 1, 1),
            valid_until=date(2026, 12, 31),
            source_url="https://example.card.kr/events/instant-5pct",
            doc_version="2026-Q4",
            notes="법인·개인사업자 카드 및 카카오페이 경유 결제 제외.",
        ),
        CardBenefitRule(
            rule_id="sample-billing-7pct-conditional",
            issuer="현대카드",
            card_name="현대카드 온라인 청구할인 7%",
            card_types=[CardType.PERSONAL],
            excluded_card_types=[CardType.CORPORATE],
            merchant_names=["나이키 코리아", "Samsung", "Pesado Korea"],
            allowed_channels=["direct_card", "pg", "naverpay"],
            benefit_kind=BenefitKind.BILLING_DISCOUNT,
            rate_bps=700,
            min_payment_krw=100_000,
            prior_month_spend_req_krw=300_000,
            per_tx_cap_krw=20_000,
            monthly_cap_krw=40_000,
            enrollment_required=True,
            valid_from=date(2026, 1, 1),
            valid_until=date(2026, 12, 31),
            source_url="https://example.card.kr/events/billing-7pct",
            doc_version="2026-Q4",
            notes="전월 실적 30만원 이상 및 행사 응모 필요.",
        ),
    ]


def evaluate_card_benefit(
    rule: CardBenefitRule,
    user: UserCardContext,
    *,
    merchant: str,
    cart_payable_krw: int,
    purchase_date: date | None = None,
) -> EvaluatedCardBenefit:
    """단일 카드 혜택 규칙을 주문 조건에 대조해 결제액·조건부 혜택가·적립 예정액을 산출한다."""
    today = purchase_date or date.today()
    exclusions: list[str] = []
    assumptions: list[str] = []

    if rule.valid_from and today < rule.valid_from:
        exclusions.append(f"행사 시작 전 (시작일 {rule.valid_from})")
    if rule.valid_until and today > rule.valid_until:
        exclusions.append(f"행사 기간 만료 (종료일 {rule.valid_until})")
    if user.card_type in rule.excluded_card_types or user.card_type not in rule.card_types:
        exclusions.append(f"카드 유형 제외 ({user.card_type.value})")
    if rule.merchant_names and merchant not in rule.merchant_names:
        exclusions.append(f"대상 판매처 불일치 ({merchant})")
    if user.payment_channel in rule.excluded_channels or (
        rule.allowed_channels and user.payment_channel not in rule.allowed_channels
    ):
        exclusions.append(f"결제 채널 제외 ({user.payment_channel})")
    if cart_payable_krw < rule.min_payment_krw:
        exclusions.append(f"최소 결제액 미달 ({cart_payable_krw:,}원 < {rule.min_payment_krw:,}원)")

    # 전월 실적 / 응모 / 임직원 자격 판정
    if rule.prior_month_spend_req_krw > 0:
        if user.prior_month_met == ConditionCheck.UNMET:
            exclusions.append(f"전월 실적 미충족 ({rule.prior_month_spend_req_krw:,}원 이상 필요)")
        elif user.prior_month_met == ConditionCheck.UNKNOWN:
            assumptions.append(f"전월 실적 {rule.prior_month_spend_req_krw:,}원 이상 충족 가정")

    if rule.enrollment_required:
        if user.enrollment_status == ConditionCheck.UNMET:
            exclusions.append("행사 미응모")
        elif user.enrollment_status == ConditionCheck.UNKNOWN:
            assumptions.append("행사 사전 응모 완료 가정")

    if CardType.EMPLOYEE in rule.card_types and user.card_type == CardType.EMPLOYEE:
        if user.employee_eligibility == ConditionCheck.UNMET:
            exclusions.append("임직원 전용 혜택 자격 미충족")
        elif user.employee_eligibility == ConditionCheck.UNKNOWN:
            assumptions.append("임직원 전용 자격 확인 필요")

    citation = f"{rule.issuer} {rule.card_name}"
    if rule.pdf_url and rule.pdf_page:
        citation += f" (PDF {rule.pdf_page}쪽, {rule.doc_version})"
    elif rule.source_url:
        citation += f" ({rule.source_url})"

    if exclusions:
        return EvaluatedCardBenefit(
            rule_id=rule.rule_id,
            card_name=rule.card_name,
            issuer=rule.issuer,
            checkout_payable_krw=cart_payable_krw,
            benefit_price_krw=cart_payable_krw,
            applicable=False,
            exclusion_reasons=exclusions,
            citation=citation,
        )

    # 할인/적립 금액 계산
    def calc_krw_discount(base: int) -> int:
        amt = rule.flat_amount_krw
        if rule.rate_bps > 0:
            amt += int(
                (Decimal(base) * Decimal(rule.rate_bps) / Decimal(10_000)).quantize(
                    Decimal("1"), rounding=ROUND_FLOOR
                )
            )
        if rule.per_tx_cap_krw is not None:
            amt = min(amt, rule.per_tx_cap_krw)
        if user.remaining_monthly_cap_krw is not None:
            amt = min(amt, max(0, user.remaining_monthly_cap_krw))
        elif rule.monthly_cap_krw is not None:
            amt = min(amt, rule.monthly_cap_krw)
            assumptions.append(f"월 잔여 한도 미확인 (최대 상한 {rule.monthly_cap_krw:,}원 기준)")
        return max(0, min(amt, base))

    instant_disc = 0
    billing_disc = 0
    reward_qty = Decimal("0")
    reward_unit = ""

    if rule.benefit_kind == BenefitKind.INSTANT_DISCOUNT:
        if user.already_applied_cart_discount_krw > 0:
            # 장바구니에 이미 반영된 할인은 중복 차감하지 않는다.
            assumptions.append(f"장바구니 기적용 즉시할인 {user.already_applied_cart_discount_krw:,}원 중복 제외")
        else:
            instant_disc = calc_krw_discount(cart_payable_krw)
    elif rule.benefit_kind == BenefitKind.BILLING_DISCOUNT:
        billing_disc = calc_krw_discount(cart_payable_krw)
    else:
        reward_unit = rule.reward_unit_name
        if rule.reward_per_unit_krw and rule.reward_per_unit_krw > 0:
            reward_qty = Decimal(cart_payable_krw // rule.reward_per_unit_krw)
        else:
            reward_qty = Decimal(calc_krw_discount(cart_payable_krw))

    checkout_payable = max(0, cart_payable_krw - instant_disc)
    benefit_price = max(0, checkout_payable - billing_disc)

    return EvaluatedCardBenefit(
        rule_id=rule.rule_id,
        card_name=rule.card_name,
        issuer=rule.issuer,
        checkout_payable_krw=checkout_payable,
        instant_discount_krw=instant_disc,
        billing_discount_krw=billing_disc,
        benefit_price_krw=benefit_price,
        benefit_price_conditional=bool(assumptions) and billing_disc > 0,
        conditional_assumptions=assumptions,
        future_reward_amount=reward_qty,
        future_reward_unit=reward_unit,
        applicable=True,
        citation=citation,
    )


class PdfExtractedBenefitCandidate(BaseModel):
    page_number: int
    snippet: str
    detected_kind: BenefitKind
    rate_bps: int = 0
    flat_krw: int = 0
    cap_krw: int | None = None
    prior_month_krw: int = 0
    excludes_corporate: bool = False
    requires_enrollment: bool = False
    reward_per_unit_krw: int | None = None
    reward_unit_name: str = ""


_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_CAP_MAN_RE = re.compile(r"(?:최대|한도|월)\s*(\d+(?:\.\d+)?)\s*만\s*원")
_CAP_WON_RE = re.compile(r"(?:최대|한도)\s*(\d{1,3}(?:,\d{3})+|\d{4,})\s*원")
_PRIOR_RE = re.compile(r"전월\s*(?:실적|이용금액)\s*(\d+)\s*만\s*원\s*이상")
_PER_UNIT_RE = re.compile(r"(\d{1,3}(?:,\d{3})+|\d{3,})\s*원당\s*(\d+)\s*(법인크레딧|마일리지|마일|포인트|P)")


def extract_card_rules_from_pdf(
    source: str | Path | bytes,
    *,
    issuer: str = "미확인 카드사",
    card_name: str = "PDF 추출 카드",
) -> list[PdfExtractedBenefitCandidate]:
    """PyMuPDF(fitz)를 사용해 카드 상품설명서 PDF에서 페이지 번호와 함께 혜택 후보를 추출한다."""
    import fitz  # PyMuPDF

    doc = fitz.open(stream=source, filetype="pdf") if isinstance(source, (bytes, bytearray)) else fitz.open(str(source))
    findings: list[PdfExtractedBenefitCandidate] = []
    try:
        for idx, page in enumerate(doc, start=1):
            text = page.get_text("text") or ""
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            full_text = " ".join(lines)
            excludes_corp = bool(re.search(r"법인\s*카드\s*제외|기업\s*카드\s*제외", full_text))
            requires_enroll = bool(re.search(r"응모\s*(?:필수|필요)|사전\s*신청", full_text))
            prior_krw = 0
            if pm := _PRIOR_RE.search(full_text):
                prior_krw = int(pm.group(1)) * 10_000

            for line in lines:
                kind: BenefitKind | None = None
                if "즉시할인" in line or "즉시 할인" in line:
                    kind = BenefitKind.INSTANT_DISCOUNT
                elif "청구할인" in line or "청구 할인" in line or "결제일 할인" in line:
                    kind = BenefitKind.BILLING_DISCOUNT
                elif "법인크레딧" in line:
                    kind = BenefitKind.CORPORATE_CREDIT
                elif "마일리지" in line or "마일 적립" in line:
                    kind = BenefitKind.REWARD_MILEAGE
                elif "포인트" in line and "적립" in line:
                    kind = BenefitKind.REWARD_POINTS
                if kind is None:
                    continue

                rate_bps = 0
                if m := _PCT_RE.search(line):
                    rate_bps = int(round(float(m.group(1)) * 100))

                cap_krw: int | None = None
                if m := _CAP_MAN_RE.search(line):
                    cap_krw = int(round(float(m.group(1)) * 10_000))
                elif m := _CAP_WON_RE.search(line):
                    cap_krw = int(m.group(1).replace(",", ""))

                per_unit_krw: int | None = None
                unit_name = ""
                if m := _PER_UNIT_RE.search(line):
                    per_unit_krw = int(m.group(1).replace(",", ""))
                    unit_name = m.group(3)

                findings.append(
                    PdfExtractedBenefitCandidate(
                        page_number=idx,
                        snippet=line[:240],
                        detected_kind=kind,
                        rate_bps=rate_bps,
                        cap_krw=cap_krw,
                        prior_month_krw=prior_krw,
                        excludes_corporate=excludes_corp,
                        requires_enrollment=requires_enroll,
                        reward_per_unit_krw=per_unit_krw,
                        reward_unit_name=unit_name,
                    )
                )
    finally:
        doc.close()
    return findings
