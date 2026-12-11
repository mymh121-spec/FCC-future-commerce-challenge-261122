"""비공개 API 판매처용 CSV/JSON 상품 피드 및 배대지 실측 CSV 수집·품질 측정기.

thinking.md(비공개 API 판매처의 데이터 확보)와 DATA_SOURCES.md(배대지 CSV 가져오기)를 구현한다.
"""

from __future__ import annotations

import csv
import io
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field

from fcc_commerce.models import (
    AvailabilityStatus,
    CanonicalCandidate,
    ChargeStage,
    CostItem,
    CostKind,
    FulfillmentRoute,
    VerificationStatus,
    to_minor_units,
    utc_now,
)
from fcc_commerce.unit_normalizer import normalize_product_spec


class FeedQualityMetrics(BaseModel):
    seller_id: str
    total_rows: int
    valid_rows: int
    expired_rows: int
    missing_price_rate: float
    missing_shipping_rate: float
    missing_dispatch_rate: float
    avg_staleness_minutes: float | None = None
    avg_cart_price_drift_krw: float | None = None
    warnings: list[str] = Field(default_factory=list)


class FeedIngestionResult(BaseModel):
    candidates: list[CanonicalCandidate] = Field(default_factory=list)
    needs_recheck_ids: list[str] = Field(default_factory=list)
    metrics: FeedQualityMetrics


class ForwarderActualMeasurement(BaseModel):
    """배대지 신청내역/재포장 실측 CSV 레코드."""

    application_no: str
    order_id: str
    warehouse_status: str  # received | repacked | ready_to_ship | shipped_out
    actual_weight_kg: Decimal
    volumetric_weight_kg: Decimal | None = None
    billing_weight_kg: Decimal
    weight_basis: str = "measured_after_repack"
    confirmed_freight_usd: Decimal
    valid_until: datetime | None = None
    status: VerificationStatus = VerificationStatus.SOURCE_CONFIRMED


