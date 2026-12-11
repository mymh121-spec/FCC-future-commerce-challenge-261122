"""다국어 하이브리드 상품 검색 엔진 (BM25 키워드 + 문자 n-gram/개념 벡터 코사인 유사도).

- 규칙·정확 문자열 매칭만으로는 놓치는 다국어 동의어(“노캔 무선 헤드폰” ↔ “Sony WH-1000XM5 Bluetooth ANC Headset”)를
  개념 사전 확장 + BM25 + 문자 3-gram 코사인 유사도 하이브리드 스코어로 정밀 매칭한다.
- 추후 Meilisearch / Qdrant 벡터 DB로 외부 인덱스를 확장할 때도 동일한 `HybridSearchHit` 인터페이스를 유지한다.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter

from pydantic import BaseModel, Field

_CONCEPT_MAP: dict[str, tuple[str, ...]] = {
    "노캔": ("anc", "noise_cancelling"),
    "노이즈캔슬링": ("anc", "noise_cancelling"),
    "노이즈": ("anc", "noise_cancelling"),
    "anc": ("anc", "noise_cancelling"),
    "cancelling": ("anc", "noise_cancelling"),
    "canceling": ("anc", "noise_cancelling"),
    "무선": ("wireless", "bluetooth"),
    "블루투스": ("wireless", "bluetooth"),
    "wireless": ("wireless", "bluetooth"),
    "bluetooth": ("wireless", "bluetooth"),
    "헤드폰": ("headphones", "headset"),
    "헤드셋": ("headphones", "headset"),
    "headphones": ("headphones", "headset"),
    "headphone": ("headphones", "headset"),
    "headset": ("headphones", "headset"),
    "이어폰": ("earbuds", "tws"),
    "에어팟": ("earbuds", "apple", "airpods"),
    "earbuds": ("earbuds", "tws"),
    "earphones": ("earbuds", "tws"),
    "소니": ("sony",),
    "sony": ("sony",),
    "삼성": ("samsung",),
    "갤럭시": ("samsung", "galaxy"),
    "galaxy": ("samsung", "galaxy"),
    "애플": ("apple",),
    "만년필": ("fountain_pen", "pen"),
    "fountain": ("fountain_pen", "pen"),
    "pen": ("pen",),
    "라미": ("lamy",),
    "사파리": ("safari", "entry_pen"),
    "입문": ("entry_pen", "beginner"),
    "생수": ("water", "beverage"),
    "워터": ("water", "beverage"),
    "water": ("water", "beverage"),
    "텀블러": ("tumbler", "thermos"),
    "보온병": ("tumbler", "thermos"),
    "tumbler": ("tumbler", "thermos"),
    "시계": ("watch",),
    "롤렉스": ("rolex", "watch"),
    "watch": ("watch",),
    "나이키": ("nike", "sneakers"),
    "운동화": ("sneakers", "shoes"),
    "nike": ("nike", "sneakers"),
}


class SearchableCatalogItem(BaseModel):
    item_id: str
    title: str
    seller: str = ""
    market: str = "KR"
    total_krw: int | None = None
    description: str = ""


class HybridSearchHit(BaseModel):
    item_id: str
    title: str
    seller: str
    market: str
    total_krw: int | None = None
    bm25_score: float
    semantic_score: float
    hybrid_score: float
    matched_concepts: list[str] = Field(default_factory=list)


def _tokenize_and_expand(text: str) -> tuple[list[str], set[str]]:
    norm = unicodedata.normalize("NFKC", text).casefold()
    raw_tokens = [tok for tok in re.findall(r"[^\W_]+", norm) if len(tok) >= 2]
    expanded = list(raw_tokens)
    concepts: set[str] = set()
    for tok in raw_tokens:
        if tok in _CONCEPT_MAP:
            for c in _CONCEPT_MAP[tok]:
                concepts.add(c)
                expanded.append(c)
    # 하이픈 제거 모델코드도 보조 토큰으로 추가 (wh-1000xm5 -> wh1000xm5)
    for m in re.findall(r"[a-z]{1,4}-[0-9a-z]{3,}", norm):
        expanded.append(m.replace("-", ""))
    return expanded, concepts


def _semantic_vector(text: str, concepts: set[str]) -> Counter[str]:
    norm = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).casefold())
    vec: Counter[str] = Counter()
    if len(norm) >= 3:
        for i in range(len(norm) - 2):
            vec[f"g3:{norm[i : i + 3]}"] += 1
    elif norm:
        vec[f"g3:{norm}"] += 1
    # 개념 앵커에는 높은 가중치를 부여해 한↔영 교차 시맨틱 검색 정확도를 확보한다.
    for c in concepts:
        vec[f"c:{c}"] += 4
    return vec


def _cosine_sim(v1: Counter[str], v2: Counter[str]) -> float:
    if not v1 or not v2:
        return 0.0
    if len(v1) > len(v2):
        v1, v2 = v2, v1
    dot = sum(val * v2[k] for k, val in v1.items() if k in v2)
    if dot == 0:
        return 0.0
    n1 = math.sqrt(sum(v * v for v in v1.values()))
    n2 = math.sqrt(sum(v * v for v in v2.values()))
    return dot / (n1 * n2) if n1 and n2 else 0.0


class HybridSearchIndex:
    """BM25 + 개념·문자 n-gram 벡터 코사인 결합 검색 인덱스."""

    def __init__(self, items: list[SearchableCatalogItem], *, k1: float = 1.5, b: float = 0.75):
        self._items = list(items)
        self._k1 = k1
        self._b = b
        self._doc_tokens: list[list[str]] = []
        self._doc_tf: list[Counter[str]] = []
        self._doc_concepts: list[set[str]] = []
        self._doc_vecs: list[Counter[str]] = []
        self._df: Counter[str] = Counter()

        for it in self._items:
            full = f"{it.title} {it.description}".strip()
            toks, concepts = _tokenize_and_expand(full)
            tf = Counter(toks)
            self._doc_tokens.append(toks)
            self._doc_tf.append(tf)
            self._doc_concepts.append(concepts)
            self._doc_vecs.append(_semantic_vector(full, concepts))
            for term in tf:
                self._df[term] += 1

        self._avgdl = (
            sum(len(t) for t in self._doc_tokens) / len(self._doc_tokens) if self._doc_tokens else 1.0
        )

    def _idf(self, term: str) -> float:
        n_docs = len(self._items)
        df = self._df.get(term, 0)
        return math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))

    def search(self, query: str, *, top_k: int = 10, alpha: float = 0.55) -> list[HybridSearchHit]:
        """alpha 비중으로 BM25(정규화)와 시맨틱 코사인 점수를 결합해 상위 결과를 반환한다."""
        if not self._items or not query.strip():
            return []
        q_tokens, q_concepts = _tokenize_and_expand(query)
        q_vec = _semantic_vector(query, q_concepts)

        raw_bm25: list[float] = []
        raw_sem: list[float] = []
        for idx in range(len(self._items)):
            tf = self._doc_tf[idx]
            dl = len(self._doc_tokens[idx]) or 1
            score = 0.0
            for term in set(q_tokens):
                freq = tf.get(term, 0)
                if freq == 0:
                    continue
                idf = self._idf(term)
                denom = freq + self._k1 * (1.0 - self._b + self._b * (dl / self._avgdl))
                score += idf * (freq * (self._k1 + 1.0)) / denom
            raw_bm25.append(score)
            raw_sem.append(_cosine_sim(q_vec, self._doc_vecs[idx]))

        max_bm25 = max(raw_bm25) if raw_bm25 else 0.0
        hits: list[HybridSearchHit] = []
        for idx, it in enumerate(self._items):
            norm_bm25 = (raw_bm25[idx] / max_bm25) if max_bm25 > 0 else 0.0
            sem = raw_sem[idx]
            hybrid = alpha * norm_bm25 + (1.0 - alpha) * sem
            if hybrid <= 0.05:
                continue
            shared_concepts = sorted(q_concepts & self._doc_concepts[idx])
            hits.append(
                HybridSearchHit(
                    item_id=it.item_id,
                    title=it.title,
                    seller=it.seller,
                    market=it.market,
                    total_krw=it.total_krw,
                    bm25_score=round(norm_bm25, 4),
                    semantic_score=round(sem, 4),
                    hybrid_score=round(hybrid, 4),
                    matched_concepts=shared_concepts,
                )
            )
        hits.sort(key=lambda h: (-h.hybrid_score, h.total_krw if h.total_krw is not None else 10**12))
        return hits[: max(1, top_k)]
