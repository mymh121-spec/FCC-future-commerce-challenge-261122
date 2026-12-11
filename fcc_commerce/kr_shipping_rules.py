"""한국 국내 배송 도서산간 추가배송비(remote_area_surcharge) 및 주문 마감(order_cutoff_at) 도착일 계산기.

architecture.md(국내 배송 필드):
- domestic_shipping_fee, remote_area_surcharge, order_cutoff_at, arrival_at_kr_from, arrival_at_kr_to
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from fcc_commerce.models import VerificationStatus

KST = ZoneInfo("Asia/Seoul")
REFERENCE_DIR = Path(__file__).resolve().parent.parent / "reference_data"


@lru_cache(maxsize=2)
def load_remote_area_table() -> dict[str, Any]:
    return json.loads((REFERENCE_DIR / "kr_remote_areas_2026.json").read_text(encoding="utf-8"))


class KrShippingEstimate(BaseModel):
    postal_code: str
    is_remote_area: bool
    zone_label: str
    base_shipping_krw: int
    remote_area_surcharge_krw: int
    total_shipping_krw: int
    same_day_dispatch: bool
    dispatch_date_kst: date
    arrival_kr_from: datetime
    arrival_kr_to: datetime
    status: VerificationStatus = VerificationStatus.ESTIMATED
    note: str = ""


def _parse_cutoff(cutoff_hhmm: str) -> time:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", cutoff_hhmm.strip())
    if not m:
        raise ValueError("주문 마감 시각은 HH:MM 형식이어야 합니다 (예: 15:00).")
    hour, minute = int(m.group(1)), int(m.group(2))
    return time(hour=hour, minute=minute)


def _is_business_day(d: date, holidays: set[str]) -> bool:
    return d.weekday() < 5 and d.isoformat() not in holidays


def _next_business_day(d: date, holidays: set[str], *, include_self: bool) -> date:
    cur = d if include_self else d + timedelta(days=1)
    while not _is_business_day(cur, holidays):
        cur += timedelta(days=1)
    return cur


def _add_business_days(start: date, business_days: int, holidays: set[str]) -> date:
    cur = start
    added = 0
    while added < business_days:
        cur += timedelta(days=1)
        if _is_business_day(cur, holidays):
            added += 1
    return cur


def lookup_remote_zone(postal_code: str) -> tuple[bool, str, int, int]:
    """5자리 한국 우편번호가 제주·도서산간 지역인지 판정해 (여부, 지역명, 추가비, 추가일수)를 반환한다."""
    cleaned = postal_code.strip()
    if not re.fullmatch(r"\d{5}", cleaned):
        raise ValueError("한국 우편번호는 5자리 숫자여야 합니다.")
    num = int(cleaned)
    table = load_remote_area_table()
    for zone in table["remote_zones"]:
        for start, end in zone["zip_ranges"]:
            if start <= num <= end:
                return True, zone["label"], int(zone["default_surcharge_krw"]), int(zone["extra_transit_days"])
    return False, "일반 내륙 지역", 0, 0


def estimate_kr_domestic_shipping(
    *,
    postal_code: str,
    base_shipping_krw: int = 3000,
    free_shipping_threshold_krw: int | None = None,
    item_subtotal_krw: int = 0,
    cutoff_kst: str = "15:00",
    transit_business_days: tuple[int, int] = (1, 2),
    now: datetime | None = None,
) -> KrShippingEstimate:
    """우편번호·무료배송 조건·주문 마감 시각·주말/공휴일을 반영해 한국 배송비와 수령 예정 범위를 계산한다."""
    now_kst = (now or datetime.now(KST)).astimezone(KST)
    table = load_remote_area_table()
    holidays = set(table.get("kr_public_holidays_2026") or [])

    is_remote, zone_label, surcharge, extra_days = lookup_remote_zone(postal_code)
    effective_base = (
        0
        if (free_shipping_threshold_krw is not None and item_subtotal_krw >= free_shipping_threshold_krw)
        else base_shipping_krw
    )
    total_ship = effective_base + surcharge

    cutoff = _parse_cutoff(cutoff_kst)
    today = now_kst.date()
    same_day = _is_business_day(today, holidays) and now_kst.time() <= cutoff
    dispatch_date = today if same_day else _next_business_day(today, holidays, include_self=False)

    min_days = max(1, transit_business_days[0] + extra_days)
    max_days = max(min_days, transit_business_days[1] + extra_days)
    arr_from_date = _add_business_days(dispatch_date, min_days, holidays)
    arr_to_date = _add_business_days(dispatch_date, max_days, holidays)

    arr_from = datetime.combine(arr_from_date, time(9, 0), tzinfo=KST)
    arr_to = datetime.combine(arr_to_date, time(21, 0), tzinfo=KST)

    note = (
        f"{zone_label} 도서산간 추가비 +{surcharge:,}원 / +{extra_days}영업일 반영"
        if is_remote
        else f"일반 배송 ({'당일 출고 가능' if same_day else '익영업일 출고'})"
    )
    return KrShippingEstimate(
        postal_code=postal_code.strip(),
        is_remote_area=is_remote,
        zone_label=zone_label,
        base_shipping_krw=effective_base,
        remote_area_surcharge_krw=surcharge,
        total_shipping_krw=total_ship,
        same_day_dispatch=same_day,
        dispatch_date_kst=dispatch_date,
        arrival_kr_from=arr_from,
        arrival_kr_to=arr_to,
        note=note,
    )
