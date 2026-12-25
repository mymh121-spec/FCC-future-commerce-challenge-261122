"""국내·국외 후보 간 동일 상품 판별(Product Identity Resolution) 및 고속 클러스터링 엔진.

architecture.md 원칙:
- GTIN 또는 모델 코드 + 규격이 일치하면 확정 동일 상품(CONFIRMED_MATCH)으로 묶는다.
- 저장 용량(256GB vs 512GB)·묶음 수량(12개 vs 6개)·모델 번호가 다르면 즉시 불일치(MISMATCH) 처리한다.
- 식별자가 비어 있고 유사도만 중간 수준이면 자동 병합하지 않고 사용자 확인 필요(NEEDS_CONFIRMATION)로 표시한다.
- 사전 계산된 규격·토큰·바이그램과 GTIN/모델코드 역인덱스로 대규모 후보군도 빠르게 클러스터링한다.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache

from pydantic import BaseModel, Field

from api_data.offer_kind import accessory_kind
from fcc_commerce.unit_normalizer import NormalizedSpec, normalize_product_spec, specs_compatible

try:
    from rapidfuzz import fuzz as _rapidfuzz
except ImportError:
    _rapidfuzz = None


class MatchDecision(str, Enum):
    CONFIRMED_MATCH = "confirmed_match"
    NEEDS_CONFIRMATION = "needs_confirmation"
    MISMATCH = "mismatch"


class PairwiseMatchResult(BaseModel):
    left_id: str
    right_id: str
    decision: MatchDecision
    confidence: float
    match_basis: str
    reasons: list[str] = Field(default_factory=list)


class MatchableItem(BaseModel):
    item_id: str
    title: str
    market: str = "KR"
    seller: str = ""
    total_krw: int | None = None
    gtin: str | None = None
    model_code: str | None = None


class ProductCluster(BaseModel):
    cluster_id: str
    canonical_title: str
    confirmed_ids: list[str] = Field(default_factory=list)
    needs_confirmation_ids: list[str] = Field(default_factory=list)
    markets_covered: list[str] = Field(default_factory=list)
    cheapest_krw: int | None = None
    needs_user_confirmation: bool = False
    confirmation_prompt: str | None = None


_STOPWORDS = frozenset({
    "정품", "공식", "무료배송", "특가", "국내배송", "해외직구", "직구", "당일발송",
    "official", "authentic", "free", "shipping", "new", "original",
})

_MULTILINGUAL_ALIASES: dict[str, tuple[str, ...]] = {
    "소니": ("sony",),
    "라미": ("lamy",),
    "사파리": ("safari",),
    "파이롯트": ("pilot",),
    "파일럿": ("pilot",),
    "세일러": ("sailor",),
    "삼성": ("samsung",),
    "갤럭시": ("galaxy",),
    "울트라": ("ultra",),
    "애플": ("apple",),
    "에어팟": ("airpods",),
    "나이키": ("nike",),
    "롤렉스": ("rolex",),
    "만년필": ("fountain", "pen"),
    "헤드폰": ("headphones",),
    "이어폰": ("earbuds",),
    "무선": ("wireless",),
    "생수": ("water",),
    "텀블러": ("tumbler",),
    "블랙": ("black",),
    "화이트": ("white",),
    "실버": ("silver",),
}


@lru_cache(maxsize=2048)
def _canonical_model_key(code: str) -> str:
    return re.sub(r"[\s\-_]+", "", unicodedata.normalize("NFKC", code)).upper()


@lru_cache(maxsize=2048)
def _norm_tokens(text: str) -> frozenset[str]:
    cleaned = unicodedata.normalize("NFKC", text).casefold()
    raw = re.findall(r"[^\W_]+", cleaned)
    expanded: list[str] = []
    for tok in raw:
        if len(tok) < 2 or tok in _STOPWORDS:
            continue
        if tok in _MULTILINGUAL_ALIASES:
            expanded.extend(_MULTILINGUAL_ALIASES[tok])
        else:
            expanded.append(tok)
    return frozenset(expanded)


@lru_cache(maxsize=2048)
def _char_bigrams(text: str) -> frozenset[str]:
    tokens = sorted(_norm_tokens(text))
    compact = "".join(tokens) if tokens else re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).casefold())
    if len(compact) < 2:
        return frozenset((compact,)) if compact else frozenset()
    return frozenset(compact[i : i + 2] for i in range(len(compact) - 1))


@lru_cache(maxsize=2048)
def _canonical_token_str(text: str) -> str:
    return " ".join(sorted(_norm_tokens(text)))


def _levenshtein_ratio(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ch_a in enumerate(a, start=1):
        curr = [i]
        for j, ch_b in enumerate(b, start=1):
            cost = 0 if ch_a == ch_b else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    max_len = max(len(a), len(b))
    return max(0.0, 1.0 - prev[-1] / max_len)


def _fast_similarity(
    left_title: str,
    right_title: str,
    t1: frozenset[str],
    t2: frozenset[str],
    b1: frozenset[str],
    b2: frozenset[str],
) -> float:
    c1 = _canonical_token_str(left_title)
    c2 = _canonical_token_str(right_title)
    if _rapidfuzz is not None:
        return round(_rapidfuzz.token_set_ratio(c1 or left_title, c2 or right_title) / 100.0, 4)

    union_t = len(t1 | t2)
    jaccard = len(t1 & t2) / union_t if union_t else 0.0
    denom_b = len(b1) + len(b2)
    dice = (2.0 * len(b1 & b2)) / denom_b if denom_b else 0.0
    # 길이가 짧은 핵심 비교 문자열에만 오타 보정 Levenshtein 비율을 결합해 고속 클러스터링 속도를 유지한다.
    if c1 and c2 and max(len(c1), len(c2)) <= 64 and abs(len(c1) - len(c2)) <= 16:
        lev = _levenshtein_ratio(c1, c2)
        return round(0.45 * jaccard + 0.35 * dice + 0.20 * lev, 4)
    return round(0.6 * jaccard + 0.4 * dice, 4)


def title_similarity(left: str, right: str) -> float:
    """rapidfuzz가 있으면 활용하고, 없으면 토큰 Jaccard + 바이그램 Dice 결합 점수를 반환한다."""
    return _fast_similarity(
        left,
        right,
        _norm_tokens(left),
        _norm_tokens(right),
        _char_bigrams(left),
        _char_bigrams(right),
    )


def _effective_spec(item: MatchableItem) -> NormalizedSpec:
    spec = normalize_product_spec(item.title)
    updates: dict = {}
    if item.gtin and not spec.gtin:
        updates["gtin"] = item.gtin
    if item.model_code:
        code = item.model_code.strip().upper()
        if code and code not in spec.model_codes:
            updates["model_codes"] = [*spec.model_codes, code]
    return spec.model_copy(update=updates) if updates else spec


@dataclass(frozen=True)
class _PreparedItem:
    item: MatchableItem
    spec: NormalizedSpec
    accessory: str | None
    tokens: frozenset[str]
    bigrams: frozenset[str]
    model_set: frozenset[str]


def _prepare(item: MatchableItem) -> _PreparedItem:
    spec = _effective_spec(item)
    return _PreparedItem(
        item=item,
        spec=spec,
        accessory=accessory_kind(item.title),
        tokens=_norm_tokens(item.title),
        bigrams=_char_bigrams(item.title),
        model_set=frozenset(_canonical_model_key(c) for c in spec.model_codes if _canonical_model_key(c)),
    )


def _compare_prepared(left: _PreparedItem, right: _PreparedItem) -> PairwiseMatchResult:
    s1, s2 = left.spec, right.spec

    compatible, incompat_reasons = specs_compatible(s1, s2)
    if not compatible:
        return PairwiseMatchResult(
            left_id=left.item.item_id,
            right_id=right.item.item_id,
            decision=MatchDecision.MISMATCH,
            confidence=0.0,
            match_basis="spec_conflict",
            reasons=incompat_reasons,
        )

    if s1.gtin and s2.gtin and s1.gtin == s2.gtin:
        return PairwiseMatchResult(
            left_id=left.item.item_id,
            right_id=right.item.item_id,
            decision=MatchDecision.CONFIRMED_MATCH,
            confidence=1.0,
            match_basis="exact_gtin",
            reasons=[f"GTIN 일치 ({s1.gtin})"],
        )

    # 액세서리 상품명에 적힌 호환 모델은 본체와 같은 상품이라는 근거가 아니다.
    if left.accessory != right.accessory:
        return PairwiseMatchResult(
            left_id=left.item.item_id,
            right_id=right.item.item_id,
            decision=MatchDecision.MISMATCH,
            confidence=0.0,
            match_basis="accessory_conflict",
            reasons=["본체와 액세서리 또는 서로 다른 종류의 액세서리"],
        )

    common_codes = left.model_set & right.model_set
    if common_codes:
        return PairwiseMatchResult(
            left_id=left.item.item_id,
            right_id=right.item.item_id,
            decision=MatchDecision.CONFIRMED_MATCH,
            confidence=0.96,
            match_basis="exact_model_code",
            reasons=[f"모델 코드 일치 ({', '.join(sorted(common_codes))})"],
        )

    sim = _fast_similarity(left.item.title, right.item.title, left.tokens, right.tokens, left.bigrams, right.bigrams)
    same_exact_spec = (
        s1.base_unit is not None
        and s1.base_unit == s2.base_unit
        and s1.unit_measure == s2.unit_measure
        and s1.pack_count == s2.pack_count
    )

    if sim >= 0.78 and (same_exact_spec or (s1.base_unit is None and s2.base_unit is None)):
        return PairwiseMatchResult(
            left_id=left.item.item_id,
            right_id=right.item.item_id,
            decision=MatchDecision.CONFIRMED_MATCH,
            confidence=sim,
            match_basis="high_similarity_and_spec",
            reasons=[f"상품명 유사도 {sim:.2f} 및 규격 일치"],
        )

    if sim >= 0.35 or same_exact_spec:
        return PairwiseMatchResult(
            left_id=left.item.item_id,
            right_id=right.item.item_id,
            decision=MatchDecision.NEEDS_CONFIRMATION,
            confidence=sim,
            match_basis="ambiguous_without_identifier",
            reasons=[f"모델/GTIN 부재(유사도 {sim:.2f}) — 동일 상품 병합 전 사용자 확인 필요"],
        )

    return PairwiseMatchResult(
        left_id=left.item.item_id,
        right_id=right.item.item_id,
        decision=MatchDecision.MISMATCH,
        confidence=sim,
        match_basis="low_similarity",
        reasons=[f"상품명 유사도 낮음 ({sim:.2f})"],
    )


def compare_product_identity(left: MatchableItem, right: MatchableItem) -> PairwiseMatchResult:
    """두 상품 후보가 동일 상품인지 규격·식별자·문자열 유사도로 판정한다."""
    return _compare_prepared(_prepare(left), _prepare(right))


def cluster_cross_market_items(items: list[MatchableItem]) -> list[ProductCluster]:
    """사전 계산 특성 + GTIN/모델코드 역인덱스를 활용해 상품 후보를 빠르게 클러스터링한다."""
    prepared = [_prepare(it) for it in items]
    clusters: list[tuple[_PreparedItem, ProductCluster]] = []
    by_gtin: dict[str, list[int]] = {}
    by_model: dict[str, list[int]] = {}
    unindexed_indices: list[int] = []

    def _attach(cluster_idx: int, prep: _PreparedItem, decision: MatchDecision) -> None:
        anchor, cluster = clusters[cluster_idx]
        if decision == MatchDecision.CONFIRMED_MATCH:
            cluster.confirmed_ids.append(prep.item.item_id)
            if prep.item.market not in cluster.markets_covered:
                cluster.markets_covered.append(prep.item.market)
            if prep.item.total_krw is not None:
                cluster.cheapest_krw = (
                    prep.item.total_krw
                    if cluster.cheapest_krw is None
                    else min(cluster.cheapest_krw, prep.item.total_krw)
                )
        else:
            cluster.needs_confirmation_ids.append(prep.item.item_id)
            cluster.needs_user_confirmation = True
            cluster.confirmation_prompt = (
                f"'{anchor.item.title}'와(과) '{prep.item.title}'이(가) 동일 상품인지 확인해 주세요."
            )

    for prep in prepared:
        candidate_indices: list[int] = []
        seen_idx: set[int] = set()

        # 1) GTIN 또는 모델코드가 있으면 해당 역인덱스 버킷만 O(1) 조회
        if prep.spec.gtin and prep.spec.gtin in by_gtin:
            for idx in by_gtin[prep.spec.gtin]:
                if idx not in seen_idx:
                    seen_idx.add(idx)
                    candidate_indices.append(idx)
        for code in prep.model_set:
            if code in by_model:
                for idx in by_model[code]:
                    if idx not in seen_idx:
                        seen_idx.add(idx)
                        candidate_indices.append(idx)

        # 식별자가 없는 상품만 미인덱스 클러스터와 비교
        if not prep.spec.gtin and not prep.model_set:
            for idx in unindexed_indices:
                if idx not in seen_idx:
                    seen_idx.add(idx)
                    candidate_indices.append(idx)

        placed = False
        for idx in candidate_indices:
            verdict = _compare_prepared(clusters[idx][0], prep)
            if verdict.decision in (MatchDecision.CONFIRMED_MATCH, MatchDecision.NEEDS_CONFIRMATION):
                _attach(idx, prep, verdict.decision)
                placed = True
                break

        if not placed:
            new_idx = len(clusters)
            clusters.append(
                (
                    prep,
                    ProductCluster(
                        cluster_id=f"cluster-{new_idx + 1}",
                        canonical_title=prep.item.title,
                        confirmed_ids=[prep.item.item_id],
                        markets_covered=[prep.item.market],
                        cheapest_krw=prep.item.total_krw,
                    ),
                )
            )
            if prep.spec.gtin:
                by_gtin.setdefault(prep.spec.gtin, []).append(new_idx)
            for code in prep.model_set:
                by_model.setdefault(code, []).append(new_idx)
            if not prep.spec.gtin and not prep.model_set:
                unindexed_indices.append(new_idx)

    return [cluster for _, cluster in clusters]
