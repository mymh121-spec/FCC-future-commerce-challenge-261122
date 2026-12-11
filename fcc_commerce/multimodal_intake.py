"""멀티모달 상품 입력(영수증·가격표 OCR 텍스트·EAN-13/UPC-A 바코드 체크디짓 검증) 견적 파서.

- pytesseract + Pillow가 설치된 환경에서는 이미지 바이트에서 직접 OCR을 수행하고,
- 텍스트 OCR 입력에서는 표준 EAN-13/UPC-A 바코드 체크디짓 검증, 모델 코드, 용량/묶음 규격,
  표시 가격·통화를 추출해 즉시 국내/해외 최저가 역비교용 검색어를 생성한다.
"""

from __future__ import annotations

import io
import re
from decimal import Decimal

from pydantic import BaseModel, Field

from fcc_commerce.unit_normalizer import normalize_product_spec

try:
    import pytesseract as _pytesseract  # type: ignore[import-not-found]
    from PIL import Image as _PilImage  # type: ignore[import-not-found]
except ImportError:
    _pytesseract = None
    _PilImage = None


class MultimodalProductIntake(BaseModel):
    source_hint: str = "ocr_text"
    extracted_title: str = ""
    validated_gtin: str | None = None
    model_codes: list[str] = Field(default_factory=list)
    normalized_spec_summary: str | None = None
    detected_price_amount: Decimal | None = None
    detected_currency: str | None = None
    suggested_search_query: str = ""
    warnings: list[str] = Field(default_factory=list)


def is_valid_ean13(code: str) -> bool:
    """표준 EAN-13 / GTIN-13 체크디짓을 검증한다."""
    if not (len(code) == 13 and code.isdigit()):
        return False
    digits = [int(c) for c in code]
    total = sum(d * (1 if i % 2 == 0 else 3) for i, d in enumerate(digits[:12]))
    check = (10 - (total % 10)) % 10
    return check == digits[12]


def is_valid_upca(code: str) -> bool:
    """표준 UPC-A (12자리) 체크디짓을 검증한다."""
    if not (len(code) == 12 and code.isdigit()):
        return False
    digits = [int(c) for c in code]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(digits[:11]))
    check = (10 - (total % 10)) % 10
    return check == digits[11]


_BOILERPLATE_RE = re.compile(
    r"^(?:영수증|거래명세서|합계|총액|결제금액|부가세|과세|면세|카드승인|승인번호|사업자|대표자|매장|receipt|subtotal|total|tax)\b",
    re.I,
)

_PRICE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("KRW", re.compile(r"(?:₩|KRW\s*)([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{4,})", re.I)),
    ("KRW", re.compile(r"([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{4,})\s*원")),
    ("USD", re.compile(r"(?:\$|USD\s*)([0-9]+(?:\.[0-9]{1,2})?)", re.I)),
    ("JPY", re.compile(r"(?:¥|JPY\s*)([0-9,]+)", re.I)),
    ("EUR", re.compile(r"(?:€|EUR\s*)([0-9]+(?:\.[0-9]{1,2})?)", re.I)),
)


def parse_receipt_or_label_text(ocr_text: str, *, source_hint: str = "ocr_text") -> MultimodalProductIntake:
    """영수증·가격표·스크린샷 OCR 텍스트에서 상품명·바코드·모델코드·규격·가격을 추출한다."""
    warnings: list[str] = []
    valid_gtin: str | None = None

    for cand in re.findall(r"\b\d{12,13}\b", ocr_text):
        if len(cand) == 13 and is_valid_ean13(cand):
            valid_gtin = cand
            break
        if len(cand) == 12 and is_valid_upca(cand):
            valid_gtin = cand
            break

    detected_price: Decimal | None = None
    detected_cur: str | None = None
    for cur, pat in _PRICE_PATTERNS:
        m = pat.search(ocr_text)
        if m:
            detected_price = Decimal(m.group(1).replace(",", ""))
            detected_cur = cur
            break

    spec = normalize_product_spec(ocr_text)
    spec_summary = None
    if spec.base_unit and spec.unit_measure:
        spec_summary = f"{spec.unit_measure}{spec.base_unit} x {spec.pack_count}"
    elif spec.storage_gb:
        spec_summary = f"{spec.storage_gb}GB"

    # 영수증 메타 라인과 순수 숫자/가격 라인을 제외하고 가장 정보 밀도가 높은 상품명 라인을 선택
    title_candidates: list[str] = []
    for raw_line in ocr_text.splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line or len(line) < 3:
            continue
        if _BOILERPLATE_RE.search(line):
            continue
        if re.fullmatch(r"[\d,\-\s₩$¥€원.:/]+", line):
            continue
        cleaned = re.sub(r"(?:₩|\$|¥|€)?\s*[0-9,]+(?:\.[0-9]{1,2})?\s*원?", "", line).strip(" -|/:")
        if len(cleaned) >= 3:
            title_candidates.append(cleaned)

    extracted_title = title_candidates[0] if title_candidates else ""
    query_parts: list[str] = []
    if spec.model_codes:
        query_parts.append(spec.model_codes[0])
    if extracted_title and (not spec.model_codes or spec.model_codes[0] not in extracted_title.upper()):
        query_parts.append(extracted_title)
    elif extracted_title:
        query_parts = [extracted_title]
    elif valid_gtin:
        query_parts.append(valid_gtin)

    suggested_query = " ".join(query_parts).strip()
    if not suggested_query:
        warnings.append("텍스트에서 상품명·모델코드·유효 바코드를 식별하지 못했습니다.")

    return MultimodalProductIntake(
        source_hint=source_hint,
        extracted_title=extracted_title,
        validated_gtin=valid_gtin,
        model_codes=list(spec.model_codes),
        normalized_spec_summary=spec_summary,
        detected_price_amount=detected_price,
        detected_currency=detected_cur,
        suggested_search_query=suggested_query,
        warnings=warnings,
    )


def extract_from_image_bytes(
    image_bytes: bytes,
    *,
    fallback_text: str = "",
    lang: str = "kor+eng",
) -> MultimodalProductIntake:
    """이미지 바이트에서 OCR(pytesseract 설치 시) 또는 폴백 텍스트로 상품 정보를 추출한다."""
    if _pytesseract is not None and _PilImage is not None and image_bytes:
        img = _PilImage.open(io.BytesIO(image_bytes))
        ocr_text = str(_pytesseract.image_to_string(img, lang=lang))
        return parse_receipt_or_label_text(ocr_text, source_hint="pytesseract_ocr")

    result = parse_receipt_or_label_text(fallback_text, source_hint="fallback_text")
    if not fallback_text:
        result.warnings.append("pytesseract/Pillow 미설치로 이미지 OCR 대신 텍스트 입력이 필요합니다.")
    return result