def ingest_merchant_csv_feed(
    csv_text: str,
    *,
    seller_id: str,
    seller_name: str,
    column_map: dict[str, str] | None = None,
    cart_verified_prices_krw: dict[str, int] | None = None,
    now: datetime | None = None,
) -> FeedIngestionResult:
    """판매자가 제공한 CSV 상품 피드를 FCC CanonicalCandidate로 변환하고 누락률·만료·괴리를 측정한다."""
    ts = now or utc_now()
    cmap = {
        "offer_id": "offer_id",
        "title": "title",
        "price": "price",
        "currency": "currency",
        "shipping": "shipping",
        "stock": "stock",
        "url": "url",
        "market": "market",
        "dispatch_country": "dispatch_country",
        "updated_at": "updated_at",
        "valid_until": "valid_until",
        **(column_map or {}),
    }

    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    rows = list(reader)
    candidates: list[CanonicalCandidate] = []
    needs_recheck: list[str] = []

    missing_price = 0
    missing_shipping = 0
    missing_dispatch = 0
    expired_count = 0
    staleness_mins: list[float] = []
    drifts: list[int] = []

    def col(row: dict[str, Any], key: str) -> str:
        return str(row.get(cmap[key]) or "").strip()

    for idx, row in enumerate(rows, start=1):
        offer_id = col(row, "offer_id") or f"{seller_id}-{idx}"
        title = col(row, "title")
        if not title:
            continue
        currency = (col(row, "currency") or "KRW").upper()
        market = (col(row, "market") or "KR").upper()
        dispatch = col(row, "dispatch_country").upper() or None
        if dispatch is None:
            missing_dispatch += 1

        updated_raw = col(row, "updated_at")
        observed_at = ts
        if updated_raw:
            observed_at = datetime.fromisoformat(updated_raw)
            if observed_at.tzinfo is None:
                observed_at = observed_at.replace(tzinfo=timezone.utc)
            staleness_mins.append(max(0.0, (ts - observed_at).total_seconds() / 60.0))

        valid_raw = col(row, "valid_until")
        valid_until: datetime | None = None
        if valid_raw:
            valid_until = datetime.fromisoformat(valid_raw)
            if valid_until.tzinfo is None:
                valid_until = valid_until.replace(tzinfo=timezone.utc)
            if valid_until <= ts:
                expired_count += 1
                needs_recheck.append(offer_id)

        cost_items: list[CostItem] = []
        raw_price = col(row, "price").replace(",", "")
        if raw_price:
            price_minor = to_minor_units(raw_price, currency)
            cost_items.append(
                CostItem(
                    charge_id=f"{offer_id}:price",
                    kind=CostKind.ITEM_SUBTOTAL,
                    amount_minor=price_minor,
                    currency=currency,
                    charge_stage=ChargeStage.CHECKOUT_NOW,
                    status=VerificationStatus.ESTIMATED,
                    source_ref=f"csv_feed:{seller_id}",
                    label="피드 상품가",
                )
            )
            if cart_verified_prices_krw and offer_id in cart_verified_prices_krw and currency == "KRW":
                drifts.append(abs(cart_verified_prices_krw[offer_id] - price_minor))
        else:
            missing_price += 1
            cost_items.append(
                CostItem(
                    charge_id=f"{offer_id}:price",
                    kind=CostKind.ITEM_SUBTOTAL,
                    amount_minor=None,
                    currency=currency,
                    status=VerificationStatus.UNKNOWN,
                    source_ref=f"csv_feed:{seller_id}",
                    label="상품가",
                )
            )

        raw_ship = col(row, "shipping").replace(",", "")
        if raw_ship != "":
            cost_items.append(
                CostItem(
                    charge_id=f"{offer_id}:ship",
                    kind=CostKind.DOMESTIC_SHIPPING if dispatch == "KR" else CostKind.INTL_SHIPPING,
                    amount_minor=to_minor_units(raw_ship, currency),
                    currency=currency,
                    status=VerificationStatus.ESTIMATED,
                    source_ref=f"csv_feed:{seller_id}",
                    label="배송비",
                )
            )
        else:
            missing_shipping += 1
            cost_items.append(
                CostItem(
                    charge_id=f"{offer_id}:ship",
                    kind=CostKind.DOMESTIC_SHIPPING if dispatch == "KR" else CostKind.INTL_SHIPPING,
                    amount_minor=None,
                    currency=currency,
                    status=VerificationStatus.UNKNOWN,
                    source_ref=f"csv_feed:{seller_id}",
                    label="배송비",
                )
            )

        stock_raw = col(row, "stock").lower()
        avail = {
            "in_stock": AvailabilityStatus.AVAILABLE,
            "available": AvailabilityStatus.AVAILABLE,
            "out_of_stock": AvailabilityStatus.SOLD_OUT,
            "sold_out": AvailabilityStatus.SOLD_OUT,
        }.get(stock_raw, AvailabilityStatus.UNKNOWN)

        route = (
            FulfillmentRoute.DOMESTIC
            if dispatch == "KR"
            else (FulfillmentRoute.CROSS_BORDER_DIRECT if dispatch else FulfillmentRoute.UNKNOWN)
        )
        spec = normalize_product_spec(title)
        cand = CanonicalCandidate(
            candidate_id=f"feed:{seller_id}:{offer_id}",
            source_quote_ref=f"csv:{seller_id}:{observed_at.isoformat()}",
            product_key=offer_id,
            title=title,
            seller=seller_name,
            product_url=col(row, "url"),
            market=market,
            dispatch_country=dispatch,
            fulfillment_route=route,
            availability_status=avail,
            normalized_quantity=spec.total_base_quantity,
            normalized_unit=spec.base_unit,
            cost_items=cost_items,
            observed_at=observed_at,
            valid_until=valid_until,
        ).recompute_totals()
        candidates.append(cand)

    total = max(1, len(rows))
    warnings: list[str] = []
    if expired_count > 0:
        warnings.append(f"유효기간 만료 항목 {expired_count}건을 재확인 대상으로 분류했습니다.")
    if missing_price / total > 0.2:
        warnings.append(f"가격 누락률이 높습니다 ({missing_price / total:.0%}).")

    metrics = FeedQualityMetrics(
        seller_id=seller_id,
        total_rows=len(rows),
        valid_rows=len(candidates) - expired_count,
        expired_rows=expired_count,
        missing_price_rate=round(missing_price / total, 4),
        missing_shipping_rate=round(missing_shipping / total, 4),
        missing_dispatch_rate=round(missing_dispatch / total, 4),
        avg_staleness_minutes=round(sum(staleness_mins) / len(staleness_mins), 2) if staleness_mins else None,
        avg_cart_price_drift_krw=round(sum(drifts) / len(drifts), 2) if drifts else None,
        warnings=warnings,
    )
    return FeedIngestionResult(candidates=candidates, needs_recheck_ids=needs_recheck, metrics=metrics)


def parse_forwarder_measurement_csv(csv_text: str) -> list[ForwarderActualMeasurement]:
    """배대지가 제공한 입고·재포장 실측 중량·확정 운임 CSV를 파싱한다."""
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    records: list[ForwarderActualMeasurement] = []
    for row in reader:
        actual = Decimal(str(row["actual_weight_kg"]).strip())
        vol_raw = str(row.get("volumetric_weight_kg") or "").strip()
        vol = Decimal(vol_raw) if vol_raw else None
        billing = Decimal(str(row.get("billing_weight_kg") or max(actual, vol or actual)).strip())
        valid_raw = str(row.get("valid_until") or "").strip()
        valid_until = datetime.fromisoformat(valid_raw) if valid_raw else None
        records.append(
            ForwarderActualMeasurement(
                application_no=str(row["application_no"]).strip(),
                order_id=str(row["order_id"]).strip(),
                warehouse_status=str(row.get("warehouse_status") or "repacked").strip(),
                actual_weight_kg=actual,
                volumetric_weight_kg=vol,
                billing_weight_kg=billing,
                confirmed_freight_usd=Decimal(str(row["confirmed_freight_usd"]).strip()),
                valid_until=valid_until,
            )
        )
    return records
