"""관세청 화물통관진행정보(UNI-PASS) XML 파서 및 개인통관고유부호 상태 관리.

DATA_SOURCES.md(한국 통관 진행 단계)와 thinking.md(개인통관고유부호 갱신·보완 통지)를 구현한다.
개인통관고유부호 실제 식별값은 통관 추적 기록에 저장하지 않고 유효 확인 상태와 만료일만 관리한다.
"""

from __future__ import annotations

import os
from datetime import date, datetime

from defusedxml import ElementTree
from pydantic import BaseModel, Field

from fcc_commerce.models import VerificationStatus, utc_now


class CustomsEvent(BaseModel):
    step_name: str
    processed_at: str | None = None
    office: str | None = None
    shed_name: str | None = None
    notes: str | None = None


class CustomsClearanceStatus(BaseModel):
    cargo_mgmt_no: str | None = None
    mbl_no: str | None = None
    hbl_no: str | None = None
    item_name: str | None = None
    progress_status: str = "미확인"
    clearance_status: str = "미확인"
    arrival_date: str | None = None
    assessed_tax_krw: int | None = None
    supplement_required: bool = False
    supplement_documents: list[str] = Field(default_factory=list)
    supplement_deadline: date | None = None
    events: list[CustomsEvent] = Field(default_factory=list)
    source_ref: str = "관세청 UNI-PASS 화물통관진행정보"
    observed_at: datetime = Field(default_factory=utc_now)
    status: VerificationStatus = VerificationStatus.UNKNOWN


class PcccVerificationRecord(BaseModel):
    """개인통관고유부호(PCCC) 원문 없이 유효 확인 상태와 갱신 예정일만 기록한다."""

    buyer_id: str
    verified_valid: bool
    verified_at: datetime = Field(default_factory=utc_now)
    expires_on: date | None = None
    source_ref: str = "https://unipass.customs.go.kr/csp/persIndex.do"

    def needs_renewal_notice(self, *, today: date | None = None, warn_days: int = 30) -> tuple[bool, str]:
        ref = today or date.today()
        if not self.verified_valid:
            return True, "개인통관고유부호 유효 상태가 확인되지 않았습니다. UNI-PASS에서 확인해 주세요."
        if self.expires_on is None:
            return False, "유효 확인 완료 (갱신 만료일 정보 미등록)."
        remaining = (self.expires_on - ref).days
        if remaining < 0:
            return True, f"개인통관고유부호가 {abs(remaining)}일 전 만료되었습니다. UNI-PASS에서 갱신하세요."
        if remaining <= warn_days:
            return True, f"개인통관고유부호 만료까지 {remaining}일 남았습니다 ({self.expires_on}). 미리 갱신하세요."
        return False, f"유효함 (만료 예정일 {self.expires_on}, {remaining}일 남음)."


def parse_unipass_cargo_xml(xml_text: str) -> CustomsClearanceStatus:
    """관세청 UNI-PASS 화물통관진행정보 XML 응답을 구조화한다."""
    root = ElementTree.fromstring(xml_text)
    t_cnt_text = root.findtext(".//tCnt") or "0"
    if int(t_cnt_text.strip() or "0") == 0:
        return CustomsClearanceStatus(status=VerificationStatus.UNKNOWN)

    summary = root.find(".//cargCsclPrgsInfoQryVo")
    if summary is None:
        return CustomsClearanceStatus(status=VerificationStatus.UNKNOWN)

    progress = (summary.findtext("prgsStts") or "미확인").strip()
    clearance = (summary.findtext("csclPrgsStts") or "미확인").strip()

    events: list[CustomsEvent] = []
    supplement_required = False
    supplement_docs: list[str] = []

    for detail in root.findall(".//cargCsclPrgsInfoDtlQryVo"):
        step = (detail.findtext("cargTrcnRelaBsopTpcd") or "").strip()
        proc_dt = (detail.findtext("prcsDttm") or "").strip() or None
        shed = (detail.findtext("shedNm") or "").strip() or None
        note = (detail.findtext("rlbrCn") or detail.findtext("dclrNo") or "").strip() or None
        events.append(CustomsEvent(step_name=step, processed_at=proc_dt, shed_name=shed, notes=note))
        joined = f"{step} {note or ''}"
        if any(kw in joined for kw in ("보완", "심사보류", "서류제출", "통관보류")):
            supplement_required = True
            if note and note not in supplement_docs:
                supplement_docs.append(note)

    if any(kw in f"{progress} {clearance}" for kw in ("보완", "보류")):
        supplement_required = True
        if not supplement_docs:
            supplement_docs.append("구매 영수증 및 사유서(신고인/관세사 통지 확인 필요)")

    return CustomsClearanceStatus(
        cargo_mgmt_no=(summary.findtext("cargMtNo") or "").strip() or None,
        mbl_no=(summary.findtext("mblNo") or "").strip() or None,
        hbl_no=(summary.findtext("hblNo") or "").strip() or None,
        item_name=(summary.findtext("prnm") or "").strip() or None,
        progress_status=progress,
        clearance_status=clearance,
        arrival_date=(summary.findtext("etprDt") or "").strip() or None,
        supplement_required=supplement_required,
        supplement_documents=supplement_docs,
        events=events,
        status=VerificationStatus.SOURCE_CONFIRMED,
    )


def query_unipass_cargo(
    *,
    hbl_no: str | None = None,
    mbl_no: str | None = None,
    cargo_mgmt_no: str | None = None,
    bl_year: int | None = None,
    api_key: str | None = None,
    fetcher=None,
) -> CustomsClearanceStatus:
    """관세청 화물통관진행정보 OpenAPI를 호출한다. 키가 없으면 미확인 상태를 반환한다."""
    key = api_key or os.getenv("UNIPASS_API_KEY")
    if not key:
        return CustomsClearanceStatus(
            cargo_mgmt_no=cargo_mgmt_no,
            mbl_no=mbl_no,
            hbl_no=hbl_no,
            status=VerificationStatus.UNKNOWN,
        )

    url = "https://unipass.customs.go.kr:38010/ext/rest/cargCsclPrgsInfoQry/retrieveCargCsclPrgsInfo"
    params: dict[str, str] = {"crkyCn": key}
    if cargo_mgmt_no:
        params["cargMtNo"] = cargo_mgmt_no
    else:
        if hbl_no:
            params["hblNo"] = hbl_no
        if mbl_no:
            params["mblNo"] = mbl_no
        params["blYy"] = str(bl_year or date.today().year)

    if fetcher is not None:
        xml_text = fetcher(url, params)
    else:
        import httpx

        with httpx.Client(timeout=12.0) as client:
            resp = client.get(url, params=params)
            resp.raise_for_status()
            xml_text = resp.text
    return parse_unipass_cargo_xml(xml_text)
