"""한국 국내 배송 및 해외 직배송 상품 조회. 실행 방법은 README.md 참조."""

import argparse
import base64
import hmac
import json
import os
import re
import subprocess
import unicodedata
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from html import unescape
from http.client import HTTPException
from itertools import zip_longest
from pathlib import Path
from time import time_ns
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

try:
    from http_client import ThreadSafeTTLCache
except ImportError:
    ThreadSafeTTLCache = None  # type: ignore[assignment]

try:
    from fcc_commerce.glossary_translator import lookup_glossary_translation
except ImportError:
    lookup_glossary_translation = None  # type: ignore[assignment]

EBAY_DOMAINS = {"US": "ebay.com", "DE": "ebay.de", "FR": "ebay.fr", "GB": "ebay.co.uk",
                "IT": "ebay.it", "ES": "ebay.es"}
EBAY_COUNTRIES = tuple(EBAY_DOMAINS)


def credential(name):
    value = os.getenv(name)
    if value:
        return value
    try:
        import keyring  # type: ignore[import-not-found]
        stored = keyring.get_password("fcc-commerce", name)
        if stored:
            return stored
    except Exception:
        pass
    try:
        result = subprocess.run(
            ["secret-tool", "lookup", "service", "fcc-commerce", "name", name],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=15,
        )
    except FileNotFoundError:
        raise ValueError(f"{name} 환경변수를 설정하거나 secret-tool을 설치해 키링에 저장하세요.") from None
    except subprocess.TimeoutExpired:
        raise ValueError(f"키링 응답 시간이 초과되었습니다. 잠금 상태를 확인하세요 ({name}).") from None
    secret = result.stdout.rstrip("\n")
    if result.returncode or not secret:
        raise ValueError(f"키링에서 {name}을 읽을 수 없습니다. 잠금 상태와 등록 이름을 확인하세요.")
    return secret


def request_json(url, *, query=None, form=None, json_body=None, headers=None, timeout=15):
    if query:
        url += "?" + urlencode(query)
    data = urlencode(form).encode() if form is not None else None
    if json_body is not None:
        data = json.dumps(json_body).encode()
        headers = {"Content-Type": "application/json", **(headers or {})}
    request = Request(url, data=data, headers={"Accept": "application/json", **(headers or {})})
    try:
        with urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f"{request.host} HTTP {exc.code}") from exc


def money(amount, currency):
    if amount is None or amount == "" or not currency:
        return None
    return {"amount": str(amount), "currency": currency}


def offer(title, url, price, shipping, status, dispatch=None, *, kr_direct_shipping="unverified"):
    return {
        "title": title, "url": url, "price": price, "shipping": shipping,
        "shipping_status": status, "dispatch_country": dispatch,
        "kr_direct_shipping": kr_direct_shipping,
    }


KR_STORES = {"yokorea.store": "Yo! Korea", "pesado585.co.kr": "Pesado Korea"}
JP_STORES = {"japanesetaste.kr": "Japanese Taste", "www.smikiejapan.com": "SmikieJapan"}
CN_STORES = {"lapsangstore.com": "LAPSANGSTORE", "stationerypal.com": "Stationery Pal"}
STOREFRONTS = {
    "KR": KR_STORES,
    "JP": JP_STORES,
    "CN": CN_STORES,
    "US": {"yosekastationery.com": "Yoseka Stationery"},
    "GB": {"cultpens.com": "Cult Pens"},
    "DE": {"www.papierundstift.de": "Papier & Stift"},
    "FR": {"www.art-du-papier.fr": "L’Art du Papier"},
    "IT": {"sanroccoitalia.it": "San Rocco Italia"},
    "ES": {"twojeys.com": "Twojeys"},
    "AU": {"www.boody.com.au": "Boody", "ozanwarehouse.com": "OZAN Warehouse"},
    "TW": {"www.ystudiostyle.com": "YSTUDIO"},
}
MARKET_LANGUAGE = {"JP": "JA", "CN": "ZH_CN", "TW": "ZH_TW", "DE": "DE", "FR": "FR",
                   "IT": "IT", "ES": "ES"}
SEARCH_ERRORS = (OSError, HTTPException, RuntimeError, ValueError, KeyError, TypeError)
KR_CATALOG_QUERY = """
query Products(
  $query: String!, $limit: Int!, $withOrigin: Boolean!, $language: LanguageCode!
) @inContext(country: KR, language: $language) {
  localization { availableLanguages { isoCode } }
  search(query: $query, first: $limit, types: [PRODUCT], unavailableProducts: HIDE) {
    nodes { ... on Product {
      id title onlineStoreUrl availableForSale
      options @include(if: $withOrigin) { name values }
      priceRange { minVariantPrice { amount currencyCode } }
    } }
  }
}
"""


def mainland_dispatch(options):
    origin_names = {"ships from", "ship from", "dispatch country", "출고지", "발송지", "发货地"}
    mainland = {"cn", "mainland china", "china mainland", "중국 본토", "中国大陆", "中国内地"}
    for option in options:
        if option["name"].strip().casefold() in origin_names:
            values = {value.strip().casefold() for value in option["values"]}
            return bool(values) and values <= mainland
    return False


def storefront_page(host, seller, keyword, limit, market, language="KO"):
    response = request_json(
        f"https://{host}/api/2026-10/graphql.json",
        timeout=5 if market == "KR" else 15,
        json_body={"query": KR_CATALOG_QUERY, "variables": {"query": keyword, "limit": limit,
                  "withOrigin": market == "CN", "language": language}},
    )
    if response.get("errors") or response.get("extensions", {}).get("context", {}).get("country") != "KR":
        raise RuntimeError("한국 시장의 상품 응답을 확인할 수 없습니다.")
    checked_at = datetime.now(timezone.utc).isoformat()
    rows = []
    for product in response["data"]["search"]["nodes"]:
        price = product["priceRange"]["minVariantPrice"]
        url = product.get("onlineStoreUrl")
        currency = price["currencyCode"]
        if not product["availableForSale"] or not url or (market == "KR" and currency != "KRW"):
            continue
        row = offer(product["title"], url, money(price["amount"], currency), None,
                    "seller_check_required",
                    kr_direct_shipping="not_applicable" if market == "KR" else "unverified")
        row.update(market=market, seller=seller, storefront_host=host, product_id=product.get("id"),
                   price_source="seller_catalog",
                   price_basis="min_variant_price", checked_at=checked_at)
        if market == "CN" and mainland_dispatch(product.get("options", [])):
            row.update(dispatch_country="CN", dispatch_source="product_shipping_option")
        rows.append(row)
    languages = {lang["isoCode"] for lang in response["data"]["localization"]["availableLanguages"]}
    return rows, languages


