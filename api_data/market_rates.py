"""법정통화 한 단위와 스테이블코인 한 개의 원화 참고 가격을 조회한다."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

try:
    from http_client import ThreadSafeTTLCache
except ImportError:
    ThreadSafeTTLCache = None  # type: ignore[assignment]

KST = timezone(timedelta(hours=9))
# ECOS 731Y001 항목 코드와 고시 단위. 원/위안 매매기준율은 서울 역외시장 기준이다.
ECOS_ITEMS = {
    "CNH": ("0000053", 1),
    "JPY": ("0000002", 100),
    "EUR": ("0000003", 1),
    "USD": ("0000001", 1),
    "GBP": ("0000012", 1),
    "AUD": ("0000017", 1),
    "TWD": ("0000031", 1),
}
CURRENCY_ALIASES = {"CNY": "CNH"}
TOKENS = {"JPYC": "JPY", "EURC": "EUR", "USDC": "USD", "USDT": "USD"}
_RATES_CACHE = ThreadSafeTTLCache(maxsize=4, ttl=600.0) if ThreadSafeTTLCache is not None else None


def fetch(url):
    request = Request(url, headers={"Accept": "application/json"})
    with urlopen(request, timeout=15) as response:
        return json.load(response, parse_float=Decimal)


def positive_price(value):
    if not isinstance(value, (Decimal, int, str)) or isinstance(value, bool):
        return None
    try:
        price = Decimal(value)
    except InvalidOperation:
        return None
    return price if price.is_finite() and price > 0 else None


def fiat_rates(currencies=ECOS_ITEMS):
    key = quote(os.environ.get("ECOS_API_KEY") or "sample", safe="")
    today = datetime.now(KST).date()
    start = today - timedelta(days=9)
    period = f"{start:%Y%m%d}/{today:%Y%m%d}"
    base = f"https://ecos.bok.or.kr/api/StatisticSearch/{key}/json/kr/1/10/731Y001/D/{period}"
    rates = {code: {"krw_per_unit": None, "rate_date": None} for code in currencies}

    def _fetch_one(code: str):
        item, units = ECOS_ITEMS[code]
        data = fetch(f"{base}/{item}")
        result = data.get("RESULT", {})
        if result.get("CODE") == "INFO-200":
            return code, {"krw_per_unit": None, "rate_date": None}
        if "StatisticSearch" not in data:
            raise ValueError("한국은행 ECOS 조회 실패 (" + str(result.get("CODE", "응답 형식 오류")) + ")")
        for row in sorted(data["StatisticSearch"]["row"], key=lambda r: r["TIME"], reverse=True):
            price = positive_price(row.get("DATA_VALUE"))
            if row.get("ITEM_CODE1") == item and price is not None:
                date = datetime.strptime(row["TIME"], "%Y%m%d").date()
                return code, {"krw_per_unit": format(price / units, "f"), "rate_date": date.isoformat()}
        return code, {"krw_per_unit": None, "rate_date": None}

    with ThreadPoolExecutor(max_workers=min(7, max(1, len(rates)))) as pool:
        for code, entry in pool.map(_fetch_one, list(rates)):
            rates[code] = entry
    return rates


def frankfurter_fiat_rates(currencies=ECOS_ITEMS):
    """DATA_SOURCES.md에 명시된 무료 Frankfurter 공개 API로 KRW 환율을 조회한다 (ECOS 장애 폴백)."""
    codes = [code for code in currencies if code != "KRW"]
    # Frankfurter uses CNY instead of CNH
    query_symbols = sorted({"CNY" if code == "CNH" else code for code in codes})
    url = "https://api.frankfurter.dev/v1/latest?base=KRW&symbols=" + ",".join(query_symbols)
    data = fetch(url)
    raw_rates = data.get("rates")
    rate_date = data.get("date")
    if not isinstance(raw_rates, dict) or not raw_rates:
        raise ValueError("Frankfurter 환율 응답을 읽을 수 없습니다.")
    rates = {code: {"krw_per_unit": None, "rate_date": None} for code in currencies}
    for code in codes:
        lookup_code = "CNY" if code == "CNH" else code
        per_krw = positive_price(raw_rates.get(lookup_code))
        if per_krw is not None:
            krw_val = (Decimal("1") / per_krw).quantize(Decimal("0.0001"))
            rates[code] = {
                "krw_per_unit": format(krw_val, "f"),
                "rate_date": rate_date,
                "source": "Frankfurter",
            }
    return rates


def stablecoin_prices():
    rows = fetch("https://api.upbit.com/v1/ticker/all?quote_currencies=KRW")
    if not isinstance(rows, list) or not rows:
        raise ValueError("업비트 원화 마켓 현재가 목록을 읽을 수 없습니다.")
    quotes = {symbol: {"peg_currency": peg, "krw_per_unit": None, "updated_at": None}
              for symbol, peg in TOKENS.items()}
    for row in rows:
        currency, _, symbol = row["market"].partition("-")
        if currency != "KRW" or symbol not in quotes:
            continue
        price = positive_price(row.get("trade_price"))
        timestamp = row.get("trade_timestamp")
        if price is not None and isinstance(timestamp, int) and timestamp > 0:
            quotes[symbol]["krw_per_unit"] = format(price, "f")
            quotes[symbol]["updated_at"] = datetime.fromtimestamp(timestamp / 1000, timezone.utc).isoformat()
    return quotes


def get_market_rates(*, use_cache: bool = False):
    if use_cache and _RATES_CACHE is not None:
        cached = _RATES_CACHE.get("latest")
        if cached is not None:
            return cached
    result = {"quote_currency": "KRW", "sources": {"fiat": "한국은행 ECOS", "stablecoins": "업비트 KRW"}, "errors": {}}
    try:
        result["fiat"] = fiat_rates()
    except (URLError, OSError, ValueError, KeyError) as ecos_exc:
        try:
            result["fiat"] = frankfurter_fiat_rates()
            result["sources"]["fiat"] = "Frankfurter (ECOS 폴백)"
        except (URLError, OSError, ValueError, KeyError) as ff_exc:
            result["fiat"] = None
            result["errors"]["fiat"] = f"ECOS: {ecos_exc} / Frankfurter: {ff_exc}"

    try:
        result["stablecoins"] = stablecoin_prices()
    except (URLError, OSError, ValueError, KeyError) as exc:
        result["stablecoins"] = None
        result["errors"]["stablecoins"] = str(exc)

    if use_cache and _RATES_CACHE is not None and not result["errors"]:
        _RATES_CACHE.set("latest", result)
    return result


def krw_per_unit(currency: str, rates_payload: dict | None) -> str | None:
    """Return the KRW value of one unit of `currency` (fiat or stablecoin) as a plain decimal string."""
    if not isinstance(rates_payload, dict):
        return None
    code = CURRENCY_ALIASES.get(str(currency).strip().upper(), str(currency).strip().upper())
    for group in ("fiat", "stablecoins"):
        entry = (rates_payload.get(group) or {}).get(code)
        rate = positive_price(entry.get("krw_per_unit")) if isinstance(entry, dict) else None
        if rate is not None:
            return format(rate, "f")
    return None


def convert_to_krw(price: dict | None, rates_payload: dict | None) -> str | None:
    """Convert a standard {'amount', 'currency'} price dict into a formatted KRW string."""
    if not isinstance(price, dict) or not isinstance(rates_payload, dict):
        return None
    amount = positive_price(price.get("amount"))
    raw_currency = str(price.get("currency") or "").strip().upper()
    if amount is None or not raw_currency:
        return None
    if raw_currency == "KRW":
        return format(amount.quantize(Decimal("1")), "f")

    currency = CURRENCY_ALIASES.get(raw_currency, raw_currency)
    fiat = rates_payload.get("fiat") or {}
    if currency in fiat and fiat[currency].get("krw_per_unit") is not None:
        unit_rate = positive_price(fiat[currency]["krw_per_unit"])
        if unit_rate is not None:
            return format((amount * unit_rate).quantize(Decimal("1")), "f")

    stablecoins = rates_payload.get("stablecoins") or {}
    if currency in stablecoins and stablecoins[currency].get("krw_per_unit") is not None:
        unit_rate = positive_price(stablecoins[currency]["krw_per_unit"])
        if unit_rate is not None:
            return format((amount * unit_rate).quantize(Decimal("1")), "f")
    return None


if __name__ == "__main__":
    snapshot = get_market_rates()
    print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    raise SystemExit(1 if snapshot["errors"] else 0)
