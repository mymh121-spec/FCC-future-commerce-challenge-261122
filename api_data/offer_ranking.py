"""범용 커머스 상품 검색 결과 정규화, 중복 제거 및 관련도 랭킹 코어."""

import re
import unicodedata
from collections.abc import Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from market_rates import krw_per_unit
from offer_kind import PricePriority
from offer_pricing import krw_from_amount

ACCESSORY_NOISE_TERMS = (
    "케이스", "보호필름", "강화유리", "필름", "커버", "스트랩", "시계줄", "키캡", "파우치",
    "거치대", "충전기단품", "어댑터단품", "리필", "교체용", "부품", "호환", "전용케이스",
    "case", "cover", "protector", "tempered", "strap", "band", "pouch",
    "compatible", "replacement", "accessory", "skin", "shell",
)

TRACKING_QUERY_KEYS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "aff_fcid", "aff_fsk", "aff_platform", "aff_trace_key", "spm", "fbclid", "gclid",
})


def score_title_relevance(title: str, keyword: str, has_price: bool) -> float:
    """Compute a universal relevance score for a product title against a search keyword."""
    norm_title = " ".join(unicodedata.normalize("NFKC", title).casefold().split())
    norm_kw = " ".join(unicodedata.normalize("NFKC", keyword).casefold().split())
    if not norm_title or not norm_kw:
        return 0.0

    score = 0.0
    if norm_kw in norm_title:
        score += 10.0

    compact_title = re.sub(r"[\s\-_/·.,()+]+", "", norm_title)
    compact_kw = re.sub(r"[\s\-_/·.,()+]+", "", norm_kw)
    if compact_kw and compact_kw in compact_title:
        score += 10.0

    tokens = re.findall(r"[^\W_]+", norm_kw)
    if tokens:
        matched = sum(1 for tok in tokens if tok in norm_title or tok in compact_title)
        score += 40.0 * (matched / len(tokens))

        # Model-code / alphanumeric token bonus (e.g. wh1000xm5, k8, s26, 500ml)
        model_tokens = [tok for tok in tokens if any(c.isdigit() for c in tok) and any(c.isalpha() for c in tok)]
        if model_tokens:
            if all(tok in compact_title for tok in model_tokens):
                score += 15.0
            else:
                score -= 20.0

    # Penalize accessory/compatible noise when the user didn't ask for an accessory
    noise_hits = 0
    for noise in ACCESSORY_NOISE_TERMS:
        if noise not in norm_kw and noise not in compact_kw and noise in norm_title:
            noise_hits += 1
    if noise_hits:
        score -= 35.0 + 10.0 * (noise_hits - 1)

    if has_price:
        score += 5.0

    return score


def canonical_offer_url(url: str) -> str:
    """Normalize a product URL by stripping known tracking query parameters."""
    if not url:
        return ""
    parts = urlsplit(url.strip())
    filtered_query = urlencode([
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in TRACKING_QUERY_KEYS
    ])
    clean_path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), clean_path, filtered_query, ""))


def annotate_krw(item: dict, rates: dict | None) -> dict:
    """Return a copy of `item` with KRW-converted `price_krw` / `total_krw` (price + shipping when known)."""
    converted = dict(item)

    def to_krw(money: dict | None) -> str:
        if not isinstance(money, dict):
            return ""
        currency = str(money.get("currency") or "").strip()
        if currency.upper() == "KRW":
            rate: str | None = "1"
        else:
            rate = krw_per_unit(currency, rates)
        return krw_from_amount(str(money.get("amount", "")), rate) if rate else ""

    price_krw = to_krw(item.get("price"))
    shipping_krw = to_krw(item.get("shipping"))
    # 상품가 0원은 가격 미확인으로 취급하되, 명시적인 배송비 0원은 무료 배송이다.
    if price_krw == "0":
        price_krw = ""
    converted["price_krw"] = price_krw or None
    converted["total_includes_shipping"] = bool(price_krw and shipping_krw)
    if price_krw:
        converted["total_krw"] = str(int(price_krw) + int(shipping_krw or 0))
    else:
        converted["total_krw"] = None
    return converted


class OfferRanker:
    """Deduplicates and ranks multi-market product offers for arbitrary search terms."""

    def deduplicate(self, items: Iterable[dict]) -> list[dict]:
        seen_urls: set[str] = set()
        seen_seller_titles: set[tuple[str, str]] = set()
        unique: list[dict] = []
        for item in items:
            canon_url = canonical_offer_url(item.get("url", ""))
            seller = str(item.get("seller") or "").strip().casefold()
            norm_title = re.sub(
                r"\s+", " ", unicodedata.normalize("NFKC", str(item.get("title", ""))).casefold()
            ).strip()
            seller_title_key = (seller, norm_title)
            if (canon_url and canon_url in seen_urls) or (norm_title and seller_title_key in seen_seller_titles):
                continue
            if canon_url:
                seen_urls.add(canon_url)
            if seller and norm_title:
                seen_seller_titles.add(seller_title_key)
            unique.append(item)
        return unique

    def rank(
        self,
        items: Iterable[dict],
        keyword: str,
        *,
        ratings: dict[str, str] | None = None,
        product_key_fn=None,
        limit: int | None = None,
        rates: dict | None = None,
        price_priority: bool = False,
    ) -> list[dict]:
        """Keep explicit feedback groups, then compare like offers by KRW or by title relevance."""
        priority = PricePriority(keyword) if price_priority else None

        def sort_key(item: dict) -> tuple:
            user_pref = 0
            if ratings and product_key_fn is not None:
                reason = ratings.get(product_key_fn(item))
                user_pref = {"찾던 상품": 1, "다른 상품": -1}.get(reason, 0)
            has_price = item.get("price") is not None
            title = str(item.get("title") or "")
            rel = score_title_relevance(title, keyword, has_price)
            if priority is None:
                return (-user_pref, -rel)

            total = item["total_krw"]
            price_key = priority.key(title, int(total) if total else None, item.get("model_code") or "")
            return (-user_pref, price_key, -rel)

        if price_priority:
            # 같은 판매처의 중복 결과에도 더 저렴하거나 가격이 확인된 항목이 뒤늦게 올 수 있다.
            ordered = sorted((annotate_krw(item, rates) for item in items), key=sort_key)
            ranked = self.deduplicate(ordered)
        else:
            ranked = self.deduplicate(items)
            if rates is not None:
                ranked = [annotate_krw(item, rates) for item in ranked]
            ranked.sort(key=sort_key)
        return ranked[:limit] if limit is not None else ranked

# >>> fast-anything: offer_ranking.score_title_relevance >>>
# Uses the verified Rust port. FAST_ANYTHING_DISABLE=1 runs the Python above instead.
# Undo with:  fast-anything disable offer_ranking.score_title_relevance
def _fast_anything_load():
    import os
    import sys
    if os.environ.get("FAST_ANYTHING_DISABLE"):
        return None
    lib = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".fast/lib"))
    if lib not in sys.path:
        sys.path.append(lib)
    try:
        from fa_offer_ranking_score_title_relevance import score_title_relevance
    except ImportError:
        return None
    return score_title_relevance
score_title_relevance = _fast_anything_load() or score_title_relevance
del _fast_anything_load
# <<< fast-anything: offer_ranking.score_title_relevance <<<