def title_matches(title: str, keyword: str) -> bool:
    title = unicodedata.normalize("NFKC", title).casefold()
    terms = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", keyword).casefold())
    return bool(terms) and all(term in title for term in terms)


NIKE_STYLE = re.compile(r"\b[A-Z0-9]{2}\d{4}-\d{3}\b", re.I)


def _extract_danawa_price(entry: dict, page: str, link: str) -> dict | None:
    target = entry.get("item") if isinstance(entry.get("item"), dict) else entry
    offers = target.get("offers")
    if isinstance(offers, list) and offers:
        offers = offers[0]
    if isinstance(offers, dict):
        raw = offers.get("lowPrice") or offers.get("price")
        currency = str(offers.get("priceCurrency") or "KRW").upper()
        if raw is not None:
            cleaned = str(raw).replace(",", "").strip()
            if re.fullmatch(r"\d+(?:\.\d+)?", cleaned) and float(cleaned) > 0:
                return money(cleaned, currency)
    pcode = re.search(r"[?&]pcode=(\d+)", link)
    if pcode:
        code = pcode[1]
        html_price = re.search(
            rf'id=["\']min_price_{code}["\'][^>]*value=["\']?(\d+)["\']?',
            page,
        )
        if html_price and int(html_price[1]) > 0:
            return money(html_price[1], "KRW")
    return None


