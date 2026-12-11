"""WooCommerce Store API(상품) 및 Cart API(장바구니·배송 선택지) 어댑터.

DATA_SOURCES.md(국외 상품 가격·재고 여부, 쿠폰 적용액·청구액·배송 선택지)의 공식 명세를
FCC 공통 비교 모델(CanonicalCandidate)로 변환한다.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from fcc_commerce.models import (
    AvailabilityStatus,
    CanonicalCandidate,
    ChargeStage,
    CostItem,
    CostKind,
    FulfillmentRoute,
    MoneyAmount,
    VerificationStatus,
)


class WooShippingOption(BaseModel):
    rate_id: str
    name: str
    amount_minor: int
    currency: str
    delivery_time: str = ""
    selected: bool = False


class WooCartSnapshot(BaseModel):
    currency: str
    minor_unit: int
    items_total_minor: int
    discount_minor: int
    tax_minor: int
    shipping_minor: int | None
    checkout_total_minor: int
    shipping_options: list[WooShippingOption] = Field(default_factory=list)
    applied_coupons: list[str] = Field(default_factory=list)


def parse_woocommerce_product(
    product: dict[str, Any],
    *,
    market: str = "US",
    seller: str = "WooCommerce Store",
) -> CanonicalCandidate:
    """GET /wp-json/wc/store/v1/products 단일 항목을 CanonicalCandidate로 변환한다."""
    prices = product.get("prices") or {}
    currency = str(prices.get("currency_code") or "USD").upper()
    raw_price = prices.get("price")
    price_minor = int(raw_price) if raw_price not in (None, "") else None

    in_stock = product.get("is_in_stock")
    purchasable = product.get("is_purchasable", True)
    if in_stock is True and purchasable:
        avail = AvailabilityStatus.AVAILABLE
    elif in_stock is False:
        avail = AvailabilityStatus.SOLD_OUT
    else:
        avail = AvailabilityStatus.UNKNOWN

    cost_items: list[CostItem] = []
    if price_minor is not None:
        cost_items.append(
            CostItem(
                charge_id=f"wc-{product.get('id')}-item",
                kind=CostKind.ITEM_SUBTOTAL,
                amount_minor=price_minor,
                currency=currency,
                status=VerificationStatus.SOURCE_CONFIRMED,
                source_ref="woocommerce_store_api",
                label="상품가",
            )
        )
    # 공개 상품 API에는 주소별 배송비가 없으므로 미확인(UNKNOWN)으로 남긴다.
    cost_items.append(
        CostItem(
            charge_id=f"wc-{product.get('id')}-ship",
            kind=CostKind.INTL_SHIPPING if market.upper() != "KR" else CostKind.DOMESTIC_SHIPPING,
            amount_minor=None,
            currency=currency,
            status=VerificationStatus.UNKNOWN,
            source_ref="woocommerce_store_api",
            label="배송비",
        )
    )

    return CanonicalCandidate(
        candidate_id=f"wc:{market}:{product.get('id')}",
        source_quote_ref=f"wc-product:{product.get('id')}",
        product_key=str(product.get("sku") or product.get("id")),
        title=str(product.get("name") or ""),
        seller=seller,
        product_url=str(product.get("permalink") or ""),
        market=market.upper(),
        dispatch_country=market.upper(),
        fulfillment_route=(
            FulfillmentRoute.DOMESTIC if market.upper() == "KR" else FulfillmentRoute.CROSS_BORDER_DIRECT
        ),
        availability_status=avail,
        cost_items=cost_items,
        verification_required=["정확한 재고 잔량과 주소별 배송비·세금은 Cart API에서 확인 필요"],
    ).recompute_totals()


def parse_woocommerce_cart(cart: dict[str, Any]) -> WooCartSnapshot:
    """GET /wp-json/wc/store/v1/cart 응답에서 할인·세금·배송 선택지·최종 청구액을 추출한다."""
    totals = cart.get("totals") or {}
    currency = str(totals.get("currency_code") or "USD").upper()
    minor_unit = int(totals.get("currency_minor_unit") or 2)

    shipping_options: list[WooShippingOption] = []
    for pkg in cart.get("shipping_rates") or []:
        for rate in pkg.get("shipping_rates") or []:
            shipping_options.append(
                WooShippingOption(
                    rate_id=str(rate.get("rate_id") or ""),
                    name=str(rate.get("name") or ""),
                    amount_minor=int(rate.get("price") or 0),
                    currency=str(rate.get("currency_code") or currency).upper(),
                    delivery_time=str(rate.get("delivery_time") or ""),
                    selected=bool(rate.get("selected")),
                )
            )

    raw_ship = totals.get("total_shipping")
    ship_minor = int(raw_ship) if (raw_ship not in (None, "") and shipping_options) else None

    return WooCartSnapshot(
        currency=currency,
        minor_unit=minor_unit,
        items_total_minor=int(totals.get("total_items") or 0),
        discount_minor=int(totals.get("total_discount") or 0),
        tax_minor=int(totals.get("total_tax") or 0),
        shipping_minor=ship_minor,
        checkout_total_minor=int(totals.get("total_price") or 0),
        shipping_options=shipping_options,
        applied_coupons=[str(c.get("code")) for c in (cart.get("coupons") or []) if c.get("code")],
    )


def apply_woo_cart_to_candidate(
    candidate: CanonicalCandidate,
    cart: WooCartSnapshot,
) -> CanonicalCandidate:
    """장바구니 확정 청구액(세금·할인·배송비 포함)을 이중 합산 없이 후보에 반영한다."""
    updated = candidate.model_copy(deep=True)
    updated.checkout_amount = MoneyAmount(amount_minor=cart.checkout_total_minor, currency=cart.currency)
    items = [
        CostItem(
            charge_id="wc-cart-items",
            kind=CostKind.ITEM_SUBTOTAL,
            amount_minor=cart.items_total_minor,
            currency=cart.currency,
            included_in_checkout=True,
            source_ref="woocommerce_cart_api",
            label="장바구니 상품 합계",
        ),
        CostItem(
            charge_id="wc-cart-tax",
            kind=CostKind.LOCAL_SALES_TAX,
            amount_minor=cart.tax_minor,
            currency=cart.currency,
            included_in_checkout=True,
            source_ref="woocommerce_cart_api",
            label="장바구니 현지 세금",
        ),
    ]
    if cart.discount_minor > 0:
        items.append(
            CostItem(
                charge_id="wc-cart-discount",
                kind=CostKind.COUPON_DISCOUNT,
                amount_minor=-cart.discount_minor,
                currency=cart.currency,
                included_in_checkout=True,
                source_ref="woocommerce_cart_api",
                label="장바구니 적용 쿠폰",
            )
        )
    if cart.shipping_minor is not None:
        items.append(
            CostItem(
                charge_id="wc-cart-ship",
                kind=CostKind.INTL_SHIPPING if updated.market != "KR" else CostKind.DOMESTIC_SHIPPING,
                amount_minor=cart.shipping_minor,
                currency=cart.currency,
                included_in_checkout=True,
                source_ref="woocommerce_cart_api",
                label="장바구니 선택 배송비",
            )
        )
    else:
        items.append(
            CostItem(
                charge_id="wc-cart-ship",
                kind=CostKind.INTL_SHIPPING,
                amount_minor=None,
                currency=cart.currency,
                charge_stage=ChargeStage.CHECKOUT_NOW,
                included_in_checkout=False,
                status=VerificationStatus.UNKNOWN,
                source_ref="woocommerce_cart_api",
                label="배송비",
            )
        )
    updated.cost_items = items
    updated.verification_required = [
        v for v in updated.verification_required if "Cart API" not in v
    ]
    return updated.recompute_totals()
