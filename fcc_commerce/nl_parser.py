"""한국어 자연어 구매 요청을 구조화된 PurchaseRequest로 파싱한다.

예: "생수 두 묶음을 금요일까지 2만 원 안에서 사줘"
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from fcc_commerce.models import PointPolicy, PurchaseConstraints
from fcc_commerce.unit_normalizer import NormalizedSpec, normalize_product_spec

KST = ZoneInfo("Asia/Seoul")

_KO_NUMBERS: dict[str, int] = {
    "한": 1,
    "하나": 1,
    "두": 2,
    "둘": 2,
    "세": 3,
    "셋": 3,
    "네": 4,
    "넷": 4,
    "다섯": 5,
    "여섯": 6,
    "일곱": 7,
    "여덟": 8,
    "아홉": 9,
    "열": 10,
}

_WEEKDAYS: dict[str, int] = {
    "월": 0,
    "화": 1,
    "수": 2,
    "목": 3,
    "금": 4,
    "토": 5,
    "일": 6,
}

_MARKET_HINTS: dict[str, tuple[str, ...]] = {
    "KR": ("한국에서", "국내에서", "한국 판매처", "국내 판매처"),
    "US": ("미국", "아마존", "미국 직구"),
    "JP": ("일본", "라쿠텐", "일본 직구"),
    "CN": ("중국", "알리", "알리익스프레스", "중국 직구"),
    "GB": ("영국",),
    "DE": ("독일",),
    "FR": ("프랑스",),
    "IT": ("이탈리아",),
    "ES": ("스페인",),
    "AU": ("호주",),
    "TW": ("대만",),
    "ALL": ("전체 국가", "전세계", "글로벌", "해외 포함"),
    "OVERSEAS": ("해외 직구", "해외직구", "직구"),
}

_ONE_OFF_RE = re.compile(r"이번에는\s*다른\s*걸?로|이번\s*회차.*변경|이번만\s*다른|건너뛰고\s*다른")
_BUDGET_PREFIX = r"(?:\b(?:총|예산)\s*)?"
_BUDGET_SUFFIX = r"\s*(?:안에서|이내로?|이하로?|까지|한도|예산|에(?=\s|$))?"
_BUDGET_MAN_RE = re.compile(
    _BUDGET_PREFIX + r"(?P<man>\d+(?:\.\d+)?)\s*만\s*(?:(?P<chon>\d+)\s*천)?\s*원?" + _BUDGET_SUFFIX
)
_BUDGET_WON_RE = re.compile(_BUDGET_PREFIX + r"(?P<won>\d{1,3}(?:,\d{3})+|\d{4,})\s*원" + _BUDGET_SUFFIX)
_QTY_KO_RE = re.compile(r"(?P<word>한|두|세|네|다섯|여섯|일곱|여덟|아홉|열)\s*(?P<unit>묶음|박스|세트|개|병|팩|통|캔)")
_QTY_NUM_RE = re.compile(r"(?P<num>\d+)\s*(?P<unit>묶음|박스|세트|개|병|팩|통|캔)")
_ISO_DATE_RE = re.compile(r"(?P<y>\d{4})[-./](?P<m>\d{1,2})[-./](?P<d>\d{1,2})")
_MD_DATE_RE = re.compile(r"(?P<m>\d{1,2})\s*월\s*(?P<d>\d{1,2})\s*일")
_WEEKDAY_RE = re.compile(r"(?P<prefix>이번\s*주|다음\s*주)?\s*(?P<day>[월화수목금토일])요일\s*(?:까지|전까지|안에)?")
_IN_DAYS_RE = re.compile(r"(?P<days>\d+)\s*일\s*(?:안에|이내|후까지|까지)")


class ParsedPurchaseRequest(BaseModel):
    raw_text: str
    keyword: str
    requested_quantity: int = 1
    quantity_unit: str | None = None
    spec: NormalizedSpec
    budget_krw: int | None = None
    deadline_kr: datetime | None = None
    deadline_source_text: str | None = None
    markets: list[str] = Field(default_factory=lambda: ["KR"])
    # 기본값 KR과 사용자가 지정한 국가를 구분해 검색 화면의 기존 선택을 보존한다.
    market_hint: str | None = Field(default=None, exclude=True)
    priority: str = "가격 우선"
    point_policy: PointPolicy = PointPolicy.UNSPECIFIED
    direct_selection_required: bool = True
    one_off_override: bool = False
    ambiguity_questions: list[str] = Field(default_factory=list)

    def to_constraints(self, *, now: datetime | None = None, max_points_krw: int = 0) -> PurchaseConstraints:
        return PurchaseConstraints(
            budget_krw=self.budget_krw,
            max_points_krw=max_points_krw,
            deadline_kr=self.deadline_kr,
            priority=self.priority,
            point_policy=self.point_policy,
            required_unit=self.spec.base_unit,
            min_normalized_quantity=self.spec.total_base_quantity,
            now=now or datetime.now(KST),
        )


def _resolve_deadline(text: str, now_kst: datetime) -> tuple[datetime | None, str | None, str]:
    end_of_day = lambda d: d.replace(hour=23, minute=59, second=59, microsecond=0)  # noqa: E731

    if m := _ISO_DATE_RE.search(text):
        dt = datetime(int(m["y"]), int(m["m"]), int(m["d"]), 23, 59, 59, tzinfo=KST)
        return dt, m.group(0), text[: m.start()] + " " + text[m.end() :]

    if m := _MD_DATE_RE.search(text):
        month, day = int(m["m"]), int(m["d"])
        year = now_kst.year
        dt = datetime(year, month, day, 23, 59, 59, tzinfo=KST)
        if dt < now_kst:
            dt = datetime(year + 1, month, day, 23, 59, 59, tzinfo=KST)
        return dt, m.group(0), text[: m.start()] + " " + text[m.end() :]

    if m := _IN_DAYS_RE.search(text):
        days = int(m["days"])
        dt = end_of_day(now_kst + timedelta(days=days))
        return dt, m.group(0), text[: m.start()] + " " + text[m.end() :]

    if m := _WEEKDAY_RE.search(text):
        target_wd = _WEEKDAYS[m["day"]]
        delta = (target_wd - now_kst.weekday()) % 7
        prefix = (m["prefix"] or "").replace(" ", "")
        if prefix == "다음주":
            delta = (7 - now_kst.weekday()) + target_wd
        elif delta == 0 and prefix != "이번주":
            delta = 7
        dt = end_of_day(now_kst + timedelta(days=delta))
        return dt, m.group(0).strip(), text[: m.start()] + " " + text[m.end() :]

    for token, offset in (("오늘", 0), ("내일", 1), ("모레", 2)):
        pat = re.compile(rf"{token}\s*(?:까지|안에|이내)?")
        if m := pat.search(text):
            dt = end_of_day(now_kst + timedelta(days=offset))
            return dt, m.group(0).strip(), text[: m.start()] + " " + text[m.end() :]

    return None, None, text


def parse_purchase_request(text: str, *, now: datetime | None = None) -> ParsedPurchaseRequest:
    """자연어 한국어 구매 요청에서 상품·규격·수량·예산·기한·선호·일회성 변경을 추출한다."""
    normalized = " ".join(unicodedata.normalize("NFKC", text).split())
    now_kst = (now or datetime.now(KST)).astimezone(KST)
    working = normalized

    one_off = bool(_ONE_OFF_RE.search(working))

    # 1. 예산 추출
    budget_krw: int | None = None
    if m := _BUDGET_MAN_RE.search(working):
        man = float(m.group("man"))
        chon = int(m.group("chon") or 0)
        budget_krw = int(round(man * 10_000)) + chon * 1_000
        working = working[: m.start()] + " " + working[m.end() :]
    elif m := _BUDGET_WON_RE.search(working):
        budget_krw = int(m.group("won").replace(",", ""))
        working = working[: m.start()] + " " + working[m.end() :]

    # 2. 상대 날짜 / 수령 기한 해석 (Asia/Seoul)
    deadline_kr, deadline_src, working = _resolve_deadline(working, now_kst)

    # 3. 수량 및 묶음 단위 추출
    requested_qty = 1
    qty_unit: str | None = None
    if m := _QTY_KO_RE.search(working):
        requested_qty = _KO_NUMBERS[m.group("word")]
        qty_unit = m.group("unit")
        working = working[: m.start()] + " " + working[m.end() :]
    elif m := _QTY_NUM_RE.search(working):
        requested_qty = int(m.group("num"))
        qty_unit = m.group("unit")
        # 2L x 6병, 10개입 같은 포장 규격은 검색어에 남긴다.
        standalone_count = qty_unit == "개" and not re.search(r"[xX×*]\s*$", working[: m.start()])
        if qty_unit in ("묶음", "박스", "세트") or (standalone_count and not working[m.end() :].startswith("입")):
            working = working[: m.start()] + " " + working[m.end() :]

    # 4. 시장 힌트
    markets: list[str] = []
    for code, hints in _MARKET_HINTS.items():
        for hint in hints:
            if hint in working:
                if code not in markets:
                    markets.append(code)
                working = working.replace(hint, " ")

    # 5. 포인트 정책 & 우선순위
    point_policy = PointPolicy.UNSPECIFIED
    if re.search(r"포인트\s*(?:아끼|보존|쓰지\s*말|사용\s*안)", working):
        point_policy = PointPolicy.PRESERVE
    elif re.search(r"포인트\s*(?:써서|사용|최대|다\s*써)|현금\s*(?:최소|아끼)", working):
        point_policy = PointPolicy.MINIMIZE_CASH

    priority = "도착일 우선" if re.search(r"빠른\s*배송|빨리|특급|도착일\s*우선|급해", working) else "가격 우선"

    # 6. 서술어·조사 정리해 핵심 상품 키워드 추출
    cleaned = re.sub(
        r"(?:포인트\s*(?:아끼고|보존하고|써서|사용해서|쓰지\s*말고)|현금\s*최소화로|빠른\s*배송으로|도착일\s*우선으로)",
        " ",
        working,
    )
    cleaned = re.sub(
        r"(?:사줘|사\s*줘|구매해\s*줘|구매해줘|주문해\s*줘|주문해줘|찾아\s*줘|찾아줘|비교해\s*줘|비교해줘|알려\s*줘|구해줘)$",
        "",
        cleaned.strip(),
    )
    cleaned = re.sub(r"\b(?:을|를|은|는|이|가|로|으로|에서|까지|안에서|이내|이하)\b", " ", cleaned)
    cleaned = re.sub(r"(?:을|를|으로)$", "", cleaned.strip())
    keyword = " ".join(cleaned.split()) or normalized

    spec = normalize_product_spec(normalized, requested_quantity=requested_qty)

    # 7. 규격 모호성 질문 생성 (README.md: "한 묶음에 몇 병인지에 따라 후보가 달라지면 규격을 확인한다")
    questions: list[str] = []
    if qty_unit in ("묶음", "박스", "세트") and spec.unit_measure is None and spec.pack_count == 1:
        questions.append(
            f"'{keyword}' 한 {qty_unit}당 규격·구성 수량(예: 2L×6병 vs 500ml×20병)을 확인해 주세요."
        )
    if one_off:
        questions.append("이번 회차 자동 실행을 보류했습니다. 대체 후보 중 선택할 상품을 골라 주세요.")

    return ParsedPurchaseRequest(
        raw_text=normalized,
        keyword=keyword,
        requested_quantity=requested_qty,
        quantity_unit=qty_unit,
        spec=spec,
        budget_krw=budget_krw,
        deadline_kr=deadline_kr,
        deadline_source_text=deadline_src,
        markets=markets or ["KR"],
        market_hint=markets[0] if len(markets) == 1 else None,
        priority=priority,
        point_policy=point_policy,
        direct_selection_required=True,
        one_off_override=one_off,
        ambiguity_questions=questions,
    )
