"""LLM 입력 및 감사 로그에서 민감정보(PCCC·카드번호·연락처·계좌·주소·개인키·토큰)를 정밀 탐지·마스킹한다.

thinking.md(구매 단계별 개인정보와 전달 범위) 원칙 구현.
- Microsoft Presidio(`presidio-analyzer`)가 설치된 경우 자동 위임 보강을 지원한다.
- 카드번호는 Luhn 체크섬 검증을 지원해 일반 16자리 주문번호 오탐을 방지한다.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

try:
    from presidio_analyzer import AnalyzerEngine as _PresidioAnalyzer  # type: ignore[import-not-found]
except ImportError:
    _PresidioAnalyzer = None

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PCCC", re.compile(r"(?<![A-Za-z0-9])P\d{12}(?![0-9])", re.I)),
    ("CARD_NUMBER", re.compile(r"(?<![0-9\-])(?:\d{4}[-\s]?){3}\d{3,4}(?![0-9\-])")),
    ("KR_PHONE", re.compile(r"(?<![0-9\-])01[016789][-\s]?\d{3,4}[-\s]?\d{4}(?![0-9\-])")),
    ("KR_RRN", re.compile(r"(?<![0-9\-])\d{6}[-\s]?[1-4]\d{6}(?![0-9\-])")),
    ("ETH_PRIVATE_KEY", re.compile(r"(?<![A-Za-z0-9])0x[a-fA-F0-9]{64}(?![A-Fa-f0-9])")),
    ("BEARER_OR_TOKEN", re.compile(r"(?i)(?:bearer\s+|approval_token=)[A-Za-z0-9._\-]{16,}")),
)

_EXTENDED_PATTERNS: tuple[tuple[str, re.Pattern[str], float], ...] = (
    ("PCCC", _PATTERNS[0][1], 0.99),
    ("ETH_PRIVATE_KEY", _PATTERNS[4][1], 0.99),
    ("BEARER_OR_TOKEN", _PATTERNS[5][1], 0.96),
    ("KR_RRN", _PATTERNS[3][1], 0.95),
    ("KR_PHONE", _PATTERNS[2][1], 0.95),
    ("CARD_NUMBER", _PATTERNS[1][1], 0.98),
    (
        "EMAIL",
        re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}(?![A-Za-z0-9.\-])"),
        0.95,
    ),
    ("KR_BANK_ACCOUNT", re.compile(r"(?<![0-9\-])\d{3,4}-\d{2,6}-\d{4,7}(?![0-9\-])"), 0.85),
    (
        "KR_ROAD_ADDRESS",
        re.compile(
            r"(?:서울특별시|부산광역시|대구광역시|인천광역시|광주광역시|대전광역시|울산광역시|"
            r"세종특별자치시|경기도|강원특별자치도|충청[남북]도|전라[남북]도|전북특별자치도|"
            r"경상[남북]도|제주특별자치도)\s+[가-힣0-9]+(?:시|군|구)\s+[가-힣0-9]+(?:로|길)\s*\d+(?:-\d+)?"
        ),
        0.90,
    ),
)


class PiiEntitySpan(BaseModel):
    """Presidio 호환 민감정보 탐지 구간(span) 결과."""

    entity_type: str
    start: int
    end: int
    score: float
    recognizer: str
    masked_preview: str


class PiiAnalysisReport(BaseModel):
    engine: str
    spans: list[PiiEntitySpan] = Field(default_factory=list)
    redacted_text: str
    detected_types: list[str] = Field(default_factory=list)


def is_valid_luhn(raw_number: str) -> bool:
    """결제 카드 번호 표준 Luhn 체크섬을 검증한다."""
    digits = [int(ch) for ch in raw_number if ch.isdigit()]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    parity = len(digits) % 2
    for idx, d in enumerate(digits):
        if idx % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _mask_preview(raw: str) -> str:
    if len(raw) <= 6:
        return "*" * len(raw)
    return f"{raw[:2]}***{raw[-2:]}"


def _resolve_overlaps(spans: list[PiiEntitySpan]) -> list[PiiEntitySpan]:
    ordered = sorted(spans, key=lambda s: (s.start, -(s.end - s.start), -s.score))
    kept: list[PiiEntitySpan] = []
    last_end = -1
    for sp in ordered:
        if sp.start >= last_end:
            kept.append(sp)
            last_end = sp.end
    return kept


def analyze_pii_entities(text: str, *, strict_luhn: bool = True) -> PiiAnalysisReport:
    """한국어 커머스 특화 규칙(+ Presidio 설치 시 자동 보강)으로 민감정보 구간을 분석하고 마스킹한다."""
    spans: list[PiiEntitySpan] = []
    engine = "fcc_korean_pii_v2"

    for kind, pattern, base_score in _EXTENDED_PATTERNS:
        for match in pattern.finditer(text):
            raw = match.group(0)
            score = base_score
            if kind == "CARD_NUMBER":
                if not is_valid_luhn(raw):
                    if strict_luhn:
                        continue
                    score = 0.45
            spans.append(
                PiiEntitySpan(
                    entity_type=kind,
                    start=match.start(),
                    end=match.end(),
                    score=score,
                    recognizer="fcc_regex_luhn" if kind == "CARD_NUMBER" else "fcc_regex",
                    masked_preview=_mask_preview(raw),
                )
            )

    if _PresidioAnalyzer is not None:
        try:
            analyzer = _PresidioAnalyzer()
            engine = "fcc_korean_pii_v2+presidio"
            for res in analyzer.analyze(text=text, language="en"):
                if res.score >= 0.6:
                    spans.append(
                        PiiEntitySpan(
                            entity_type=str(res.entity_type),
                            start=int(res.start),
                            end=int(res.end),
                            score=round(float(res.score), 3),
                            recognizer="presidio",
                            masked_preview=_mask_preview(text[res.start : res.end]),
                        )
                    )
        except Exception:
            pass

    resolved = _resolve_overlaps(spans)
    pieces: list[str] = []
    cursor = 0
    detected_types: list[str] = []
    for sp in resolved:
        pieces.append(text[cursor : sp.start])
        pieces.append(f"[REDACTED:{sp.entity_type}]")
        cursor = sp.end
        if sp.entity_type not in detected_types:
            detected_types.append(sp.entity_type)
    pieces.append(text[cursor:])

    return PiiAnalysisReport(
        engine=engine,
        spans=resolved,
        redacted_text="".join(pieces),
        detected_types=detected_types,
    )


def redact_sensitive_text(text: str) -> tuple[str, list[str]]:
    """텍스트에서 감지된 민감정보를 [REDACTED:<KIND>]로 치환하고 감지된 유형 목록을 반환한다."""
    detected: list[str] = []
    out = text
    for kind, pattern in _PATTERNS:
        if pattern.search(out):
            detected.append(kind)
            out = pattern.sub(f"[REDACTED:{kind}]", out)
    return out, detected


def sanitize_payload_for_llm(data: Any) -> Any:
    """중첩 dict/list에서 민감 키를 제거하고 문자열 내 민감정보를 마스킹한다."""
    blocked_keys = {
        "card_number",
        "cvv",
        "cvc",
        "private_key",
        "seed_phrase",
        "mnemonic",
        "raw_token",
        "approval_token",
        "pccc",
        "personal_customs_code",
        "phone",
        "recipient_address",
        "bank_account",
    }
    if isinstance(data, dict):
        cleaned: dict[str, Any] = {}
        for key, value in data.items():
            if str(key).lower() in blocked_keys:
                cleaned[key] = "[REDACTED:FIELD]"
            else:
                cleaned[key] = sanitize_payload_for_llm(value)
        return cleaned
    if isinstance(data, list):
        return [sanitize_payload_for_llm(item) for item in data]
    if isinstance(data, str):
        redacted, _ = redact_sensitive_text(data)
        return redacted
    return data
