"""api_data 수집기 응답과 fcc_commerce 공통 비교 모델 사이의 변환 브리지."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from fcc_commerce.models import (
    AvailabilityStatus,
    CanonicalCandidate,
    ChargeStage,
    CostItem,
    CostKind,
    FulfillmentRoute,
    FxRateQuote,
    VerificationStatus,
    to_minor_units,
)
from fcc_commerce.unit_normalizer import normalize_product_spec


def _rates_to_fx_quotes(rates_payload: dict[str, Any] | None) -> list[FxRateQuote]:
    if not isinstance(rates_payload, dict):
        return []
    quotes: list[FxRateQuote] = []
    sources = rates_payload.get("sources") or {}
    groups = (
        ("fiat", sources.get("fiat", "ECOS")),
        ("stablecoins", sources.get("stablecoins", "Upbit")),
    )
    for group_name, default_src in groups:
        group = rates_payload.get(group_name) or {}
        if not isinstance(group, dict):
            continue
        for code, entry in group.items():
            if not isinstance(entry, dict) or not entry.get("krw_per_unit"):
                continue
            quotes.append(
                FxRateQuote(
                    base_currency=code,
                    quote_currency="KRW",
                    rate=Decimal(str(entry["krw_per_unit"])),
                    source_ref=str(entry.get("source") or default_src),
                    rate_date=entry.get("rate_date"),
                    status=VerificationStatus.ESTIMATED,
                )
            )
    return quotes


def offer_dict_to_canonical(
    item: dict[str, Any],
    *,
    rates_payload: dict[str, Any] | None = None,
    requested_quantity: int = 1,
) -> CanonicalCandidate:
    """direct_shipping / stablecoin_shops의 상품 dict를 CanonicalCandidate로 정규화한다."""
    market = str(item.get("market") or "UNKNOWN").upper()
    seller = str(item.get("seller") or "판매처 미상")
    title = str(item.get("title") or "")
    url = str(item.get("url") or "")
    key_raw = json.dumps([market, seller, url or title], ensure_ascii=False).encode("utf-8")
    product_key = hashlib.sha256(key_raw).hexdigest()[:16]

    dispatch = item.get("dispatch_country")
    if dispatch is None and market == "KR" and item.get("kr_direct_shipping") == "not_applicable":
        dispatch = "KR"

    if item.get("requires_forwarder_for_kr"):
        route = FulfillmentRoute.CROSS_BORDER_FORWARDER
    elif item.get("delivery") == "email" or item.get("category") == "gift_card":
        route = FulfillmentRoute.DIGITAL
    elif dispatch == "KR":
        route = FulfillmentRoute.DOMESTIC
    elif dispatch is not None and dispatch != "KR":
        route = FulfillmentRoute.CROSS_BORDER_DIRECT
    elif market != "KR":
        route = FulfillmentRoute.CROSS_BORDER_DIRECT
    else:
        route = FulfillmentRoute.UNKNOWN

    avail_raw = str(item.get("seller_availability") or item.get("availability") or "").lower()
    avail_map = {
        "instock": AvailabilityStatus.AVAILABLE,
        "in_stock": AvailabilityStatus.AVAILABLE,
        "availableforsale": AvailabilityStatus.FOR_SALE,
        "outofstock": AvailabilityStatus.SOLD_OUT,
        "preorder": AvailabilityStatus.BACKORDER,
    }
    fallback_avail = AvailabilityStatus.FOR_SALE if item.get("price") else AvailabilityStatus.UNKNOWN
    availability = avail_map.get(avail_raw, fallback_avail)

    cost_items: list[CostItem] = []
    verification_required: list[str] = []

    price = item.get("price")
    if isinstance(price, dict) and price.get("amount") not in (None, "") and price.get("currency"):
        cur = str(price["currency"]).upper()
        unit_minor = to_minor_units(str(price["amount"]), cur)
        cost_items.append(
            CostItem(
                charge_id=f"{product_key}:item",
                kind=CostKind.ITEM_SUBTOTAL,
                amount_minor=unit_minor * requested_quantity,
                currency=cur,
                charge_stage=ChargeStage.CHECKOUT_NOW,
                included_in_checkout=False,
                status=VerificationStatus.SOURCE_CONFIRMED
                if item.get("price_source") == "buyer_confirmed"
                else VerificationStatus.ESTIMATED,
                source_ref=str(item.get("price_source") or seller),
                label="상품가",
            )
        )
    else:
        verification_required.append("판매처 표시 가격 미확인")

    shipping = item.get("shipping")
    if route != FulfillmentRoute.DIGITAL:
        if isinstance(shipping, dict) and shipping.get("amount") not in (None, "") and shipping.get("currency"):
            s_cur = str(shipping["currency"]).upper()
            cost_items.append(
                CostItem(
                    charge_id=f"{product_key}:ship",
                    kind=CostKind.DOMESTIC_SHIPPING if route == FulfillmentRoute.DOMESTIC else CostKind.INTL_SHIPPING,
                    amount_minor=to_minor_units(str(shipping["amount"]), s_cur),
                    currency=s_cur,
                    charge_stage=ChargeStage.CHECKOUT_NOW,
                    included_in_checkout=False,
                    status=VerificationStatus.ESTIMATED,
                    source_ref=seller,
                    label="배송비",
                )
            )
        else:
            cost_items.append(
                CostItem(
                    charge_id=f"{product_key}:ship",
                    kind=CostKind.DOMESTIC_SHIPPING if route == FulfillmentRoute.DOMESTIC else CostKind.INTL_SHIPPING,
                    amount_minor=None,
                    currency="KRW",
                    charge_stage=ChargeStage.CHECKOUT_NOW,
                    included_in_checkout=False,
                    required_for_total=True,
                    status=VerificationStatus.UNKNOWN,
                    source_ref=seller,
                    label="배송비",
                )
            )

    if item.get("kr_direct_shipping") == "unverified":
        verification_required.append("한국 직배송 가능 여부 판매처 확인 필요")
    if item.get("requires_forwarder_for_kr"):
        verification_required.append("한국 수령 시 배대지 경유 필수")

    spec = normalize_product_spec(title, requested_quantity=requested_quantity)
    checked_raw = item.get("checked_at")
    observed = (
        datetime.fromisoformat(checked_raw)
        if isinstance(checked_raw, str) and checked_raw
        else datetime.now(timezone.utc)
    )

    cand = CanonicalCandidate(
        candidate_id=f"{market}:{product_key}",
        source_quote_ref=f"{seller}:{observed.isoformat()}",
        product_key=product_key,
        title=title,
        seller=seller,
        product_url=url,
        variant_attributes={
            k: item[k]
            for k in ("model_code", "color", "category", "merchant_tokens", "price_basis")
            if item.get(k) is not None
        },
        requested_quantity=requested_quantity,
        normalized_quantity=spec.total_base_quantity,
        normalized_unit=spec.base_unit,
        market=market,
        dispatch_country=dispatch,
        fulfillment_route=route,
        availability_status=availability,
        route_status=VerificationStatus.ESTIMATED if route != FulfillmentRoute.UNKNOWN else VerificationStatus.UNKNOWN,
        cost_items=cost_items,
        fx_rates=_rates_to_fx_quotes(rates_payload),
        observed_at=observed,
        verification_required=verification_required,
    )
    return cand.recompute_totals()
