"""httpx.AsyncClient + tenacity 기반 비동기 고성능 다국가 상품·환율 수집기.

- 연결 풀링 및 동시성 제한으로 다수의 Shopify/WooCommerce/환율/시세 엔드포인트를 병렬 조회한다.
- 일시적 429/5xx/네트워크 오류에는 지수 백오프 재시도를 적용하고, 개별 판매처 장애는 errors에 격리한다.
- httpx.MockTransport 주입을 지원해 네트워크 없이 결정적 테스트가 가능하다.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import httpx
from pydantic import BaseModel, Field
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential_jitter

from fcc_commerce.models import CanonicalCandidate
from fcc_commerce.woocommerce_adapter import parse_woocommerce_product

RETRYABLE_HTTP_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})

SHOPIFY_SEARCH_QUERY = """
query AsyncProducts($query: String!, $limit: Int!, $language: LanguageCode!)
@inContext(country: KR, language: $language) {
  search(query: $query, first: $limit, types: [PRODUCT], unavailableProducts: HIDE) {
    nodes { ... on Product {
      id title onlineStoreUrl availableForSale
      priceRange { minVariantPrice { amount currencyCode } }
    } }
  }
}
"""


def _should_retry(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_HTTP_CODES
    return False


class StorefrontTarget(BaseModel):
    market: str
    host: str
    seller: str
    language: str = "KO"


class AsyncBatchResult(BaseModel):
    items: list[dict[str, Any]] = Field(default_factory=list)
    errors: dict[str, str] = Field(default_factory=dict)


class AsyncCommerceCollector:
    """비동기 연결 풀을 공유하며 여러 판매처와 시세 API를 동시에 수집한다."""

    def __init__(
        self,
        *,
        timeout: float = 10.0,
        max_concurrency: int = 8,
        retry_attempts: int = 3,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._timeout = timeout
        self._max_concurrency = max_concurrency
        self._retry_attempts = retry_attempts
        self._transport = transport

    def _make_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=httpx.Timeout(self._timeout),
            follow_redirects=True,
            headers={"User-Agent": "FCC-async-catalog/2.0", "Accept": "application/json"},
            transport=self._transport,
            limits=httpx.Limits(max_connections=24, max_keepalive_connections=12),
        )

    async def _request_json(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(self._retry_attempts),
            wait=wait_exponential_jitter(initial=0.05, max=0.5),
            retry=retry_if_exception(_should_retry),
            reraise=True,
        ):
            with attempt:
                resp = await client.request(method, url, params=params, json=json_body)
                resp.raise_for_status()
                return resp.json()
        raise RuntimeError("예상치 못한 재시도 종료")

    async def fetch_shopify_storefronts(
        self,
        targets: list[StorefrontTarget],
        keyword: str,
        *,
        limit: int = 5,
    ) -> AsyncBatchResult:
        sem = asyncio.Semaphore(self._max_concurrency)
        items: list[dict[str, Any]] = []
        errors: dict[str, str] = {}
        checked_at = datetime.now(timezone.utc).isoformat()

        async with self._make_client() as client:
            async def _fetch_one(target: StorefrontTarget) -> None:
                url = f"https://{target.host}/api/2026-10/graphql.json"
                body = {
                    "query": SHOPIFY_SEARCH_QUERY,
                    "variables": {"query": keyword, "limit": limit, "language": target.language},
                }
                async with sem:
                    try:
                        data = await self._request_json(client, "POST", url, json_body=body)
                        if data.get("errors"):
                            raise RuntimeError("GraphQL 오류 응답")
                        nodes = data.get("data", {}).get("search", {}).get("nodes", [])
                        for prod in nodes:
                            if not prod.get("availableForSale") or not prod.get("onlineStoreUrl"):
                                continue
                            p = prod["priceRange"]["minVariantPrice"]
                            items.append(
                                {
                                    "title": prod["title"],
                                    "url": prod["onlineStoreUrl"],
                                    "price": {"amount": str(p["amount"]), "currency": p["currencyCode"]},
                                    "shipping": None,
                                    "shipping_status": "seller_check_required",
                                    "dispatch_country": "KR" if target.market == "KR" else None,
                                    "kr_direct_shipping": "not_applicable" if target.market == "KR" else "unverified",
                                    "market": target.market,
                                    "seller": target.seller,
                                    "storefront_host": target.host,
                                    "product_id": prod.get("id"),
                                    "price_basis": "min_variant_price",
                                    "checked_at": checked_at,
                                }
                            )
                    except Exception as exc:
                        errors[target.seller] = str(exc)

            await asyncio.gather(*(_fetch_one(t) for t in targets))

        return AsyncBatchResult(items=items, errors=errors)

    async def fetch_woocommerce_products(
        self,
        base_url: str,
        keyword: str,
        *,
        market: str = "US",
        seller: str = "WooCommerce Store",
        limit: int = 5,
    ) -> list[CanonicalCandidate]:
        url = base_url.rstrip("/") + "/wp-json/wc/store/v1/products"
        async with self._make_client() as client:
            data = await self._request_json(client, "GET", url, params={"search": keyword, "per_page": limit})
        if not isinstance(data, list):
            return []
        return [parse_woocommerce_product(p, market=market, seller=seller) for p in data[:limit]]

    async def fetch_frankfurter_and_upbit_rates(self) -> dict[str, Any]:
        """Frankfurter 법정통화 환율과 업비트 KRW 스테이블코인 시세를 비동기로 동시 조회한다."""
        result: dict[str, Any] = {
            "quote_currency": "KRW",
            "sources": {"fiat": "Frankfurter", "stablecoins": "업비트 KRW"},
            "fiat": None,
            "stablecoins": None,
            "errors": {},
        }
        ff_url = "https://api.frankfurter.dev/v1/latest?base=KRW&symbols=USD,JPY,EUR,CNY,GBP,AUD"
        upbit_url = "https://api.upbit.com/v1/ticker/all?quote_currencies=KRW"

        async with self._make_client() as client:
            async def _get_ff() -> None:
                try:
                    data = await self._request_json(client, "GET", ff_url)
                    raw = data.get("rates") or {}
                    fiat: dict[str, Any] = {}
                    for sym, per_krw in raw.items():
                        code = "CNH" if sym == "CNY" else sym
                        dec = Decimal(str(per_krw))
                        if dec > 0:
                            fiat[code] = {
                                "krw_per_unit": format((Decimal("1") / dec).quantize(Decimal("0.0001")), "f"),
                                "rate_date": data.get("date"),
                            }
                    result["fiat"] = fiat
                except Exception as exc:
                    result["errors"]["fiat"] = str(exc)

            async def _get_upbit() -> None:
                try:
                    rows = await self._request_json(client, "GET", upbit_url)
                    tokens = {"USDC": "USD", "USDT": "USD", "EURC": "EUR", "JPYC": "JPY"}
                    quotes = {
                        sym: {"peg_currency": peg, "krw_per_unit": None, "updated_at": None}
                        for sym, peg in tokens.items()
                    }
                    for row in rows:
                        mkt = str(row.get("market") or "")
                        cur, _, sym = mkt.partition("-")
                        if cur == "KRW" and sym in quotes and row.get("trade_price"):
                            quotes[sym]["krw_per_unit"] = str(row["trade_price"])
                    result["stablecoins"] = quotes
                except Exception as exc:
                    result["errors"]["stablecoins"] = str(exc)

            await asyncio.gather(_get_ff(), _get_upbit())

        return result
