"""상품 규격·묶음·용량·무게 정규화 및 동일 상품 판별 엔진."""

from __future__ import annotations

import re
import unicodedata
from decimal import ROUND_HALF_EVEN, Decimal
from functools import lru_cache

from pydantic import BaseModel, ConfigDict

VOLUME_UNITS: dict[str, Decimal] = {
    "ml": Decimal("1"),
    "l": Decimal("1000"),
    "ℓ": Decimal("1000"),
    "리터": Decimal("1000"),
    "floz": Decimal("29.5735"),
}

WEIGHT_UNITS: dict[str, Decimal] = {
    "mg": Decimal("0.001"),
    "g": Decimal("1"),
    "kg": Decimal("1000"),
    "그램": Decimal("1"),
    "킬로그램": Decimal("1000"),
    "oz": Decimal("28.3495"),
    "lb": Decimal("453.592"),
}

_MEASURE_RE = re.compile(
    r"(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>fl\s*oz|ml|mL|L|ℓ|리터|mg|kg|g|그램|킬로그램|oz|lb)\b",
    re.I,
)
_PACK_MULT_RE = re.compile(
    r"(?:[x×*]\s*(?P<mult>\d+)\s*(?:개|병|캔|팩|입|매|포|정|롤|통|봉|ea|pcs|pack|ct)?)"
    r"|(?P<cnt>\d+)\s*(?:개입|병입|캔입|팩입|매입|개|병|캔|팩|입|매|포|정|롤|통|봉|ea|pcs|pack|ct)\b",
    re.I,
)
_BUNDLE_RE = re.compile(r"(?P<bundles>\d+)\s*(?:묶음|박스|세트|box|set|bundle)\b", re.I)
_STORAGE_RE = re.compile(r"\b(?P<size>\d+)\s*(?P<unit>gb|tb|go|to)\b", re.I)
_MODEL_CODE_RE = re.compile(r"\b(?=[A-Z0-9-]*[A-Z])(?=[A-Z0-9-]*\d)[A-Z0-9]{2,}(?:-[A-Z0-9]{2,})+\b", re.I)
_SIMPLE_MODEL_RE = re.compile(r"\b(?:[A-Z]{1,4}\d{2,6}[A-Z0-9]{0,4})\b", re.I)
_GTIN_RE = re.compile(r"\b\d{8}(?:\d{4,6})?\b")


class NormalizedSpec(BaseModel):
    """상품명에서 추출한 표준 규격 및 단위 정보."""

    model_config = ConfigDict(frozen=True)

    raw_text: str
    base_unit: str | None = None  # "ml" | "g" | "count"
    unit_measure: Decimal | None = None  # 단일 개체 용량/중량 (예: 2000 ml)
    pack_count: int = 1  # 한 묶음/팩 구성 수량 (예: 6병)
    bundle_count: int = 1  # 묶음 수 (예: 2묶음)
    total_base_quantity: Decimal | None = None  # 예: 2000 * 6 * 2 = 24000 ml
    storage_gb: int | None = None
    model_codes: list[str] = []
    gtin: str | None = None

    def display_unit_price(self, total_krw: int) -> tuple[Decimal | None, str | None]:
        """비교용 표준 단위 가격(100ml당, 100g당, 1개당)을 계산한다."""
        if not self.total_base_quantity or self.total_base_quantity <= 0 or not self.base_unit:
            return None, None
        if self.base_unit in ("ml", "g"):
            per_100 = (Decimal(total_krw) * Decimal("100") / self.total_base_quantity).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_EVEN
            )
            return per_100, f"100{self.base_unit}"
        per_one = (Decimal(total_krw) / self.total_base_quantity).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_EVEN
        )
        return per_one, "개"