def danawa_products(keyword, limit):
    """다나와 검색 페이지가 공개한 상품 목록에서 상세 페이지를 찾는다."""
    url = "https://search.danawa.com/?" + urlencode({"query": keyword})
    with urlopen(url, timeout=12) as response:
        page = response.read().decode("utf-8")
    items = []
    for block in re.findall(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', page, re.S | re.I):
        listing = json.loads(block)
        if not isinstance(listing, dict) or listing.get("@type") != "ItemList":
            continue
        for entry in listing.get("itemListElement", []):
            target = entry.get("item") if isinstance(entry.get("item"), dict) else entry
            title = target.get("name") or entry.get("name", "")
            link = target.get("url") or entry.get("url", "")
            if urlsplit(link).netloc != "prod.danawa.com" or not link.startswith("https://"):
                continue
            if title_matches(title, keyword):
                price = _extract_danawa_price(entry, page, link)
                row = offer(title, link, price, None, "unverified", kr_direct_shipping="not_applicable")
                row.update(market="KR", seller="다나와 가격비교", source="danawa")
                if price is not None:
                    row["price_source"] = "comparison_catalog"
                items.append(row)
        break
    return items[:limit]


SAMSUNG_MARKETS = {
    "US": ("us", "USD"), "GB": ("uk", "GBP"), "DE": ("de", "EUR"), "FR": ("fr", "EUR"),
    "ES": ("es", "EUR"), "IT": ("it", "EUR"), "AU": ("au", "AUD"), "TW": ("tw", "TWD"),
    "JP": ("jp", "JPY"), "CN": ("cn", "CNY"), "KR": ("sec", "KRW"),
}


def samsung_page(url):
    request = Request(url, headers={"User-Agent": "FCC-catalog/1.0", "Accept": "text/html"})
    with urlopen(request, timeout=12) as response:
        return response.read().decode("utf-8")


def galaxy_terms(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    for alias, term in (("삼성전자", ""), ("삼성", ""), ("samsung", ""), ("갤럭시", "galaxy "),
                        ("울트라", " ultra"), ("플러스", "+"), ("plus", "+")):
        text = text.replace(alias, term)
    return text


def samsung_products(country, keyword, series, limit):
    region, currency = SAMSUNG_MARKETS[country]
    canonical = f"https://www.samsung.com/{region}"
    site = "https://www.samsung.com.cn" if country == "CN" else canonical
    query = galaxy_terms(keyword)
    if series == "s26":
        slugs = ["galaxy-s26-ultra"] if "ultra" in query else ["galaxy-s26", "galaxy-s26-ultra"]
    else:
        catalog = samsung_page(site + "/smartphones/")
        slugs = sorted({slug for slug in re.findall(r'href="/jp/smartphones/(galaxy-[a-z0-9-]+)/buy/"', catalog)
                        if series in slug.split("-")})
    tokens = re.findall(r"[^\W_]+|[+]", query)
    models = {}
    errors = []
    for slug in slugs:
        path = f"/smartphones/{slug}/buy/"
        try:
            page = samsung_page(site + path)
        except SEARCH_ERRORS as exc:
            errors.append(str(exc))
            continue
        for script in re.findall(r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', page, re.S):
            try:
                data = json.loads(script)
            except ValueError:
                continue
            for group in data if isinstance(data, list) else [data]:
                if not isinstance(group, dict):
                    continue
                for product in group.get("hasVariant", [group] if group.get("@type") == "Product" else []):
                    listing = product.get("offers") or {}
                    title = product.get("name", "")
                    compact = re.sub(r"\s+", "", galaxy_terms(title))
                    if not all(token in compact for token in tokens):
                        continue
                    link = listing.get("url") or product.get("@id", "")
                    if link.startswith(canonical + path):
                        link = site + link[len(canonical):]
                    if not link.startswith(site + path):
                        continue
                    amount = str(listing.get("price", ""))
                    price = (money(amount, currency) if listing.get("priceCurrency") == currency
                             and re.fullmatch(r"\d+(?:\.\d+)?", amount) else None)
                    stock = (listing.get("availability") or "").split("/")[-1]
                    row = offer(title, link, price, None, "seller_check_required",
                                kr_direct_shipping="not_applicable" if country == "KR" else "unverified")
                    row.update(market=country, seller="Samsung", model_code=product.get("sku"),
                               seller_availability=stock)
                    # Compact titles can join the brand to the model number.
                    model = re.search(series + r"(ultra|fe|\+)?", compact)
                    family = model[0] if model else series
                    storage = re.search(r"(\d+)\s*(gb|go|tb|to)\b", title, re.I)
                    size = storage[0].casefold().replace(" ", "") if storage else title
                    variants = models.setdefault(family, {})
                    priority = (stock == "InStock", price is not None)
                    if size not in variants or priority > variants[size][0]:
                        variants[size] = (priority, row)
    if not models and errors:
        raise RuntimeError("; ".join(errors))
    families = [[row for _, row in sorted(variants.values(), key=lambda entry: entry[0], reverse=True)]
                for _, variants in sorted(models.items())]
    return [row for group in zip_longest(*families) for row in group if row][:limit]


def nike_query(keyword):
    term = unicodedata.normalize("NFKC", keyword).casefold()
    term = re.sub(r"\bnike\b", "나이키", term)
    term = re.sub(r"\bair\s*force\s*(?=1)|에어\s*포스\s*(?=1)", "에어 포스 ", term)
    term = re.sub(r"\b(?:shoes?|sneakers?)\b|운동화", "신발", term)
    if re.search(r"나이키|에어 포스|신발", term) or NIKE_STYLE.search(term):
        return term


def nike_page_props(url):
    request = Request(url, headers={"User-Agent": "FCC-catalog/1.0"})
    with urlopen(request, timeout=8) as response:
        page = response.read().decode("utf-8")
    data = re.search(r"""<script\b[^>]*\bid=["']__NEXT_DATA__["'][^>]*>(.*?)</script>""", page, re.S)
    if not data:
        raise ValueError("나이키 코리아 상품 정보를 읽을 수 없습니다.")
    return json.loads(data[1])["props"]["pageProps"]


def nike_korea(keyword, limit):
    url = "https://www.nike.com/kr/w?" + urlencode({"q": keyword})
    wall = nike_page_props(url)["initialState"]["Wall"]
    groups = [group["products"] for group in wall["productGroupings"] if group.get("products")]
    codes = {code.upper() for code in NIKE_STYLE.findall(keyword)}
    checked_at = datetime.now(timezone.utc).isoformat()
    rows = []
    seen = set()
    # Show different models before additional colours of the same model.
    for variants in zip_longest(*groups):
        for product in filter(None, variants):
            code = product["productCode"]
            if code in seen or (codes and code not in codes):
                continue
            name = product["copy"]["title"]
            category = product["copy"]["subTitle"]
            color = product.get("displayColors", {}).get("colorDescription", "")
            labels = [name, category, code, color, "나이키"]
            if product.get("productType") == "FOOTWEAR":
                labels.append("신발")
            price = product["prices"]
            link = product["pdpUrl"]["url"]
            if not (title_matches(" ".join(labels), keyword) and link.startswith("https://www.nike.com/kr/t/")
                    and price["currency"] == "KRW" and price.get("currentPrice") is not None):
                continue
            seen.add(code)
            row = offer(name, link, money(price["currentPrice"], "KRW"), None,
                        "seller_check_required", kr_direct_shipping="not_applicable")
            row.update(market="KR", seller="나이키 코리아", model_code=code, color=color,
                       category=category, price_source="seller_catalog", price_basis="listed_price",
                       checked_at=checked_at)
            rows.append(row)
            if len(rows) == limit:
                return rows
    return rows


_TRANSLATION_CACHE = ThreadSafeTTLCache(maxsize=512, ttl=86400.0) if ThreadSafeTTLCache is not None else {}


def translate_keyword(keyword, language):
    if len(keyword.encode("utf-8")) > 500:
        raise ValueError("번역할 검색어가 500바이트를 넘습니다.")
    target = language.replace("_", "-").lower()
    if lookup_glossary_translation is not None:
        offline = lookup_glossary_translation(keyword, target)
        if offline:
            return offline
    cache_key = (keyword, target)
    if cache_key in _TRANSLATION_CACHE:
        cached = _TRANSLATION_CACHE.get(cache_key)
        if cached is not None:
            return cached
    response = request_json("https://api.mymemory.translated.net/get",
                            query={"q": keyword, "langpair": "ko|" + target})
    if str(response.get("responseStatus")) != "200" or response.get("quotaFinished"):
        raise RuntimeError(f"MyMemory 번역 실패 (상태 {response.get('responseStatus')})")
    translated = unescape(response["responseData"]["translatedText"]).strip()
    if not translated:
        raise ValueError("번역된 검색어가 비어 있습니다.")
    # Keep Latin brand names and model codes if the translator drops or rewrites them.
    identifiers = re.findall(r"[A-Za-z0-9]+(?:[-./+][A-Za-z0-9]+)*", keyword)
    for token in identifiers:
        if token.casefold() not in translated.casefold():
            translated += " " + token
    if ThreadSafeTTLCache is not None and isinstance(_TRANSLATION_CACHE, ThreadSafeTTLCache):
        _TRANSLATION_CACHE.set(cache_key, translated)
    else:
        if len(_TRANSLATION_CACHE) >= 512:
            _TRANSLATION_CACHE.pop(next(iter(_TRANSLATION_CACHE)))
        _TRANSLATION_CACHE[cache_key] = translated
    return translated


WATCH_DEALERS = {
    "US": ("grandcaliber.com", "Grand Caliber"), "GB": ("trilogyjewellers.com", "Trilogy Jewellers"),
    "DE": ("www.zeitauktion.com", "Zeitauktion"), "AU": ("www.watchvault.com.au", "Watch Vault"),
    "JP": ("timeanagram.com", "Time Anagram"), "FR": ("contretempsparis.com", "Contre-Temps Paris"),
    "IT": ("www.graficaoro.com", "Grafica Oro"),
}
ROLEX_CATALOGS = {
    "CN": "https://www.rolex.cn", "ES": "https://www.rolex.com/es-es",
    "TW": "https://www.rolex.com/zh-hant-tw",
}
ROLEX_NAMES = re.compile(r"롤렉스|로렉스|ロレックス|勞力士|劳力士|\brolex\b", re.I)
WATCH_FAMILIES = {"서브마리너": "Submariner", "데이저스트": "Datejust", "데이토나": "Daytona",
                  "데이데이트": "Day-Date", "익스플로러": "Explorer", "오이스터 퍼페츄얼": "Oyster Perpetual"}
WATCH_QUERY = """
query Watches($q: String!, $n: Int!, $country: CountryCode!) @inContext(country: $country) {
  search(query: $q, first: $n, types: [PRODUCT], unavailableProducts: HIDE) {
    nodes { ... on Product {
      title vendor onlineStoreUrl availableForSale priceRange { minVariantPrice { amount currencyCode } }
    } }
  }
}
"""


def watch_query(text):
    normalized = ROLEX_NAMES.sub(" Rolex ", unicodedata.normalize("NFKC", text))
    for local, english in WATCH_FAMILIES.items():
        normalized = normalized.replace(local, " " + english + " ")
    normalized = re.sub(r"\b(?:손목시계|시계|watch|watches)\b", " ", normalized, flags=re.I)
    return " ".join(normalized.split())


def dealer_watches(country, query, limit):
    host, seller = WATCH_DEALERS[country]
    response = request_json(f"https://{host}/api/2026-10/graphql.json", json_body={
        "query": WATCH_QUERY, "variables": {"q": query, "n": min(limit * 3, 50), "country": country}})
    if response.get("errors") or response.get("extensions", {}).get("context", {}).get("country") != country:
        raise ValueError("판매처의 현지 상품 목록을 확인할 수 없습니다.")
    rows = []
    for product in response["data"]["search"]["nodes"]:
        title = product["title"]
        link = product.get("onlineStoreUrl") or ""
        if not product["availableForSale"] or not link.startswith(f"https://{host}/"):
            continue
        if not title_matches(watch_query(title + " " + product["vendor"]), query):
            continue
        price = product["priceRange"]["minVariantPrice"]
        row = offer(title, link, money(price["amount"], price["currencyCode"]), None, "seller_check_required")
        row.update(market=country, seller=seller, source="watch_dealer", price_basis="min_variant_price",
                   seller_availability="AvailableForSale")
        rows.append(row)
    return rows[:limit]


def rolex_catalog(country, query, limit):
    base = ROLEX_CATALOGS[country]
    snapshot = json.loads(Path(__file__).with_name("rolex_reference_models.json").read_text(encoding="utf-8"))
    rows = []
    for model in snapshot["models"]:
        family, reference = model.split("/")
        title = f"Rolex {family.replace('-', ' ').title()} {reference[1:].upper()}"
        if not title_matches(title, query):
            continue
        row = offer(title, f"{base}/watches/{family}/{reference}", None, None, "seller_check_required")
        row.update(market=country, seller="Rolex", source="official_watch_catalog",
                   model_code=reference[1:].upper(), source_checked_on=snapshot["checked_on"])
        rows.append(row)
    return rows[:limit]


@dataclass(frozen=True)
class SearchQuery:
    market: str
    keyword: str
    limit: int = 5
    postal_code: str | None = None
    include_domestic_comparison: bool = False

    def validate(self) -> None:
        if not self.keyword.strip() or not 1 <= self.limit <= 30:
            raise ValueError("검색어와 1~30 사이의 조회 건수가 필요합니다.")


class MarketProvider(Protocol):
    """Extensible strategy interface for market-specific shipping search."""

    def supports(self, query: SearchQuery) -> bool: ...

    def search(self, query: SearchQuery) -> dict: ...


class SpecialtyCollector(Protocol):
    """Plugin interface for brand/category-specific catalog collectors."""

    def overrides_storefronts(self, keyword: str) -> bool: ...

    def transform_domestic_query(self, keyword: str) -> str: ...

    def filter_domestic_rows(self, keyword: str, rows: list[dict]) -> list[dict]: ...

    def submit(
        self,
        pool: ThreadPoolExecutor,
        markets: dict[str, dict[str, str]],
        keyword: str,
        limit: int,
    ) -> dict[str, Future]: ...


class RolexWatchCollector:
    """Specialty collector for Rolex watch dealers and official reference catalogs."""

    def overrides_storefronts(self, keyword: str) -> bool:
        return bool(ROLEX_NAMES.search(keyword))

    def transform_domestic_query(self, keyword: str) -> str:
        if not self.overrides_storefronts(keyword):
            return keyword
        watch_term = watch_query(keyword)
        domestic_query = ROLEX_NAMES.sub("롤렉스", watch_term)
        for local, english in WATCH_FAMILIES.items():
            domestic_query = re.sub(re.escape(english), local, domestic_query, flags=re.I)
        return domestic_query

    def filter_domestic_rows(self, keyword: str, rows: list[dict]) -> list[dict]:
        if self.overrides_storefronts(keyword) and not re.search("호환|시계줄|스트랩", keyword):
            return [row for row in rows if not re.search("호환|시계줄|스트랩", row["title"])]
        return rows

    def submit(
        self,
        pool: ThreadPoolExecutor,
        markets: dict[str, dict[str, str]],
        keyword: str,
        limit: int,
    ) -> dict[str, Future]:
        if not self.overrides_storefronts(keyword):
            return {}
        watch_term = watch_query(keyword)
        tasks: dict[str, Future] = {}
        for country in markets:
            if country in WATCH_DEALERS:
                source = WATCH_DEALERS[country][1]
                tasks[source] = pool.submit(dealer_watches, country, watch_term, limit)
            elif country in ROLEX_CATALOGS:
                tasks[f"Rolex {country}"] = pool.submit(rolex_catalog, country, watch_term, limit)
        return tasks


class SamsungGalaxyCollector:
    """Specialty collector for Samsung Galaxy regional storefronts."""

    _SERIES_RE = re.compile(r"(?<![a-z0-9])([sa]\d{2})(?!\d)", re.I)

    def overrides_storefronts(self, keyword: str) -> bool:
        return False

    def transform_domestic_query(self, keyword: str) -> str:
        return keyword

    def filter_domestic_rows(self, keyword: str, rows: list[dict]) -> list[dict]:
        return rows

    def submit(
        self,
        pool: ThreadPoolExecutor,
        markets: dict[str, dict[str, str]],
        keyword: str,
        limit: int,
    ) -> dict[str, Future]:
        series = self._SERIES_RE.search(keyword)
        if not series:
            return {}
        code = series[1].lower()
        return {
            f"Samsung {country}": pool.submit(samsung_products, country, keyword, code, limit)
            for country in markets
            if code == "s26" or country == "JP"
        }


class NikeKoreaCollector:
    """Specialty collector for Nike Korea official catalog."""

    def overrides_storefronts(self, keyword: str) -> bool:
        return False

    def transform_domestic_query(self, keyword: str) -> str:
        return keyword

    def filter_domestic_rows(self, keyword: str, rows: list[dict]) -> list[dict]:
        return rows

    def submit(
        self,
        pool: ThreadPoolExecutor,
        markets: dict[str, dict[str, str]],
        keyword: str,
        limit: int,
    ) -> dict[str, Future]:
        if "KR" not in markets:
            return {}
        nike_term = nike_query(keyword)
        if not nike_term:
            return {}
        return {"나이키 코리아": pool.submit(nike_korea, nike_term, limit)}


def _has_env_credentials(*names: str) -> bool:
    return all(bool(os.getenv(name)) for name in names)


def _rakuten_items_with_fallback(keyword: str, limit: int) -> list[dict]:
    rows = rakuten(keyword, limit)
    korean = bool(re.search(r"[가-힣]", keyword))
    if korean:
        rows = [row for row in rows if title_matches(row["title"], keyword)]
        if not rows:
            translated = translate_keyword(keyword, "JA")
            if translated.casefold() != keyword.casefold():
                rows = [
                    row for row in rakuten(translated, limit)
                    if title_matches(row["title"], translated)
                ]
    for row in rows:
        row.setdefault("market", "JP")
        row.setdefault("seller", "Rakuten")
        row.setdefault("source", "rakuten")
    return rows[:limit]


def _aliexpress_combined_rows(keyword: str, limit: int) -> list[dict]:
    payload = aliexpress_search(keyword, limit)
    combined = []
    for row in payload.get("items", []):
        row.setdefault("market", "CN")
        row.setdefault("seller", "AliExpress")
        row.setdefault("source", "aliexpress")
        combined.append(row)
    for row in payload.get("dispatch_unverified_items", []):
        row.setdefault("market", "CN")
        row.setdefault("seller", "AliExpress")
        row.setdefault("source", "aliexpress")
        combined.append(row)
    return combined


class RakutenOpenMarketCollector:
    """Universal open-market collector for Rakuten Japan when API credentials are present."""

    def overrides_storefronts(self, keyword: str) -> bool:
        return False

    def transform_domestic_query(self, keyword: str) -> str:
        return keyword

    def filter_domestic_rows(self, keyword: str, rows: list[dict]) -> list[dict]:
        return rows

    def submit(
        self,
        pool: ThreadPoolExecutor,
        markets: dict[str, dict[str, str]],
        keyword: str,
        limit: int,
    ) -> dict[str, Future]:
        if "JP" not in markets or not _has_env_credentials("RAKUTEN_ACCESS_KEY", "RAKUTEN_APP_ID"):
            return {}
        return {"Rakuten": pool.submit(_rakuten_items_with_fallback, keyword, limit)}


class AliExpressOpenMarketCollector:
    """Universal open-market collector for AliExpress when API credentials are present."""

    def overrides_storefronts(self, keyword: str) -> bool:
        return False

    def transform_domestic_query(self, keyword: str) -> str:
        return keyword

    def filter_domestic_rows(self, keyword: str, rows: list[dict]) -> list[dict]:
        return rows

    def submit(
        self,
        pool: ThreadPoolExecutor,
        markets: dict[str, dict[str, str]],
        keyword: str,
        limit: int,
    ) -> dict[str, Future]:
        if "CN" not in markets or not _has_env_credentials("ALIEXPRESS_APP_KEY", "ALIEXPRESS_APP_SECRET"):
            return {}
        return {"AliExpress": pool.submit(_aliexpress_combined_rows, keyword, limit)}


DEFAULT_SPECIALTY_COLLECTORS: tuple[SpecialtyCollector, ...] = (
    RolexWatchCollector(),
    SamsungGalaxyCollector(),
    NikeKoreaCollector(),
    RakutenOpenMarketCollector(),
    AliExpressOpenMarketCollector(),
)


class StorefrontMarketProvider:
    """Aggregates general storefronts, pluggable specialty collectors, and domestic fallback."""

    def __init__(self, collectors: Sequence[SpecialtyCollector] | None = None):
        self._collectors = tuple(DEFAULT_SPECIALTY_COLLECTORS if collectors is None else collectors)

    def supports(self, query: SearchQuery) -> bool:
        return query.market in ("ALL", "OVERSEAS") or query.market in STOREFRONTS

    @staticmethod
    def _resolve_markets(market: str) -> dict[str, dict[str, str]]:
        if market == "OVERSEAS":
            return {country: stores for country, stores in STOREFRONTS.items() if country != "KR"}
        return STOREFRONTS if market == "ALL" else {market: STOREFRONTS[market]}

    def _collect_domestic_fallback(
        self,
        keyword: str,
        limit: int,
        skip_storefronts: bool,
        batches: dict,
        errors: dict,
    ) -> None:
        try:
            domestic_query = keyword
            for collector in self._collectors:
                domestic_query = collector.transform_domestic_query(domestic_query)
            rows = danawa_products(domestic_query, 30 if skip_storefronts else limit)
            for collector in self._collectors:
                rows = collector.filter_domestic_rows(keyword, rows)
            batches["다나와"] = rows[:limit]
        except SEARCH_ERRORS as exc:
            errors["다나와"] = str(exc)

    def search(self, query: SearchQuery) -> dict:
        market, keyword, limit = query.market, query.keyword, query.limit
        markets = self._resolve_markets(market)
        skip_storefronts = any(c.overrides_storefronts(keyword) for c in self._collectors)
        stores = (
            []
            if skip_storefronts
            else [(country, host, seller) for country, shops in markets.items() for host, seller in shops.items()]
        )
        batches: dict = {}
        errors: dict = {}
        retry: dict = {}
        translations: dict = {}
        korean = bool(re.search(r"[가-힣]", keyword))
        with ThreadPoolExecutor(max_workers=6) as pool:
            specialty_futures: list[tuple[str, Future]] = []
            for collector in self._collectors:
                for source, future in collector.submit(pool, markets, keyword, limit).items():
                    specialty_futures.append((source, future))

            first = {seller: pool.submit(storefront_page, host, seller, keyword, limit, country)
                     for country, host, seller in stores}
            for country, host, seller in stores:
                try:
                    rows, languages = first[seller].result()
                except SEARCH_ERRORS as exc:
                    errors[seller] = str(exc)
                    continue
                if korean or country == "KR":
                    rows = [row for row in rows if title_matches(row["title"], keyword)]
                batches[seller] = rows
                if rows or not korean or country == "KR":
                    continue
                preferred = MARKET_LANGUAGE.get(country, "EN")
                language = preferred if preferred in languages else "EN"
                if language in languages:
                    retry[seller] = (country, host, language)
                    if language not in translations:
                        translations[language] = pool.submit(translate_keyword, keyword, language)

            retries = {}
            queries = {}
            for seller, (country, host, language) in retry.items():
                try:
                    translated = translations[language].result()
                except SEARCH_ERRORS as exc:
                    errors[seller] = f"검색어 번역 실패 ({language}) {exc}"
                    continue
                if translated.casefold() == keyword.casefold():
                    continue
                queries[seller] = {"language": language, "keyword": translated}
                retries[seller] = pool.submit(storefront_page, host, seller, translated, limit, country, language)
            for seller, future in retries.items():
                try:
                    rows, _ = future.result()
                    batches[seller] = [row for row in rows if title_matches(row["title"], queries[seller]["keyword"])]
                except SEARCH_ERRORS as exc:
                    errors[seller] = str(exc)

            for source, future in specialty_futures:
                try:
                    batches[source] = future.result()
                except SEARCH_ERRORS as exc:
                    errors[source] = str(exc)

        need_domestic = "KR" in markets and (
            query.include_domestic_comparison
            or not any(
                row.get("market") == "KR"
                for name, batch in batches.items()
                if name != "Samsung KR"
                for row in batch
            )
        )
        if need_domestic:
            self._collect_domestic_fallback(keyword, limit, skip_storefronts, batches, errors)

        items = [row for group in zip_longest(*batches.values()) for row in group if row is not None]
        result = {"market": market, "destination_country": "KR", "errors": errors, "translated_queries": queries}
        if market in ("AU", "TW") and not skip_storefronts:
            result["mvp_payment_scope"] = "fiat_only"
        if market == "KR":
            terms = keyword.casefold().split()
            items.sort(key=lambda row: sum(term not in row["title"].casefold() for term in terms))
            encoded = urlencode({"query": keyword})
            result["browser_search"] = {
                "danawa": "https://search.danawa.com/dsearch.php?" + encoded,
                "naver": "https://search.naver.com/search.naver?" + encoded,
            }
        selected = items[:limit]
        if market in ("ALL", "OVERSEAS", "CN"):
            result["dispatch_unverified_items"] = [row for row in selected
                                                   if row["market"] == "CN" and row["dispatch_country"] is None]
            selected = [row for row in selected if row["market"] != "CN" or row["dispatch_country"] is not None]
        result["items"] = selected
        return result


class EbayMarketProvider:
    """eBay browse search provider with Korean keyword translation fallback."""

    def supports(self, query: SearchQuery) -> bool:
        return query.market in EBAY_COUNTRIES and query.postal_code is not None

    def search(self, query: SearchQuery) -> dict:
        market, keyword, limit, postal_code = query.market, query.keyword, query.limit, query.postal_code
        if not re.fullmatch(r"[0-9]{5}", postal_code or ""):
            raise ValueError("eBay 조회에는 한국 우편번호 5자리가 필요합니다.")
        result = {"market": market, "destination_country": "KR", "items": []}
        term = keyword
        try:
            result["items"] = ebay(market, term, limit, postal_code)
        except SEARCH_ERRORS as exc:
            result["errors"] = {"eBay": str(exc)}
        korean = bool(re.search(r"[가-힣]", keyword))
        if korean and result["items"]:
            result["items"] = [row for row in result["items"] if title_matches(row["title"], keyword)]
        if korean and not result["items"]:
            try:
                term = translate_keyword(keyword, MARKET_LANGUAGE.get(market, "EN"))
                if term.casefold() != keyword.casefold():
                    lang_code = MARKET_LANGUAGE.get(market, "EN")
                    result["translated_queries"] = {"eBay": {"language": lang_code, "keyword": term}}
                    if not result.get("errors"):
                        rows = ebay(market, term, limit, postal_code)
                        result["items"] = [row for row in rows if title_matches(row["title"], term)]
            except SEARCH_ERRORS as exc:
                result.setdefault("errors", {})["eBay 재검색"] = str(exc)
        ebay_url = f"https://www.{EBAY_DOMAINS[market]}/sch/i.html?" + urlencode({"_nkw": term})
        result["browser_search"] = {"ebay": ebay_url}
        return result


class RakutenMarketProvider:
    """Direct universal search provider for Rakuten Ichiba (JP -> KR)."""

    def supports(self, query: SearchQuery) -> bool:
        return query.market == "RAKUTEN"

    def search(self, query: SearchQuery) -> dict:
        keyword, limit = query.keyword, query.limit
        errors: dict[str, str] = {}
        items: list[dict] = []
        try:
            items = _rakuten_items_with_fallback(keyword, limit)
        except SEARCH_ERRORS as exc:
            errors["Rakuten"] = str(exc)
        return {
            "market": "RAKUTEN",
            "destination_country": "KR",
            "items": items,
            "errors": errors,
            "browser_search": {
                "rakuten": "https://search.rakuten.co.jp/search/mall/" + quote(keyword) + "/",
            },
        }


class AliExpressMarketProvider:
    """Direct universal search provider for AliExpress (CN -> KR)."""

    def supports(self, query: SearchQuery) -> bool:
        return query.market == "ALIEXPRESS"

    def search(self, query: SearchQuery) -> dict:
        keyword, limit = query.keyword, query.limit
        try:
            payload = aliexpress_search(keyword, limit)
        except SEARCH_ERRORS as exc:
            payload = {
                "market": "ALIEXPRESS",
                "destination_country": "KR",
                "items": [],
                "dispatch_unverified_items": [],
                "errors": {"AliExpress": str(exc)},
            }
        else:
            payload["market"] = "ALIEXPRESS"
            for group in (payload.get("items", []), payload.get("dispatch_unverified_items", [])):
                for row in group:
                    row.setdefault("market", "CN")
                    row.setdefault("seller", "AliExpress")
                    row.setdefault("source", "aliexpress")
        payload["browser_search"] = {
            "aliexpress": "https://ko.aliexpress.com/wholesale?" + urlencode({"SearchText": keyword}),
        }
        return payload


class NaverWebMarketProvider:
    """Direct universal web product discovery provider using NAVER Search API."""

    _TAG_RE = re.compile(r"<[^>]+>")

    def supports(self, query: SearchQuery) -> bool:
        return query.market == "NAVER"

    def search(self, query: SearchQuery) -> dict:
        keyword, limit = query.keyword, query.limit
        errors: dict[str, str] = {}
        items: list[dict] = []
        try:
            raw = naver_web_search(keyword, limit)
            for entry in raw.get("results", []):
                clean_title = unescape(self._TAG_RE.sub("", entry.get("title", ""))).strip()
                link = entry.get("link", "")
                if not clean_title or not link.startswith("https://"):
                    continue
                row = offer(clean_title, link, None, None, "unverified", kr_direct_shipping="not_applicable")
                row.update(market="KR", seller=urlsplit(link).hostname or "NAVER", source="naver_web")
                items.append(row)
        except SEARCH_ERRORS as exc:
            errors["NAVER"] = str(exc)
        encoded = urlencode({"query": keyword})
        return {
            "market": "NAVER",
            "destination_country": "KR",
            "items": items[:limit],
            "errors": errors,
            "browser_search": {
                "naver": "https://search.naver.com/search.naver?" + encoded,
                "danawa": "https://search.danawa.com/dsearch.php?" + encoded,
            },
        }


class StablecoinMarketProvider:
    """스테이블코인 결제 지원 판매처(Coinbase Shop·JPYC EC·KStore·일본직판) 통합 병렬 검색 프로바이더."""

    def supports(self, query: SearchQuery) -> bool:
        return query.market == "STABLECOIN"

    def search(self, query: SearchQuery) -> dict:
        import stablecoin_shops as sc

        keyword, limit = query.keyword, query.limit
        errors: dict[str, str] = {}
        batches: dict[str, list[dict]] = {}
        shops = (
            ("Coinbase Shop (USDC)", sc.coinbase_shop),
            ("JPYC EC (JPYC)", sc.jpyc_ec),
            ("KStore (EURC·배대지)", sc.kstore),
            ("일본직판 (JPYC·배대지)", sc.nihon_chokuhan),
        )
        with ThreadPoolExecutor(max_workers=len(shops)) as pool:
            futures = {name: pool.submit(fn, keyword, limit) for name, fn in shops}
            for name, fut in futures.items():
                try:
                    batches[name] = fut.result()
                except SEARCH_ERRORS as exc:
                    errors[name] = str(exc)
        items = [row for group in zip_longest(*batches.values()) for row in group if row is not None]
        return {
            "market": "STABLECOIN",
            "destination_country": "KR",
            "items": items[:limit],
            "errors": errors,
            "browser_search": {
                "cryptorefills_flights": "https://www.cryptorefills.com/en/flights",
                "cryptorefills_stays": "https://www.cryptorefills.com/en/stays",
            },
        }


class MarketRouter:
    """Routes shipping search queries to the first matching MarketProvider."""

    def __init__(self, providers: tuple[MarketProvider, ...] | None = None):
        self._providers = providers if providers is not None else (
            EbayMarketProvider(),
            RakutenMarketProvider(),
            AliExpressMarketProvider(),
            NaverWebMarketProvider(),
            StablecoinMarketProvider(),
            StorefrontMarketProvider(),
        )

    def search(self, query: SearchQuery) -> dict:
        query.validate()
        for provider in self._providers:
            if provider.supports(query):
                return provider.search(query)
        raise ValueError(f"지원하지 않는 시장 {query.market}")


def storefront_search(market, keyword, limit):
    return StorefrontMarketProvider().search(SearchQuery(market, keyword, limit))


def naver_web_search(keyword, limit):
    if not keyword.strip() or not 1 <= limit <= 30:
        raise ValueError("검색어와 1~30 사이의 조회 건수가 필요합니다.")
    response = request_json(
        "https://naverapihub.apigw.ntruss.com/search/v1/webkr",
        query={"query": keyword, "display": limit},
        headers={"X-NCP-APIGW-API-KEY-ID": credential("NAVER_HUB_CLIENT_ID"),
                 "X-NCP-APIGW-API-KEY": credential("NAVER_HUB_CLIENT_SECRET")},
    )
    return {"source": "NAVER 웹문서 검색", "results": response["items"]}


def confirmed_offer(title, url, price, shipping):
    if not title.strip():
        raise ValueError("선택한 상품명을 입력하세요.")
    link = urlsplit(url)
    if link.scheme != "https" or not link.hostname or link.username is not None or link.password is not None:
        raise ValueError("판매처의 HTTPS 상품 주소를 입력하세요.")
    if price < 0 or (shipping is not None and shipping < 0):
        raise ValueError("원화 금액은 0 이상이어야 합니다.")
    row = offer(title, url, money(price, "KRW"), money(shipping, "KRW"), "seller_check_required")
    row.update(seller=link.hostname, price_source="buyer_confirmed",
               checked_at=datetime.now(timezone.utc).isoformat())
    return {"market": "KR", "destination_country": "KR", "items": [row]}


def rakuten(keyword, limit):
    headers = {"accessKey": credential("RAKUTEN_ACCESS_KEY")}
    if origin := os.getenv("RAKUTEN_ORIGIN"):
        headers["Origin"] = origin
        headers["Referer"] = origin.rstrip("/") + "/"
    result = request_json(
        "https://openapi.rakuten.co.jp/ichibams/api/IchibaItem/Search/20260701",
        query={"applicationId": credential("RAKUTEN_APP_ID"), "keyword": keyword,
               "hits": limit, "format": "json", "formatVersion": 2,
               "shipOverseasFlag": 1, "shipOverseasArea": "KR"},
        headers=headers,
    )
    items = result["items"] if "items" in result else result["Items"]
    return [offer(item["itemName"], item["itemUrl"], money(item["itemPrice"], "JPY"),
                  None, "destination_filter") for item in items]


def ebay_money(amount):
    original = money(amount.get("convertedFromValue"), amount.get("convertedFromCurrency"))
    return original or money(amount.get("value"), amount.get("currency"))


def ebay(country, keyword, limit, postal_code):
    try:
        credentials = credential("EBAY_CLIENT_ID") + ":" + credential("EBAY_CLIENT_SECRET")
    except ValueError as exc:
        msg = (
            "FCC에서 eBay API 키를 읽을 수 없습니다. "
            "앱 안에서 조회하려면 운영용 EBAY_CLIENT_ID와 EBAY_CLIENT_SECRET을 설정하세요."
        )
        raise RuntimeError(msg) from exc
    basic = base64.b64encode(credentials.encode()).decode()
    token = request_json(
        "https://api.ebay.com/identity/v1/oauth2/token",
        form={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"},
        headers={"Authorization": "Basic " + basic},
    )["access_token"]
    location = quote(f"country=KR,zip={postal_code}", safe="")
    filters = f"itemLocationCountry:{country},deliveryCountry:KR,deliveryPostalCode:{postal_code}"
    result = request_json(
        "https://api.ebay.com/buy/browse/v1/item_summary/search",
        query={"q": keyword, "limit": limit, "filter": filters},
        headers={"Authorization": "Bearer " + token, "X-EBAY-C-MARKETPLACE-ID": f"EBAY_{country}",
                 "X-EBAY-C-ENDUSERCTX": "contextualLocation=" + location},
    )
    if result.get("warnings"):
        codes = [str(w.get("errorId")) for w in result["warnings"]]
        raise RuntimeError("eBay 조회 조건 확인 필요 (" + ", ".join(codes) + ")")
    offers = []
    for item in result.get("itemSummaries", []):
        if item.get("itemLocation", {}).get("country") != country:
            continue
        options = item.get("shippingOptions") or []
        cost = next((s["shippingCost"] for s in options if s.get("shippingCost")), {})
        price = item["price"]
        row = offer(item["title"], item["itemWebUrl"], ebay_money(price),
                    ebay_money(cost), "destination_filter", country)
        row.update(market=country, seller="eBay")
        offers.append(row)
    return offers


def aliexpress_call(method, **params):
    params.update(method=method, app_key=credential("ALIEXPRESS_APP_KEY"), v="2.0",
                  format="json", sign_method="sha256", simplify="true", timestamp=time_ns() // 1_000_000)
    # TOP includes the method as a sorted parameter, without a path prefix.
    payload = "".join(key + str(params[key]) for key in sorted(params))
    secret = credential("ALIEXPRESS_APP_SECRET").encode()
    params["sign"] = hmac.new(secret, payload.encode(), "sha256").hexdigest().upper()
    response = request_json("https://api-sg.aliexpress.com/sync", query={"method": method}, form=params)
    if "error_response" in response or str(response.get("code", "0")) != "0":
        error = response.get("error_response") or response
        raise RuntimeError(f"AliExpress {method}: {error.get('sub_code') or error.get('code')}")
    body = response.get(method.replace(".", "_") + "_response", response)
    result = body["resp_result"]
    if str(result["resp_code"]) != "200":
        raise RuntimeError(f"AliExpress {method}: {result['resp_code']}")
    return result.get("result") or {}


def aliexpress_search(keyword, limit):
    destination = {"ship_to_country": "KR", "target_language": "KO", "target_currency": "KRW"}
    result = aliexpress_call("aliexpress.affiliate.product.query", keywords=keyword,
                             page_no=1, page_size=limit, **destination)
    offers = []
    pending = []
    errors = {}
    products = result.get("products") or []
    if isinstance(products, dict):
        products = products.get("product") or []
    for item in products[:limit]:
        price = money(item.get("target_sale_price"), item.get("target_sale_price_currency"))
        row = offer(item["product_title"], item["product_detail_url"], price, None, "destination_filter")
        required = ("product_id", "sku_id", "tax_rate", "target_sale_price")
        if any(item.get(key) in (None, "") for key in required) or not price or price["currency"] != "KRW":
            pending.append(row)
            continue
        try:
            route = aliexpress_call("aliexpress.affiliate.product.shipping.get",
                                    **{key: item[key] for key in required}, **destination)
        except (RuntimeError, URLError, TimeoutError, ValueError, KeyError) as exc:
            errors[str(item["product_id"])] = str(exc)
            pending.append(row)
            continue
        origin = (route.get("ship_from_country") or "").strip().upper()
        if not origin:
            pending.append(row)
        elif origin == "CN":
            row.update(dispatch_country=origin,
                       shipping=money(route.get("shipping_fee"), destination["target_currency"]))
            if row["shipping"] is not None:
                row["shipping_status"] = "freight_quote"
            offers.append(row)
    return {"market": "CN", "destination_country": "KR", "items": offers,
            "dispatch_unverified_items": pending, "shipping_errors": errors}


def aliexpress(keyword, limit):
    """중국 출고가 확인된 한국 배송 후보를 반환한다."""
    return aliexpress_search(keyword, limit)["items"]


def search(market, keyword, limit=5, postal_code=None):
    """선택한 판매처의 첫 검색 페이지에서 한국 배송 후보를 조회한다."""
    return MarketRouter().search(SearchQuery(market, keyword, limit, postal_code))


async def search_storefronts_async(market: str, keyword: str, limit: int = 5, *, transport=None) -> dict:
    """httpx.AsyncClient + tenacity 연결 풀로 다국가 공개 Shopify 판매처를 비동기 병렬 조회한다."""
    import sys

    repo_root = str(Path(__file__).resolve().parent.parent)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)

    from fcc_commerce.async_collectors import AsyncCommerceCollector, StorefrontTarget

    SearchQuery(market, keyword, limit).validate()
    if market == "ALL":
        markets = STOREFRONTS
    elif market == "OVERSEAS":
        markets = {c: s for c, s in STOREFRONTS.items() if c != "KR"}
    elif market in STOREFRONTS:
        markets = {market: STOREFRONTS[market]}
    else:
        raise ValueError(f"비동기 스토어프론트 조회를 지원하지 않는 시장입니다: {market}")

    targets = [
        StorefrontTarget(market=country, host=host, seller=seller, language="KO")
        for country, shops in markets.items()
        for host, seller in shops.items()
    ]
    collector = AsyncCommerceCollector(transport=transport)
    batch = await collector.fetch_shopify_storefronts(targets, keyword, limit=limit)
    matched = [row for row in batch.items if title_matches(row["title"], keyword)]
    selected = matched[:limit]
    result = {
        "market": market,
        "destination_country": "KR",
        "items": selected,
        "errors": batch.errors,
        "mode": "async_httpx",
    }
    if market in ("ALL", "OVERSEAS", "CN"):
        result["dispatch_unverified_items"] = [
            row for row in selected if row["market"] == "CN" and row["dispatch_country"] is None
        ]
        result["items"] = [
            row for row in selected if row["market"] != "CN" or row["dispatch_country"] is not None
        ]
    return result


CLI_MARKETS = tuple(dict.fromkeys((
    "ALL", "OVERSEAS", "STABLECOIN", "RAKUTEN", "ALIEXPRESS", "NAVER", *STOREFRONTS, *EBAY_COUNTRIES,
)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("market", choices=CLI_MARKETS)
    parser.add_argument("keyword")
    parser.add_argument("--postal-code", help="한국 수령지 우편번호 (eBay 필수)")
    parser.add_argument("--limit", type=int, default=5)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--naver-web", action="store_true", help="네이버 웹문서 검색 결과 보기 (KR)")
    modes.add_argument("--selected-url", help="직접 확인한 판매처 상품 링크 (KR)")
    parser.add_argument("--confirmed-price-krw", type=int, help="선택한 상품의 확인 가격(원)")
    parser.add_argument("--shipping-krw", type=int, help="확인한 배송비(원)")
    args = parser.parse_args()
    if (args.naver_web or args.selected_url is not None) and args.market != "KR":
        parser.error("웹검색과 선택 상품 입력은 KR에서 사용할 수 있습니다.")
    if (args.selected_url is not None) != (args.confirmed_price_krw is not None):
        parser.error("--selected-url과 --confirmed-price-krw를 함께 입력하세요.")
    if args.shipping_krw is not None and args.selected_url is None:
        parser.error("--shipping-krw에는 --selected-url이 필요합니다.")
    try:
        if args.naver_web:
            result = naver_web_search(args.keyword, args.limit)
        elif args.selected_url is not None:
            result = confirmed_offer(args.keyword, args.selected_url, args.confirmed_price_krw, args.shipping_krw)
        else:
            result = search(args.market, args.keyword, args.limit, args.postal_code)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, KeyError, RuntimeError, URLError, TimeoutError) as error:
        parser.exit(1, f"조회 실패: {error}\n")
