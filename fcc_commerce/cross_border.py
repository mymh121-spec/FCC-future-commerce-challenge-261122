"""해외 직구 관부가세·미국 주별 세율(WA DOR)·배대지 주소 거절 폴백·합배송·스테이블코인 비교 엔진.

architecture.md(3단계 국외 구매와 합배송)와 thinking.md(해외 배송과 통관 · 해외 결제 경로)를 구현한다.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_EVEN, Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from cachetools import TTLCache
from pydantic import BaseModel, ConfigDict, Field

from fcc_commerce.models import (
    AvailabilityStatus,
    CanonicalCandidate,
    ChargeStage,
    CostItem,
    CostKind,
    DeliveryLeg,
    FulfillmentRoute,
    FxRateQuote,
    MoneyAmount,
    VerificationStatus,
    to_minor_units,
    utc_now,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
REFERENCE_DIR = REPO_ROOT / "reference_data"
_WA_TAX_CACHE: TTLCache[tuple[str, str, str], dict[str, Any]] = TTLCache(maxsize=256, ttl=3600)


@lru_cache(maxsize=2)
def load_tariff_table() -> dict[str, Any]:
    return json.loads((REFERENCE_DIR / "kr_customs_tariff_2026.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=2)
def load_forwarder_profiles() -> list[ForwarderProfile]:
    raw = json.loads((REFERENCE_DIR / "us_forwarders_2026.json").read_text(encoding="utf-8"))
    return [ForwarderProfile(**entry) for entry in raw["forwarders"]]


class ForwarderProfile(BaseModel):
    model_config = ConfigDict(frozen=True)

    forwarder_id: str
    name: str
    country: str
    state: str
    sales_tax_rate: Decimal
    base_shipping_usd: Decimal
    per_kg_usd: Decimal
    repack_fee_usd: Decimal
    consolidation_fee_per_extra_usd: Decimal
    free_storage_days: int = 14
    storage_fee_per_day_usd: Decimal = Decimal("1.00")
    transit_days_to_kr: tuple[int, int] = (5, 8)
    volumetric_divisor: int = 6000

    def billing_weight_kg(
        self,
        actual_weight_kg: Decimal,
        dimensions_cm: tuple[Decimal, Decimal, Decimal] | None = None,
    ) -> tuple[Decimal, str]:
        vol_kg = Decimal("0")
        if dimensions_cm is not None:
            l_cm, w_cm, h_cm = dimensions_cm
            vol_kg = (l_cm * w_cm * h_cm) / Decimal(self.volumetric_divisor)
        if vol_kg > actual_weight_kg:
            chosen = vol_kg
            basis = "volumetric_weight"
        else:
            chosen = actual_weight_kg
            basis = "actual_weight"
        # 0.5kg 단위 올림 청구
        billable = (chosen * Decimal("2")).quantize(Decimal("1"), rounding=ROUND_CEILING) / Decimal("2")
        return max(Decimal("0.5"), billable), basis

    def estimate_shipping_usd(self, billing_weight_kg: Decimal) -> Decimal:
        extra_kg = max(Decimal("0"), billing_weight_kg - Decimal("0.5"))
        return (self.base_shipping_usd + extra_kg * self.per_kg_usd).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_EVEN
        )


class ImportTaxEstimate(BaseModel):
    category: str
    origin_country: str
    de_minimis_threshold_usd: Decimal
    customs_value_usd: Decimal
    is_list_clearance: bool
    is_duty_free: bool
    taxable_value_krw: int
    import_duty_krw: int
    import_vat_krw: int
    luxury_tax_krw: int = 0
    total_import_tax_krw: int
    required_documents: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    status: VerificationStatus = VerificationStatus.ESTIMATED
    source_ref: str = "reference_data/kr_customs_tariff_2026.json"


def estimate_korean_import_tax(
    *,
    goods_and_local_usd: Decimal,
    intl_shipping_usd: Decimal,
    usd_to_krw: Decimal,
    dispatch_country: str,
    category: str = "general",
    fta_origin_verified: bool = False,
) -> ImportTaxEstimate:
    """대한민국 해외직구 관세·부가세·개별소비세(고가 시계) 추정액을 계산한다."""
    table = load_tariff_table()
    cats = table["categories"]
    cat_info = cats.get(category, cats["general"])
    is_us_dispatch = dispatch_country.strip().upper() == "US"
    list_eligible = bool(cat_info["list_clearance_eligible"])
    threshold = Decimal(
        str(table["de_minimis_usd"]["US_list_clearance" if (is_us_dispatch and list_eligible) else "general_or_non_us"])
    )

    notes: list[str] = []
    # 목록통관/소액면세 판정은 물품가격(+현지세금·현지배송비) 기준
    if goods_and_local_usd <= threshold:
        return ImportTaxEstimate(
            category=category,
            origin_country=dispatch_country.upper(),
            de_minimis_threshold_usd=threshold,
            customs_value_usd=goods_and_local_usd,
            is_list_clearance=list_eligible,
            is_duty_free=True,
            taxable_value_krw=0,
            import_duty_krw=0,
            import_vat_krw=0,
            luxury_tax_krw=0,
            total_import_tax_krw=0,
            required_documents=list(cat_info["required_docs"]),
            notes=[f"면세 한도(${threshold} USD) 이하로 관부가세 추정 0원 (합산과세 주의)"],
        )

    # 면세 초과 시 과세가격 = 물품가 + 현지세금/배송비 + 국제운임 (CIF)
    cif_usd = goods_and_local_usd + intl_shipping_usd
    taxable_krw = int((cif_usd * usd_to_krw).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN))

    duty_rate = Decimal("0.00") if fta_origin_verified else Decimal(str(cat_info["duty_rate"]))
    if fta_origin_verified:
        notes.append("FTA 원산지 증명 확인 가정으로 기본 관세 0% 적용 (부가세 10%는 유지)")

    duty_krw = int((Decimal(taxable_krw) * duty_rate).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN))
    vat_rate = Decimal(str(table["vat_rate"]))

    luxury_krw = 0
    if category == "watch":
        watch_thresh = int(table["luxury_watch_threshold_krw"])
        if taxable_krw + duty_krw > watch_thresh:
            excess = (taxable_krw + duty_krw) - watch_thresh
            ict_rate = Decimal(str(table["luxury_watch_ict_rate"]))
            ict = int((Decimal(excess) * ict_rate).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN))
            edu_tax = int((Decimal(ict) * Decimal("0.30")).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN))
            luxury_krw = ict + edu_tax
            notes.append(
                f"고가 시계(과세가격+관세 {watch_thresh:,}원 초과) 개별소비세+교육세 추정 {luxury_krw:,}원 반영"
            )

    vat_krw = int(
        (Decimal(taxable_krw + duty_krw + luxury_krw) * vat_rate).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN)
    )
    total_tax = duty_krw + vat_krw + luxury_krw
    notes.append(f"면세 한도(${threshold} USD) 초과: CIF 기준 과세가격 {taxable_krw:,}원 적용")

    return ImportTaxEstimate(
        category=category,
        origin_country=dispatch_country.upper(),
        de_minimis_threshold_usd=threshold,
        customs_value_usd=cif_usd,
        is_list_clearance=False,
        is_duty_free=False,
        taxable_value_krw=taxable_krw,
        import_duty_krw=duty_krw,
        import_vat_krw=vat_krw,
        luxury_tax_krw=luxury_krw,
        total_import_tax_krw=total_tax,
        required_documents=list(cat_info["required_docs"]),
        notes=notes,
    )


class WaSalesTaxResult(BaseModel):
    location_code: str
    rate: Decimal
    result_code: int
    needs_address_confirmation: bool
    source_ref: str = "https://webgis.dor.wa.gov/webapi/AddressRates.aspx"
    status: VerificationStatus = VerificationStatus.ESTIMATED
    message: str = ""


def parse_wa_dor_response(raw_text: str) -> WaSalesTaxResult:
    """워싱턴주 세무당국 AddressRates.aspx 응답(예: LocationCode=3406 Rate=.098 ResultCode=2)을 파싱한다."""
    loc_m = re.search(r"LocationCode=([^\s]+)", raw_text)
    rate_m = re.search(r"Rate=([0-9.]+)", raw_text)
    code_m = re.search(r"ResultCode=(-?\d+)", raw_text)
    if not rate_m or not code_m:
        raise ValueError(f"워싱턴주 세율 응답 형식을 읽을 수 없습니다: {raw_text[:120]}")
    result_code = int(code_m.group(1))
    if result_code >= 3:
        raise ValueError(f"워싱턴주 주소 세율 조회 실패 (ResultCode={result_code})")
    needs_confirm = result_code != 0
    msg = (
        "정확한 주소 일치"
        if result_code == 0
        else "워싱턴주 당국이 주소를 보정했습니다. 결제 전 장바구니 세액을 확인하세요."
    )
    return WaSalesTaxResult(
        location_code=loc_m.group(1) if loc_m else "",
        rate=Decimal(rate_m.group(1)),
        result_code=result_code,
        needs_address_confirmation=needs_confirm,
        message=msg,
    )


def lookup_wa_sales_tax(address: str, city: str, zip_code: str, *, fetcher=None) -> WaSalesTaxResult:
    """워싱턴주 세무당국 공개 API(키 불필요)로 주소 기반 현지 판매세율을 조회한다."""
    cache_key = (address.strip().lower(), city.strip().lower(), zip_code.strip())
    if cache_key in _WA_TAX_CACHE:
        return WaSalesTaxResult(**_WA_TAX_CACHE[cache_key])

    url = "https://webgis.dor.wa.gov/webapi/AddressRates.aspx"
    params = {"output": "text", "addr": address, "city": city, "zip": zip_code}
    if fetcher is not None:
        raw = fetcher(url, params)
    else:
        import httpx

        with httpx.Client(timeout=10.0) as client:
            resp = client.get(url, params=params)
            resp.raise_for_status()
            raw = resp.text
    parsed = parse_wa_dor_response(raw)
    _WA_TAX_CACHE[cache_key] = parsed.model_dump()
    return parsed


def compare_cross_border_routes(
    *,
    product_key: str,
    title: str,
    seller: str,
    product_url: str,
    item_price_usd: Decimal,
    weight_kg: Decimal,
    usd_to_krw: Decimal,
    category: str = "general",
    direct_shipping_usd: Decimal | None = None,
    direct_transit_days: tuple[int, int] | None = None,
    direct_tax_included: bool = False,
    local_shipping_usd: Decimal = Decimal("0"),
    forwarder_ids: list[str] | None = None,
    rejected_forwarder_ids: set[str] | None = None,
    forwarder_arrival_only_ids: set[str] | None = None,
    now: datetime | None = None,
) -> list[CanonicalCandidate]:
    """같은 해외 상품의 직배송과 주별 배대지(OR/DE 무세 vs CA/WA 과세 등) 경로를 공통 후보로 비교한다."""
    ts = now or utc_now()
    fx_quote = FxRateQuote(
        base_currency="USD",
        quote_currency="KRW",
        rate=usd_to_krw,
        source_ref="FCC 기준환율",
        observed_at=ts,
        status=VerificationStatus.ESTIMATED,
    )
    rejected_set = rejected_forwarder_ids or set()
    arrival_only_set = forwarder_arrival_only_ids or set()
    candidates: list[CanonicalCandidate] = []

    # 1. 해외 직배송 경로
    if direct_shipping_usd is not None:
        tax = estimate_korean_import_tax(
            goods_and_local_usd=item_price_usd,
            intl_shipping_usd=direct_shipping_usd,
            usd_to_krw=usd_to_krw,
            dispatch_country="US",
            category=category,
        )
        checkout_usd = item_price_usd + direct_shipping_usd
        cost_items = [
            CostItem(
                charge_id="direct-item",
                kind=CostKind.ITEM_SUBTOTAL,
                amount_minor=to_minor_units(item_price_usd, "USD"),
                currency="USD",
                included_in_checkout=True,
                label="상품가",
            ),
            CostItem(
                charge_id="direct-intl-ship",
                kind=CostKind.INTL_SHIPPING,
                amount_minor=to_minor_units(direct_shipping_usd, "USD"),
                currency="USD",
                included_in_checkout=True,
                label="국제 직배송비",
            ),
        ]
        if not direct_tax_included:
            cost_items.extend(
                [
                    CostItem(
                        charge_id="direct-duty",
                        kind=CostKind.IMPORT_DUTY,
                        amount_minor=tax.import_duty_krw,
                        currency="KRW",
                        charge_stage=ChargeStage.CUSTOMS_LATER,
                        included_in_checkout=False,
                        status=VerificationStatus.ESTIMATED,
                        label="수입 관세(추정)",
                    ),
                    CostItem(
                        charge_id="direct-vat",
                        kind=CostKind.IMPORT_VAT,
                        amount_minor=tax.import_vat_krw + tax.luxury_tax_krw,
                        currency="KRW",
                        charge_stage=ChargeStage.CUSTOMS_LATER,
                        included_in_checkout=False,
                        status=VerificationStatus.ESTIMATED,
                        label="수입 부가세(추정)",
                    ),
                ]
            )
        legs: list[DeliveryLeg] = []
        if direct_transit_days is not None:
            legs.append(
                DeliveryLeg(
                    leg_name="해외 직배송(한국 수령)",
                    origin="US",
                    destination="KR",
                    estimated_from=ts + timedelta(days=direct_transit_days[0]),
                    estimated_to=ts + timedelta(days=direct_transit_days[1]),
                    status=VerificationStatus.ESTIMATED,
                    is_kr_final_delivery=True,
                )
            )
        cand = CanonicalCandidate(
            candidate_id=f"{product_key}:direct",
            source_quote_ref=f"direct:{ts.isoformat()}",
            product_key=product_key,
            title=f"{title} (한국 직배송)",
            seller=seller,
            product_url=product_url,
            market="US",
            dispatch_country="US",
            origin_country="US",
            fulfillment_route=FulfillmentRoute.CROSS_BORDER_DIRECT,
            route_status=VerificationStatus.SOURCE_CONFIRMED,
            checkout_amount=MoneyAmount.from_major(checkout_usd, "USD"),
            cost_items=cost_items,
            fx_rates=[fx_quote],
            delivery_legs=legs,
            observed_at=ts,
        ).recompute_totals()
        candidates.append(cand)

    # 2. 배대지 경유 경로 (주별 판매세 + 국제 운임 + 관부가세)
    profiles = load_forwarder_profiles()
    if forwarder_ids is not None:
        profiles = [p for p in profiles if p.forwarder_id in forwarder_ids]
    else:
        profiles = [p for p in profiles if p.country == "US"]

    for fw in profiles:
        if fw.forwarder_id in rejected_set:
            # 판매처가 해당 배대지 주소를 거절한 경우: 후보에 탈락 사유를 기록하거나 제외
            rejected_cand = CanonicalCandidate(
                candidate_id=f"{product_key}:{fw.forwarder_id}",
                source_quote_ref=f"fw:{fw.forwarder_id}",
                product_key=product_key,
                title=f"{title} ({fw.name})",
                seller=seller,
                product_url=product_url,
                market=fw.country,
                dispatch_country=fw.country,
                origin_country=fw.country,
                fulfillment_route=FulfillmentRoute.CROSS_BORDER_FORWARDER,
                route_status=VerificationStatus.SOURCE_CONFIRMED,
                availability_status=AvailabilityStatus.UNAVAILABLE,
                observed_at=ts,
                rejection_reasons=[f"판매처가 {fw.name} 배대지 주소를 거절함"],
                verification_required=[f"{fw.name} 배대지 주소 거절됨 — 직배송 또는 다른 배대지 사용 필요"],
            )
            candidates.append(rejected_cand)
            continue

        local_tax_usd = (item_price_usd * fw.sales_tax_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        bill_kg, weight_basis = fw.billing_weight_kg(weight_kg)
        intl_ship_usd = fw.estimate_shipping_usd(bill_kg)
        checkout_usd = item_price_usd + local_tax_usd + local_shipping_usd
        tax = estimate_korean_import_tax(
            goods_and_local_usd=checkout_usd,
            intl_shipping_usd=intl_ship_usd,
            usd_to_krw=usd_to_krw,
            dispatch_country=fw.country,
            category=category,
        )

        cost_items = [
            CostItem(
                charge_id=f"{fw.forwarder_id}-item",
                kind=CostKind.ITEM_SUBTOTAL,
                amount_minor=to_minor_units(item_price_usd, "USD"),
                currency="USD",
                included_in_checkout=True,
                label="상품가",
            ),
            CostItem(
                charge_id=f"{fw.forwarder_id}-local-tax",
                kind=CostKind.LOCAL_SALES_TAX,
                amount_minor=to_minor_units(local_tax_usd, "USD"),
                currency="USD",
                included_in_checkout=True,
                status=VerificationStatus.ESTIMATED,
                label=f"{fw.state} 현지 판매세({fw.sales_tax_rate * 100:.1f}%)",
            ),
            CostItem(
                charge_id=f"{fw.forwarder_id}-local-ship",
                kind=CostKind.LOCAL_SHIPPING,
                amount_minor=to_minor_units(local_shipping_usd, "USD"),
                currency="USD",
                included_in_checkout=True,
                label="미국 내 배대지 배송비",
            ),
            CostItem(
                charge_id=f"{fw.forwarder_id}-intl-ship",
                kind=CostKind.INTL_SHIPPING,
                amount_minor=to_minor_units(intl_ship_usd, "USD"),
                currency="USD",
                charge_stage=ChargeStage.FORWARDER_LATER,
                included_in_checkout=False,
                status=VerificationStatus.ESTIMATED,
                label=f"배대지 국제 운임({bill_kg}kg, {weight_basis}, 요율표 추정)",
            ),
            CostItem(
                charge_id=f"{fw.forwarder_id}-duty",
                kind=CostKind.IMPORT_DUTY,
                amount_minor=tax.import_duty_krw,
                currency="KRW",
                charge_stage=ChargeStage.CUSTOMS_LATER,
                included_in_checkout=False,
                status=VerificationStatus.ESTIMATED,
                label="수입 관세(추정)",
            ),
            CostItem(
                charge_id=f"{fw.forwarder_id}-vat",
                kind=CostKind.IMPORT_VAT,
                amount_minor=tax.import_vat_krw + tax.luxury_tax_krw,
                currency="KRW",
                charge_stage=ChargeStage.CUSTOMS_LATER,
                included_in_checkout=False,
                status=VerificationStatus.ESTIMATED,
                label="수입 부가세(추정)",
            ),
        ]

        # 배대지 도착 구간 vs 한국 최종 수령 구간 분리
        legs = [
            DeliveryLeg(
                leg_name=f"{fw.name} 입고",
                origin=fw.country,
                destination=f"{fw.country}-{fw.state}",
                estimated_from=ts + timedelta(days=2),
                estimated_to=ts + timedelta(days=4),
                status=VerificationStatus.ESTIMATED,
                is_kr_final_delivery=False,
            )
        ]
        if fw.forwarder_id not in arrival_only_set:
            legs.append(
                DeliveryLeg(
                    leg_name="국제 배송 및 통관 후 한국 수령",
                    origin=f"{fw.country}-{fw.state}",
                    destination="KR",
                    estimated_from=ts + timedelta(days=4 + fw.transit_days_to_kr[0]),
                    estimated_to=ts + timedelta(days=4 + fw.transit_days_to_kr[1]),
                    status=VerificationStatus.ESTIMATED,
                    is_kr_final_delivery=True,
                )
            )

        cand = CanonicalCandidate(
            candidate_id=f"{product_key}:{fw.forwarder_id}",
            source_quote_ref=f"fw:{fw.forwarder_id}:{ts.isoformat()}",
            product_key=product_key,
            title=f"{title} ({fw.name})",
            seller=seller,
            product_url=product_url,
            market=fw.country,
            dispatch_country=fw.country,
            origin_country=fw.country,
            fulfillment_route=FulfillmentRoute.CROSS_BORDER_FORWARDER,
            route_status=VerificationStatus.ESTIMATED,
            checkout_amount=MoneyAmount.from_major(checkout_usd, "USD"),
            cost_items=cost_items,
            fx_rates=[fx_quote],
            delivery_legs=legs,
            observed_at=ts,
            verification_required=["배대지 입고 후 재포장 실측 중량 확인 필요"],
        ).recompute_totals()
        candidates.append(cand)

    return candidates


class ConsolidationParcel(BaseModel):
    order_id: str
    title: str
    goods_and_local_usd: Decimal
    weight_kg: Decimal
    dimensions_cm: tuple[Decimal, Decimal, Decimal] | None = None
    category: str = "general"
    warehouse_status: str = "received"  # received | in_transit | shipped_out
    warehouse_arrival_date: datetime
    kr_deadline: datetime | None = None


class ConsolidationComparison(BaseModel):
    forwarder_id: str
    eligible_order_ids: list[str]
    excluded_order_reasons: dict[str, str] = Field(default_factory=dict)
    individual_shipping_krw: int
    individual_tax_krw: int
    individual_total_krw: int
    consolidated_shipping_krw: int
    consolidated_service_and_storage_krw: int
    consolidated_tax_krw: int
    consolidated_total_krw: int
    net_savings_krw: int  # 양수면 합배송이 저렴, 음수면 개별배송이 저렴
    extra_wait_days: int
    triggers_combined_customs_tax: bool
    recommended_strategy: str  # "consolidate" | "ship_individually" | "split_urgent"
    explanation: str
    warnings: list[str] = Field(default_factory=list)


def compare_consolidation(
    parcels: list[ConsolidationParcel],
    *,
    forwarder_id: str = "us-or-taxfree",
    usd_to_krw: Decimal,
) -> ConsolidationComparison:
    """여러 해외 주문을 개별 배송 vs 합배송(국제운임 절감, 재포장·보관비, 대기일, 합산과세)으로 비교한다."""
    profiles = {p.forwarder_id: p for p in load_forwarder_profiles()}
    fw = profiles[forwarder_id]

    excluded: dict[str, str] = {}
    active: list[ConsolidationParcel] = []
    for p in parcels:
        if p.warehouse_status == "shipped_out":
            excluded[p.order_id] = "이미 출고 완료되어 합배송 불가"
        else:
            active.append(p)

    if len(active) < 2:
        return ConsolidationComparison(
            forwarder_id=forwarder_id,
            eligible_order_ids=[p.order_id for p in active],
            excluded_order_reasons=excluded,
            individual_shipping_krw=0,
            individual_tax_krw=0,
            individual_total_krw=0,
            consolidated_shipping_krw=0,
            consolidated_service_and_storage_krw=0,
            consolidated_tax_krw=0,
            consolidated_total_krw=0,
            net_savings_krw=0,
            extra_wait_days=0,
            triggers_combined_customs_tax=False,
            recommended_strategy="ship_individually",
            explanation="합배송 가능한 주문이 2건 미만입니다.",
        )

    def to_krw(usd: Decimal) -> int:
        return int((usd * usd_to_krw).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN))

    # 개별 배송 합계
    indiv_ship_usd = Decimal("0")
    indiv_tax_krw = 0
    for p in active:
        bill_kg, _ = fw.billing_weight_kg(p.weight_kg, p.dimensions_cm)
        ship = fw.estimate_shipping_usd(bill_kg)
        indiv_ship_usd += ship
        tax = estimate_korean_import_tax(
            goods_and_local_usd=p.goods_and_local_usd,
            intl_shipping_usd=ship,
            usd_to_krw=usd_to_krw,
            dispatch_country=fw.country,
            category=p.category,
        )
        indiv_tax_krw += tax.total_import_tax_krw

    indiv_ship_krw = to_krw(indiv_ship_usd)
    indiv_total_krw = indiv_ship_krw + indiv_tax_krw

    # 합배송 합계 (재포장 후 중량 합산, 추가 수수료, 보관료, 합산과세)
    combined_weight = sum((p.weight_kg for p in active), Decimal("0"))
    combined_bill_kg, _ = fw.billing_weight_kg(combined_weight)
    cons_ship_usd = fw.estimate_shipping_usd(combined_bill_kg)

    earliest = min(p.warehouse_arrival_date for p in active)
    latest = max(p.warehouse_arrival_date for p in active)
    wait_days = max(0, (latest.date() - earliest.date()).days)
    billable_storage_days = max(0, wait_days - fw.free_storage_days)
    service_usd = (
        fw.repack_fee_usd
        + fw.consolidation_fee_per_extra_usd * Decimal(len(active) - 1)
        + fw.storage_fee_per_day_usd * Decimal(billable_storage_days)
    )

    combined_goods_usd = sum((p.goods_and_local_usd for p in active), Decimal("0"))
    # 품목 중 목록통관 배제 품목이 하나라도 있으면 일반통관($150) 적용
    table = load_tariff_table()["categories"]
    has_non_list = any(not table.get(p.category, table["general"])["list_clearance_eligible"] for p in active)
    effective_category = "food_beverage" if has_non_list else active[0].category
    cons_tax = estimate_korean_import_tax(
        goods_and_local_usd=combined_goods_usd,
        intl_shipping_usd=cons_ship_usd,
        usd_to_krw=usd_to_krw,
        dispatch_country=fw.country,
        category=effective_category,
    )

    cons_ship_krw = to_krw(cons_ship_usd)
    cons_service_krw = to_krw(service_usd)
    cons_tax_krw = cons_tax.total_import_tax_krw
    cons_total_krw = cons_ship_krw + cons_service_krw + cons_tax_krw
    net_savings = indiv_total_krw - cons_total_krw
    triggers_combined_tax = indiv_tax_krw == 0 and cons_tax_krw > 0

    warnings: list[str] = []
    if any(p.warehouse_status == "in_transit" for p in active):
        warnings.append("미입고(in_transit) 물품이 포함돼 있어 최종 출고 전 입고 완료 및 실측 재확인이 필요합니다.")
    if triggers_combined_tax:
        warnings.append(
            f"합산과세 경고: 개별 발송 시 면세(0원)이나 합배송 시 과세 한도(${cons_tax.de_minimis_threshold_usd}) "
            f"초과로 관부가세 약 {cons_tax_krw:,}원이 발생합니다."
        )

    # 긴급 상품 기한 충돌 체크
    urgent_conflict = False
    kr_eta_if_consolidated = latest + timedelta(days=fw.transit_days_to_kr[1])
    for p in active:
        if p.kr_deadline is not None and kr_eta_if_consolidated > p.kr_deadline:
            urgent_conflict = True
            warnings.append(
                f"주문 {p.order_id}({p.title})는 마지막 물품 대기({wait_days}일) 시 "
                f"한국 수령 기한({p.kr_deadline.date()})을 초과합니다."
            )

    if urgent_conflict:
        strategy = "split_urgent"
        explanation = "긴급 수령 기한이 있는 상품이 있어 해당 상품은 개별 배송하고 나머지만 합배송하는 것을 권장합니다."
    elif net_savings > 0:
        strategy = "consolidate"
        explanation = f"합배송 시 개별 배송 대비 약 {net_savings:,}원 절감됩니다 (추가 대기 {wait_days}일)."
    else:
        strategy = "ship_individually"
        explanation = (
            f"개별 배송이 합배송보다 약 {abs(net_savings):,}원 유리합니다"
            + (" (합산과세 발생 영향)." if triggers_combined_tax else ".")
        )

    return ConsolidationComparison(
        forwarder_id=forwarder_id,
        eligible_order_ids=[p.order_id for p in active],
        excluded_order_reasons=excluded,
        individual_shipping_krw=indiv_ship_krw,
        individual_tax_krw=indiv_tax_krw,
        individual_total_krw=indiv_total_krw,
        consolidated_shipping_krw=cons_ship_krw,
        consolidated_service_and_storage_krw=cons_service_krw,
        consolidated_tax_krw=cons_tax_krw,
        consolidated_total_krw=cons_total_krw,
        net_savings_krw=net_savings,
        extra_wait_days=wait_days,
        triggers_combined_customs_tax=triggers_combined_tax,
        recommended_strategy=strategy,
        explanation=explanation,
        warnings=warnings,
    )


class OverseasPaymentComparisonItem(BaseModel):
    method: str  # "foreign_pg_card" | "stablecoin_direct" | "stablecoin_pg"
    provider: str
    currency_or_token: str
    network: str | None = None
    principal_krw: int | None = None
    fx_or_topup_fee_krw: int = 0
    network_gas_fee_krw: int = 0
    total_krw: int | None = None
    upper_bound_verifiable: bool = True
    auto_execution_eligible: bool = True
    notes: list[str] = Field(default_factory=list)


def compare_overseas_payment_paths(
    *,
    foreign_amount: Decimal,
    foreign_currency: str,
    fiat_krw_per_unit: Decimal | None,
    card_fx_markup_bps: int = 120,
    stablecoin_symbol: str | None = None,
    stablecoin_krw_per_unit: Decimal | None = None,
    held_stablecoin_balance: Decimal = Decimal("0"),
    topup_fee_bps: int = 50,
    network_name: str = "Base",
    network_gas_krw: int | None = 50,
    merchant_supports_stablecoin: bool = True,
) -> list[OverseasPaymentComparisonItem]:
    """해외 PG 카드 결제와 스테이블코인 결제(보유분 + 부족분 충전비 + 전송 가스비)의 원화 총비용을 비교한다."""
    results: list[OverseasPaymentComparisonItem] = []

    # 1. 해외 PG 카드 결제
    if fiat_krw_per_unit is not None and fiat_krw_per_unit > 0:
        base_krw = int((foreign_amount * fiat_krw_per_unit).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN))
        markup_krw = int(
            (Decimal(base_krw) * Decimal(card_fx_markup_bps) / Decimal(10_000)).quantize(
                Decimal("1"), rounding=ROUND_HALF_EVEN
            )
        )
        results.append(
            OverseasPaymentComparisonItem(
                method="foreign_pg_card",
                provider="해외 PG (현지 통화 카드 청구)",
                currency_or_token=foreign_currency.upper(),
                principal_krw=base_krw,
                fx_or_topup_fee_krw=markup_krw,
                network_gas_fee_krw=0,
                total_krw=base_krw + markup_krw,
                upper_bound_verifiable=True,
                auto_execution_eligible=True,
                notes=[f"해외 결제 수수료 {card_fx_markup_bps / 100:.2f}% 반영 (DCC 원화결제 비권장)"],
            )
        )
    else:
        results.append(
            OverseasPaymentComparisonItem(
                method="foreign_pg_card",
                provider="해외 PG (현지 통화 카드 청구)",
                currency_or_token=foreign_currency.upper(),
                upper_bound_verifiable=False,
                auto_execution_eligible=False,
                notes=[f"{foreign_currency.upper()} 기준 환율 미확인으로 원화 상한 산출 불가"],
            )
        )

    # 2. 해외 스테이블코인 결제 (README.md: 보유분 원화 가치 + 부족분 충전비 + 전송 비용)
    if merchant_supports_stablecoin and stablecoin_symbol:
        if stablecoin_krw_per_unit is not None and stablecoin_krw_per_unit > 0 and network_gas_krw is not None:
            used_held = min(held_stablecoin_balance, foreign_amount)
            shortfall = max(Decimal("0"), foreign_amount - used_held)
            held_krw = int((used_held * stablecoin_krw_per_unit).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN))
            shortfall_krw = int(
                (shortfall * stablecoin_krw_per_unit).quantize(Decimal("1"), rounding=ROUND_HALF_EVEN)
            )
            topup_krw = int(
                (Decimal(shortfall_krw) * Decimal(topup_fee_bps) / Decimal(10_000)).quantize(
                    Decimal("1"), rounding=ROUND_HALF_EVEN
                )
            )
            principal = held_krw + shortfall_krw
            total = principal + topup_krw + network_gas_krw
            results.append(
                OverseasPaymentComparisonItem(
                    method="stablecoin_direct",
                    provider=f"스테이블코인 지갑 직접 수납 ({network_name})",
                    currency_or_token=stablecoin_symbol.upper(),
                    network=network_name,
                    principal_krw=principal,
                    fx_or_topup_fee_krw=topup_krw,
                    network_gas_fee_krw=network_gas_krw,
                    total_krw=total,
                    upper_bound_verifiable=True,
                    auto_execution_eligible=True,
                    notes=[
                        f"보유 {used_held} {stablecoin_symbol} + 추가 충전 {shortfall} {stablecoin_symbol} "
                        f"(충전비 {topup_krw:,}원, {network_name} 가스비 {network_gas_krw:,}원)"
                    ],
                )
            )
        else:
            results.append(
                OverseasPaymentComparisonItem(
                    method="stablecoin_direct",
                    provider=f"스테이블코인 지갑 직접 수납 ({network_name})",
                    currency_or_token=stablecoin_symbol.upper(),
                    network=network_name,
                    upper_bound_verifiable=False,
                    auto_execution_eligible=False,
                    notes=["토큰 원화 시세 또는 네트워크 가스비 미확인으로 자동 실행 후보 제외"],
                )
            )

    results.sort(key=lambda item: (item.total_krw is None, item.total_krw or 10**18))
    return results
