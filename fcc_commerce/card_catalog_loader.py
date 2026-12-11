"""reference_data/kr_card_benefits_2026.json 카드 혜택 카탈로그 로더 및 최신성 감사기."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from pydantic import BaseModel, Field

from fcc_commerce.card_benefits import CardBenefitRule

REFERENCE_DIR = Path(__file__).resolve().parent.parent / "reference_data"


class CatalogAuditItem(BaseModel):
    catalog_name: str
    last_verified_on: date
    next_review_on: date
    needs_review: bool
    expired_rule_ids: list[str] = Field(default_factory=list)
    total_rules: int = 0


class CatalogFreshnessReport(BaseModel):
    checked_on: date
    all_fresh: bool
    catalogs: list[CatalogAuditItem] = Field(default_factory=list)


def load_korean_card_catalog(path: Path | None = None) -> list[CardBenefitRule]:
    target = path or (REFERENCE_DIR / "kr_card_benefits_2026.json")
    raw = json.loads(target.read_text(encoding="utf-8"))
    return [CardBenefitRule(**entry) for entry in raw.get("rules", [])]


def audit_reference_catalogs(*, today: date | None = None) -> CatalogFreshnessReport:
    """reference_data/README.md 기준(다음 확인 예정일·행사 만료일)으로 모든 기준 JSON 자료를 감사한다."""
    ref_day = today or date.today()
    items: list[CatalogAuditItem] = []

    catalog_files = (
        "kr_customs_tariff_2026.json",
        "us_forwarders_2026.json",
        "kr_remote_areas_2026.json",
        "kr_card_benefits_2026.json",
    )
    for fname in catalog_files:
        fpath = REFERENCE_DIR / fname
        if not fpath.is_file():
            continue
        raw = json.loads(fpath.read_text(encoding="utf-8"))
        meta = raw.get("metadata") or {}
        last_v = date.fromisoformat(meta["last_verified_on"])
        next_r = date.fromisoformat(meta["next_review_on"])
        expired_ids: list[str] = []
        rules = raw.get("rules") or []
        for rule in rules:
            vu = rule.get("valid_until")
            if vu and date.fromisoformat(vu) < ref_day:
                expired_ids.append(str(rule["rule_id"]))
        items.append(
            CatalogAuditItem(
                catalog_name=fname,
                last_verified_on=last_v,
                next_review_on=next_r,
                needs_review=(ref_day >= next_r) or bool(expired_ids),
                expired_rule_ids=expired_ids,
                total_rules=len(rules),
            )
        )

    return CatalogFreshnessReport(
        checked_on=ref_day,
        all_fresh=all(not it.needs_review for it in items),
        catalogs=items,
    )
