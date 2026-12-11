"""스테이블코인 결제를 지원하는 판매처의 상품과 표시 가격을 조회한다."""

import argparse
import json
from decimal import Decimal
from urllib.error import URLError
from urllib.parse import urlencode, urljoin
from urllib.request import Request, urlopen
from xml.etree import ElementTree

COINBASE_SHOP = "https://coinbaseshop.com"
JPYC_EC = "https://ec.jpyc-service.com"
CR_CATALOG = "https://api.cryptorefills.com/mcp/http"
CR_TOKENS = {"EURC": "EUROC", "USDC": "USDC", "USDT": "USDT"}


def read_json(url, params=None, *, rpc=None):
    headers = {"Accept": "application/json", "User-Agent": "FCC-catalog/1.0"}
    data = None
    if params:
        url += "?" + urlencode(params)
    if rpc is not None:
        headers.update({"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
        data = json.dumps(rpc).encode()
    with urlopen(Request(url, data=data, headers=headers), timeout=20) as response:
        return json.load(response)


def coinbase_shop(keyword, limit=5):
    """Coinbase Shop에서 재고 있는 상품과 표시 가격을 조회한다."""
    result = read_json(COINBASE_SHOP + "/search/suggest.json", {
        "q": keyword, "resources[type]": "product", "resources[limit]": limit,
        "resources[options][unavailable_products]": "hide",
    })
    products = result["resources"]["results"]["products"]
    if not products:
        return []
    currency = read_json(COINBASE_SHOP + "/cart.js")["currency"]
    return [{"title": p["title"], "url": urljoin(COINBASE_SHOP, "/products/" + p["handle"]),
             "price": {"amount": str(p["price"]), "currency": currency} if p.get("price") is not None else None,
             "shipping": None, "seller": "Coinbase Shop", "market": "US",
             "listed_amount": p["price"], "listed_currency": currency,
             "merchant_tokens": ["USDC"], "shipping_status": "seller_check_required",
             "kr_direct_shipping": "unverified", "shipping_fee": None} for p in products if p.get("available")]


def kstore(keyword, limit=5):
    """공개 카탈로그에서 유럽 배대지로 받을 상품을 검색한다."""
    result = read_json("https://kstore.ee/api/catalog/v1/products", {
        "locale": "en", "q": keyword, "per_page": limit,
    })
    rows = []
    for item in result["data"]:
        if item["availability"] != "in_stock":
            continue
        price = item["price"]
        formatted_amount = format(Decimal(price["amount_cents"]).scaleb(-2), "f")
        rows.append({
            "title": item["name"], "url": item["url"], "availability": item["availability"],
            "price": {"amount": formatted_amount, "currency": price["currency"]},
            "shipping": None, "seller": "KStore", "market": "EE",
            "listed_amount": formatted_amount,
            "listed_currency": price["currency"], "merchant_tokens": ["EURC"],
            "kr_direct_shipping": "unavailable", "requires_forwarder_for_kr": True,
            "shipping_fee": None,
        })
    return rows


def jpyc_ec(keyword, limit=5):
    """상품 링크, 결제 가능 여부와 배송 필요 여부를 제공하는 공식 피드를 읽는다."""
    feed = read_json(JPYC_EC + "/api/v1/feed/products")["data"]
    found = []
    for item in feed["items"]:
        info = item["jpyc_ec"]
        if info.get("is_demo") or not info.get("online_purchase_available"):
            continue
        if item.get("availability") != "in_stock":
            continue
        search_text = " ".join([item["title"], item.get("seller_name") or ""])
        if keyword.casefold() not in search_text.casefold():
            continue
        min_jpyc = info.get("price_jpyc_min")
        requires_ship = info.get("requires_shipping")
        kr_ship = "not_applicable" if requires_ship is False else "unverified"
        found.append({"title": item["title"], "url": item["link"], "seller": item.get("seller_name") or "JPYC EC",
                      "market": "JP",
                      "price": {"amount": str(min_jpyc), "currency": "JPYC"} if min_jpyc is not None else None,
                      "shipping": None,
                      "merchant_tokens": ["JPYC"], "price_min_jpyc": min_jpyc,
                      "price_max_jpyc": info.get("price_jpyc_max"),
                      "requires_shipping": requires_ship,
                      "kr_direct_shipping": kr_ship,
                      "shipping_status": "check_fulfillment_with_seller", "shipping_fee": None})
        if len(found) == limit:
            break
    return found


def nihon_chokuhan(keyword="", limit=5):
    """일본직판이 공개한 최근 상품 RSS에서 제목으로 검색한다."""
    url = "https://www.666-666.jp/RSS/brand_rss.html"
    with urlopen(Request(url, headers={"User-Agent": "FCC-catalog/1.0"}), timeout=20) as response:
        xml = response.read().decode(response.headers.get_content_charset() or "euc-jp")
    channel = ElementTree.fromstring(xml).find("channel")
    if channel is None:
        raise ValueError("일본직판 상품 RSS를 읽을 수 없습니다.")
    rows = []
    for item in channel.findall("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if title and link and keyword.casefold() in title.casefold():
            rows.append({"title": title, "url": link, "seller": "일본직판", "market": "JP",
                         "price": None, "shipping": None, "merchant_tokens": ["JPYC"],
                         "listed_amount": None, "availability": None,
                         "kr_direct_shipping": "unavailable", "requires_forwarder_for_kr": True,
                         "shipping_fee": None})
    return rows[:limit]


def cryptorefills(brand, token, limit=5):
    """한국용 이메일 상품권에 반환된 지정 토큰의 권종별 견적을 조회한다."""
    coin = CR_TOKENS[token]
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "listProductsForCountry",
                      "arguments": {"country_code": "KR", "family_name": brand,
                                    "coin": coin, "lang": "en"}}}
    reply = read_json(CR_CATALOG, rpc=rpc)
    if "error" in reply or reply["result"].get("isError"):
        raise ValueError("Cryptorefills 상품 조회 실패")
    brands = reply["result"]["structuredContent"]["result"]
    found = []
    for family in brands:
        if family["country_code"] != "KR" or family["kind"] != "giftcard" or family.get("is_out_of_stock"):
            continue
        for item in family["products"]:
            if item.get("coin") != coin or item.get("delivery_type") != "by_email":
                continue
            found.append({"category": "gift_card", "brand": family["brand"], "product_id": item["product_id"],
                          "face_value": item["face_value"], "denomination": item["denomination"],
                          "payment_token": token, "token_amount": item.get("coin_amount"),
                          "payment_method": item.get("payment_method"),
                          "redemption_country": "KR", "delivery": "email", "kr_direct_shipping": "not_applicable"})
            if len(found) == limit:
                return found
    return found


async def search_stablecoin_shops_async(
    keyword: str,
    limit: int = 5,
    *,
    transport=None,
    timeout: float = 12.0,
) -> dict:
    """httpx.AsyncClient + tenacity + 서킷 브레이커로 스테이블코인 판매처 4곳을 비동기 병렬 조회한다."""
    import asyncio
    import sys
    from pathlib import Path
    from urllib.parse import urlsplit

    import httpx
    from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential_jitter

    repo_root = str(Path(__file__).resolve().parent.parent)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)

    from fcc_commerce.circuit_breaker import DEFAULT_CIRCUIT_BREAKERS

    def _retryable(exc: BaseException) -> bool:
        if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)):
            return True
        if isinstance(exc, httpx.HTTPStatusError):
            return exc.response.status_code in (429, 500, 502, 503, 504)
        return False

    async def _get(client: httpx.AsyncClient, url: str, params: dict | None = None) -> httpx.Response:
        host = urlsplit(url).hostname or "stablecoin"
        DEFAULT_CIRCUIT_BREAKERS.allow_request(host)
        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(3),
                wait=wait_exponential_jitter(initial=0.05, max=0.4),
                retry=retry_if_exception(_retryable),
                reraise=True,
            ):
                with attempt:
                    resp = await client.get(url, params=params)
                    resp.raise_for_status()
                    DEFAULT_CIRCUIT_BREAKERS.record_success(host)
                    return resp
        except Exception:
            DEFAULT_CIRCUIT_BREAKERS.record_failure(host)
            raise
        raise RuntimeError("예상치 못한 비동기 요청 종료")

    items: list[dict] = []
    errors: dict[str, str] = {}

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout),
        headers={"Accept": "application/json", "User-Agent": "FCC-catalog/2.0"},
        transport=transport,
    ) as client:
        async def _coinbase() -> list[dict]:
            r = await _get(
                client,
                COINBASE_SHOP + "/search/suggest.json",
                {
                    "q": keyword,
                    "resources[type]": "product",
                    "resources[limit]": limit,
                    "resources[options][unavailable_products]": "hide",
                },
            )
            prods = r.json()["resources"]["results"]["products"]
            if not prods:
                return []
            cur = (await _get(client, COINBASE_SHOP + "/cart.js")).json()["currency"]
            return [
                {
                    "title": p["title"],
                    "url": urljoin(COINBASE_SHOP, "/products/" + p["handle"]),
                    "price": {"amount": str(p["price"]), "currency": cur} if p.get("price") is not None else None,
                    "shipping": None,
                    "seller": "Coinbase Shop",
                    "market": "US",
                    "listed_amount": p["price"],
                    "listed_currency": cur,
                    "merchant_tokens": ["USDC"],
                    "shipping_status": "seller_check_required",
                    "kr_direct_shipping": "unverified",
                    "shipping_fee": None,
                }
                for p in prods
                if p.get("available")
            ]

        async def _kstore() -> list[dict]:
            r = await _get(
                client,
                "https://kstore.ee/api/catalog/v1/products",
                {"locale": "en", "q": keyword, "per_page": limit},
            )
            out: list[dict] = []
            for it in r.json()["data"]:
                if it["availability"] != "in_stock":
                    continue
                pr = it["price"]
                amt = format(Decimal(pr["amount_cents"]).scaleb(-2), "f")
                out.append(
                    {
                        "title": it["name"],
                        "url": it["url"],
                        "availability": it["availability"],
                        "price": {"amount": amt, "currency": pr["currency"]},
                        "shipping": None,
                        "seller": "KStore",
                        "market": "EE",
                        "listed_amount": amt,
                        "listed_currency": pr["currency"],
                        "merchant_tokens": ["EURC"],
                        "kr_direct_shipping": "unavailable",
                        "requires_forwarder_for_kr": True,
                        "shipping_fee": None,
                    }
                )
            return out

        async def _jpyc() -> list[dict]:
            r = await _get(client, JPYC_EC + "/api/v1/feed/products")
            feed = r.json()["data"]
            out: list[dict] = []
            for it in feed["items"]:
                info = it["jpyc_ec"]
                if info.get("is_demo") or not info.get("online_purchase_available"):
                    continue
                if it.get("availability") != "in_stock":
                    continue
                hay = " ".join([it["title"], it.get("seller_name") or ""])
                if keyword.casefold() not in hay.casefold():
                    continue
                min_jpyc = info.get("price_jpyc_min")
                req_ship = info.get("requires_shipping")
                out.append(
                    {
                        "title": it["title"],
                        "url": it["link"],
                        "seller": it.get("seller_name") or "JPYC EC",
                        "market": "JP",
                        "price": {"amount": str(min_jpyc), "currency": "JPYC"} if min_jpyc is not None else None,
                        "shipping": None,
                        "merchant_tokens": ["JPYC"],
                        "requires_shipping": req_ship,
                        "kr_direct_shipping": "not_applicable" if req_ship is False else "unverified",
                        "shipping_status": "check_fulfillment_with_seller",
                        "shipping_fee": None,
                    }
                )
                if len(out) == limit:
                    break
            return out

        async def _nihon() -> list[dict]:
            r = await _get(client, "https://www.666-666.jp/RSS/brand_rss.html")
            xml = r.content.decode(r.encoding or "euc-jp", errors="replace")
            ch = ElementTree.fromstring(xml).find("channel")
            if ch is None:
                raise ValueError("일본직판 상품 RSS를 읽을 수 없습니다.")
            out: list[dict] = []
            for it in ch.findall("item"):
                t = (it.findtext("title") or "").strip()
                lk = (it.findtext("link") or "").strip()
                if t and lk and keyword.casefold() in t.casefold():
                    out.append(
                        {
                            "title": t,
                            "url": lk,
                            "seller": "일본직판",
                            "market": "JP",
                            "price": None,
                            "shipping": None,
                            "merchant_tokens": ["JPYC"],
                            "kr_direct_shipping": "unavailable",
                            "requires_forwarder_for_kr": True,
                            "shipping_fee": None,
                        }
                    )
            return out[:limit]

        tasks = [
            ("Coinbase Shop (USDC)", _coinbase()),
            ("KStore (EURC·배대지)", _kstore()),
            ("JPYC EC (JPYC)", _jpyc()),
            ("일본직판 (JPYC·배대지)", _nihon()),
        ]
        results = await asyncio.gather(*(coro for _, coro in tasks), return_exceptions=True)
        for (name, _), res in zip(tasks, results, strict=True):
            if isinstance(res, BaseException):
                errors[name] = str(res)
            else:
                items.extend(res)

    return {
        "market": "STABLECOIN",
        "destination_country": "KR",
        "mode": "async_httpx",
        "items": items[:limit],
        "errors": errors,
        "browser_search": {
            "cryptorefills_flights": "https://www.cryptorefills.com/en/flights",
            "cryptorefills_stays": "https://www.cryptorefills.com/en/stays",
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    product_shops = {"coinbase-shop": coinbase_shop, "jpyc": jpyc_ec, "kstore": kstore,
                     "nihon-chokuhan": nihon_chokuhan}
    parser.add_argument("site", choices=(*product_shops, "cryptorefills"))
    parser.add_argument("query", nargs="?", default="", help="상품 검색어 또는 브랜드명 (일본직판은 생략 가능)")
    parser.add_argument("--token", choices=CR_TOKENS, help="Cryptorefills 견적 통화 (기본 USDC)")
    parser.add_argument("--limit", type=int, choices=range(1, 11), default=5)
    args = parser.parse_args()
    if not args.query.strip() and args.site != "nihon-chokuhan":
        parser.error("검색어 또는 브랜드명을 입력하세요.")
    if args.token and args.site != "cryptorefills":
        parser.error("--token은 Cryptorefills의 권종별 견적에 사용합니다.")
    try:
        if args.site == "cryptorefills":
            rows = cryptorefills(args.query, args.token or "USDC", args.limit)
        else:
            rows = product_shops[args.site](args.query.strip(), args.limit)
        print(json.dumps({"site": args.site, "items": rows}, ensure_ascii=False, indent=2))
    except (URLError, OSError, ValueError, KeyError, ElementTree.ParseError) as error:
        parser.exit(1, f"조회 실패: {error}\n")