@lru_cache(maxsize=2048)
def normalize_product_spec(title: str, *, requested_quantity: int = 1) -> NormalizedSpec:
    """상품명/옵션 텍스트에서 용량·무게·묶음 구성·저장용량·모델코드를 추출한다."""
    text = unicodedata.normalize("NFKC", title).strip()
    base_unit: str | None = None
    unit_measure: Decimal | None = None

    measure = _MEASURE_RE.search(text)
    if measure:
        val = Decimal(measure.group("val"))
        raw_unit = re.sub(r"\s+", "", measure.group("unit")).lower()
        if raw_unit in VOLUME_UNITS:
            base_unit = "ml"
            unit_measure = val * VOLUME_UNITS[raw_unit]
        elif raw_unit in WEIGHT_UNITS:
            base_unit = "g"
            unit_measure = val * WEIGHT_UNITS[raw_unit]

    pack_count = 1
    pack_matches = list(_PACK_MULT_RE.finditer(text))
    if pack_matches:
        # 용량/무게 매치와 겹치지 않는 마지막 구성 수량을 채택한다.
        for m in pack_matches:
            raw_num = m.group("mult") or m.group("cnt")
            if raw_num:
                pack_count = int(raw_num)
                break

    bundle_count = 1
    bundle_match = _BUNDLE_RE.search(text)
    if bundle_match:
        bundle_count = int(bundle_match.group("bundles"))

    total_base: Decimal | None = None
    if unit_measure is not None and base_unit is not None:
        total_base = unit_measure * Decimal(pack_count) * Decimal(bundle_count) * Decimal(requested_quantity)
    elif pack_matches or bundle_match:
        base_unit = "count"
        total_base = Decimal(pack_count * bundle_count * requested_quantity)

    storage_gb: int | None = None
    storage_match = _STORAGE_RE.search(text)
    if storage_match:
        size = int(storage_match.group("size"))
        unit = storage_match.group("unit").lower()
        storage_gb = size * 1024 if unit in ("tb", "to") else size

    codes = [m.group(0).upper() for m in _MODEL_CODE_RE.finditer(text)]
    if not codes:
        codes = [
            m.group(0).upper()
            for m in _SIMPLE_MODEL_RE.finditer(text)
            if not re.fullmatch(r"\d+(?:GB|TB|ML|KG|MG|OZ|LB)", m.group(0), re.I)
        ]
    # 중복 제거 및 순서 보존
    codes = list(dict.fromkeys(codes))

    gtin_match = _GTIN_RE.search(text)
    gtin = gtin_match.group(0) if gtin_match else None

    return NormalizedSpec(
        raw_text=text,
        base_unit=base_unit,
        unit_measure=unit_measure,
        pack_count=pack_count,
        bundle_count=bundle_count,
        total_base_quantity=total_base,
        storage_gb=storage_gb,
        model_codes=codes,
        gtin=gtin,
    )


def specs_compatible(expected: NormalizedSpec, candidate: NormalizedSpec) -> tuple[bool, list[str]]:
    """두 상품 규격이 동일 비교 대상인지 판정한다 (DATA_SOURCES.md: 12개 -> 6개 변경 시 탈락)."""
    reasons: list[str] = []
    if expected.gtin and candidate.gtin and expected.gtin != candidate.gtin:
        reasons.append(f"GTIN 불일치 ({candidate.gtin} != {expected.gtin})")
    if expected.model_codes and candidate.model_codes:
        exp_norm = {re.sub(r"[\s\-_]+", "", c).upper() for c in expected.model_codes}
        cand_norm = {re.sub(r"[\s\-_]+", "", c).upper() for c in candidate.model_codes}
        if not (exp_norm & cand_norm):
            reasons.append(f"모델 코드 불일치 ({candidate.model_codes} vs {expected.model_codes})")
    if expected.storage_gb is not None and candidate.storage_gb is not None:
        if expected.storage_gb != candidate.storage_gb:
            reasons.append(f"저장 용량 불일치 ({candidate.storage_gb}GB != {expected.storage_gb}GB)")
    if expected.base_unit and candidate.base_unit and expected.base_unit != candidate.base_unit:
        reasons.append(f"규격 단위 불일치 ({candidate.base_unit} != {expected.base_unit})")
    if expected.unit_measure is not None and candidate.unit_measure is not None:
        if expected.unit_measure != candidate.unit_measure:
            reasons.append(f"개별 규격 불일치 ({candidate.unit_measure} != {expected.unit_measure})")
    if expected.pack_count > 1 and candidate.pack_count != expected.pack_count:
        reasons.append(f"묶음 구성 수량 불일치 ({candidate.pack_count}개 != {expected.pack_count}개)")
    return (len(reasons) == 0), reasons
