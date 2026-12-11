"""Playwright 동적 렌더링 / HTML DOM 구조화(JSON-LD·OpenGraph·배송 문구) 상품 견적 검증기.

- playwright가 설치되어 있고 `prefer_playwright=True`이면 헤드리스 Chromium으로 JS 동적 렌더링 페이지를 수집한다.
- 미설치 환경이나 정적 페이지에서는 `httpx` + `tenacity`로 가져온 HTML에서
  `schema.org/Product` JSON-LD, OpenGraph 메타 태그, 배송비/품절 문구를 결정론적으로 추출한다.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from fcc_commerce.bridge import offer_dict_to_canonical
from fcc_commerce.models import CanonicalCandidate

try:
    from playwright.sync_api import sync_playwright as _sync_playwright  # type: ignore[import-not-found]
except ImportError:
    _sync_playwright = None


class StorefrontPageSnapshot(BaseModel):
    page_url: str
    seller: str
    market: str = "KR"
    title: str = ""
    price_amount: str | None = None
    currency: str | None = None
    shipping_amount: str | None = None
    shipping_currency: str | None = None
    availability: str = "unknown"  # in_stock | out_of_stock | preorder | unknown
    gtin: str | None = None
    sku: str | None = None
    renderer: str = "html_static"  # playwright_chromium | httpx_static | html_static
    extraction_sources: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class _StructuredHtmlParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_jsonld = False
        self._in_title = False
        self._buf: list[str] = []
        self.jsonld_blocks: list[str] = []
        self.meta: dict[str, str] = {}
        self.title_text: str = ""
        self.visible_chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "script":
            if "ld+json" in attr_map.get("type", "").lower():
                self._in_jsonld = True
                self._buf = []
            else:
                self._skip_depth += 1
        elif t == "style":
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True
            self._buf = []
        elif t == "meta":
            key = (attr_map.get("property") or attr_map.get("name") or "").strip().lower()
            content = attr_map.get("content", "").strip()
            if key and content and key not in self.meta:
                self.meta[key] = content

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "script":
            if self._in_jsonld:
                self.jsonld_blocks.append("".join(self._buf))
                self._in_jsonld = False
                self._buf = []
            elif self._skip_depth > 0:
                self._skip_depth -= 1
        elif t == "style" and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title" and self._in_title:
            self.title_text = "".join(self._buf).strip()
            self._in_title = False
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._in_jsonld or self._in_title:
            self._buf.append(data)
        elif self._skip_depth == 0:
            stripped = data.strip()
            if stripped:
                self.visible_chunks.append(stripped)


def _clean_decimal_str(val: Any) -> str | None:
    if val is None or val == "":
        return None
    cleaned = re.sub(r"[^0-9.\-]", "", str(val))
    if not cleaned:
        return None
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return None
    return format(dec, "f") if dec.is_finite() and dec >= 0 else None


def _norm_availability(raw: str | None) -> str:
    if not raw:
        return "unknown"
    low = raw.lower()
    if "instock" in low or "in_stock" in low or "in stock" in low:
        return "in_stock"
    if "outofstock" in low or "out_of_stock" in low or "soldout" in low or "sold out" in low or "품절" in raw:
        return "out_of_stock"
    if "preorder" in low or "backorder" in low or "예약" in raw:
        return "preorder"
    return "unknown"


def _iter_product_nodes(obj: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(obj, list):
        for item in obj:
            found.extend(_iter_product_nodes(item))
    elif isinstance(obj, dict):
        t = obj.get("@type")
        types = [t] if isinstance(t, str) else (t if isinstance(t, list) else [])
        if any(str(x).lower().endswith("product") for x in types):
            found.append(obj)
        if "@graph" in obj:
            found.extend(_iter_product_nodes(obj["@graph"]))
    return found


def extract_structured_offer_from_html(
    html: str,
    *,
    page_url: str,
    market: str = "KR",
    seller: str | None = None,
    renderer: str = "html_static",
) -> StorefrontPageSnapshot:
    """HTML 문서에서 JSON-LD·OpenGraph·배송/품절 텍스트를 추출해 정규화 스냅샷을 반환한다."""
    parser = _StructuredHtmlParser()
    parser.feed(html)

    host = urlsplit(page_url).hostname or "storefront"
    snap = StorefrontPageSnapshot(
        page_url=page_url,
        seller=seller or host,
        market=market.upper(),
        renderer=renderer,
    )

    # 1) JSON-LD schema.org/Product 우선 추출
    for raw_block in parser.jsonld_blocks:
        try:
            parsed_json = json.loads(raw_block)
        except json.JSONDecodeError:
            continue
        products = _iter_product_nodes(parsed_json)
        if not products:
            continue
        prod = products[0]
        snap.extraction_sources.append("json_ld")
        if prod.get("name"):
            snap.title = str(prod["name"]).strip()
        for g_key in ("gtin13", "gtin14", "gtin12", "gtin8", "gtin"):
            if prod.get(g_key):
                snap.gtin = str(prod[g_key]).strip()
                break
        if prod.get("sku") or prod.get("mpn"):
            snap.sku = str(prod.get("sku") or prod.get("mpn")).strip()

        offers = prod.get("offers")
        offer_obj = offers[0] if isinstance(offers, list) and offers else (offers if isinstance(offers, dict) else {})
        if offer_obj:
            snap.price_amount = _clean_decimal_str(offer_obj.get("price") or offer_obj.get("lowPrice"))
            if offer_obj.get("priceCurrency"):
                snap.currency = str(offer_obj["priceCurrency"]).strip().upper()
            snap.availability = _norm_availability(str(offer_obj.get("availability") or ""))
            ship_det = offer_obj.get("shippingDetails")
            if isinstance(ship_det, list) and ship_det:
                ship_det = ship_det[0]
            if isinstance(ship_det, dict):
                rate = ship_det.get("shippingRate")
                if isinstance(rate, dict):
                    snap.shipping_amount = _clean_decimal_str(rate.get("value"))
                    if rate.get("currency"):
                        snap.shipping_currency = str(rate["currency"]).strip().upper()
        break

    # 2) OpenGraph / Meta 태그 보강
    meta = parser.meta
    if not snap.title:
        snap.title = meta.get("og:title") or parser.title_text
        if snap.title:
            snap.extraction_sources.append("meta_title")
    if snap.price_amount is None:
        meta_price = _clean_decimal_str(
            meta.get("product:price:amount") or meta.get("og:price:amount") or meta.get("twitter:data1")
        )
        if meta_price is not None:
            snap.price_amount = meta_price
            snap.extraction_sources.append("meta_price")
    if snap.currency is None:
        meta_cur = meta.get("product:price:currency") or meta.get("og:price:currency")
        if meta_cur:
            snap.currency = meta_cur.strip().upper()
    if snap.availability == "unknown":
        meta_avail = meta.get("product:availability") or meta.get("og:availability")
        if meta_avail:
            snap.availability = _norm_availability(meta_avail)

    # 3) 본문 텍스트에서 무료배송/배송비/품절 단서 보조 추출
    visible_text = " ".join(parser.visible_chunks)
    if snap.shipping_amount is None:
        if re.search(r"무료\s*배송|free\s+shipping", visible_text, re.I):
            snap.shipping_amount = "0"
            snap.shipping_currency = snap.currency or ("KRW" if snap.market == "KR" else "USD")
            snap.extraction_sources.append("dom_shipping_text")
        else:
            kr_ship = re.search(r"배송비\s*[:：]?\s*([0-9,]+)\s*원", visible_text)
            if kr_ship:
                snap.shipping_amount = _clean_decimal_str(kr_ship.group(1))
                snap.shipping_currency = "KRW"
                snap.extraction_sources.append("dom_shipping_text")
            else:
                usd_ship = re.search(r"shipping\s*[:：]?\s*\$\s*([0-9]+(?:\.[0-9]{1,2})?)", visible_text, re.I)
                if usd_ship:
                    snap.shipping_amount = _clean_decimal_str(usd_ship.group(1))
                    snap.shipping_currency = "USD"
                    snap.extraction_sources.append("dom_shipping_text")

    if snap.availability == "unknown" and re.search(r"품절|일시품절|sold\s*out|out\s*of\s*stock", visible_text, re.I):
        snap.availability = "out_of_stock"
        snap.extraction_sources.append("dom_stock_text")

    return snap


def snapshot_to_canonical_candidate(
    snap: StorefrontPageSnapshot,
    *,
    rates_payload: dict[str, Any] | None = None,
) -> CanonicalCandidate:
    """추출된 웹페이지 스냅샷을 FCC 공통 비교 후보(`CanonicalCandidate`)로 변환한다."""
    item: dict[str, Any] = {
        "title": snap.title or snap.seller,
        "url": snap.page_url,
        "seller": snap.seller,
        "market": snap.market,
        "dispatch_country": "KR" if snap.market == "KR" else snap.market,
        "kr_direct_shipping": "not_applicable" if snap.market == "KR" else "unverified",
        "availability": snap.availability,
        "price": {"amount": snap.price_amount, "currency": snap.currency}
        if snap.price_amount is not None and snap.currency
        else None,
        "shipping": {"amount": snap.shipping_amount, "currency": snap.shipping_currency}
        if snap.shipping_amount is not None and snap.shipping_currency
        else None,
        "model_code": snap.sku,
        "price_source": snap.renderer,
    }
    return offer_dict_to_canonical(item, rates_payload=rates_payload)


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=0.05, max=0.5),
    retry=retry_if_exception_type((httpx.TransportError, httpx.HTTPStatusError)),
    reraise=True,
)
def _fetch_html_httpx(url: str, *, timeout: float, transport: httpx.BaseTransport | None) -> str:
    headers = {"User-Agent": "FCC-StorefrontVerifier/2.0", "Accept": "text/html,application/xhtml+xml"}
    with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers, transport=transport) as client:
        resp = client.get(url)
        if resp.status_code >= 500 or resp.status_code == 429:
            resp.raise_for_status()
        resp.raise_for_status()
        return resp.text


def verify_storefront_page(
    url: str,
    *,
    market: str = "KR",
    seller: str | None = None,
    prefer_playwright: bool = False,
    timeout: float = 10.0,
    transport: httpx.BaseTransport | None = None,
) -> StorefrontPageSnapshot:
    """동적 렌더링(Playwright 설치 시) 또는 httpx 정적 HTML로 상품 페이지를 검증·추출한다."""
    html: str
    renderer: str
    notes: list[str] = []

    if prefer_playwright and _sync_playwright is not None and transport is None:
        with _sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.goto(url, wait_until="networkidle", timeout=int(timeout * 1000))
                html = page.content()
                renderer = "playwright_chromium"
            finally:
                browser.close()
    else:
        if prefer_playwright and _sync_playwright is None:
            notes.append("playwright 미설치로 httpx 정적 HTML 추출로 자동 폴백했습니다.")
        html = _fetch_html_httpx(url, timeout=timeout, transport=transport)
        renderer = "httpx_static"

    snap = extract_structured_offer_from_html(html, page_url=url, market=market, seller=seller, renderer=renderer)
    snap.notes.extend(notes)
    return snap
