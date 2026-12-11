"""해외 특송(DHL·FedEx·UPS) → 관세청 UNI-PASS 통관 → 국내 택배(CJ·우체국·한진) 통합 배송 추적 타임라인."""

from __future__ import annotations

import re

from pydantic import BaseModel, Field

from fcc_commerce.customs_unipass import CustomsClearanceStatus


class TrackingMilestone(BaseModel):
    stage: str  # intl_dispatch | customs_clearance | kr_last_mile | delivered | exception
    carrier: str
    status_label: str
    location: str = ""
    timestamp: str | None = None
    requires_action: bool = False
    action_note: str | None = None


class UnifiedShipmentTimeline(BaseModel):
    order_id: str
    intl_carrier: str | None = None
    intl_tracking_no: str | None = None
    kr_carrier: str | None = None
    kr_tracking_no: str | None = None
    current_stage: str
    needs_buyer_action: bool = False
    action_prompts: list[str] = Field(default_factory=list)
    milestones: list[TrackingMilestone] = Field(default_factory=list)


def detect_carrier(tracking_no: str) -> str:
    """운송장 번호 형식으로 국내/해외 주요 택배·특송사를 판별한다."""
    clean = re.sub(r"[\s\-]", "", tracking_no).upper()
    if clean.startswith("1Z") and len(clean) == 18:
        return "UPS"
    if re.fullmatch(r"E[A-Z]\d{9}[A-Z]{2}", clean):
        return "EMS_KRPOST"
    if re.fullmatch(r"\d{10}", clean):
        return "DHL"
    if re.fullmatch(r"\d{13}", clean):
        return "KR_POST"
    if re.fullmatch(r"\d{12}", clean):
        return "CJ_LOGISTICS_OR_FEDEX"
    if re.fullmatch(r"\d{14,15}", clean):
        return "FEDEX"
    return "UNKNOWN_CARRIER"


def build_unified_shipment_timeline(
    *,
    order_id: str,
    intl_tracking_no: str | None = None,
    intl_carrier: str | None = None,
    intl_events: list[dict[str, str]] | None = None,
    customs: CustomsClearanceStatus | None = None,
    kr_tracking_no: str | None = None,
    kr_carrier: str | None = None,
    kr_events: list[dict[str, str]] | None = None,
) -> UnifiedShipmentTimeline:
    """해외 특송 → 한국 수입 통관 → 국내 최종 택배 인계까지 단일 시계열 타임라인으로 병합한다."""
    milestones: list[TrackingMilestone] = []
    prompts: list[str] = []

    resolved_intl = intl_carrier or (detect_carrier(intl_tracking_no) if intl_tracking_no else None)
    resolved_kr = kr_carrier or (detect_carrier(kr_tracking_no) if kr_tracking_no else None)

    for ev in intl_events or []:
        milestones.append(
            TrackingMilestone(
                stage="intl_dispatch",
                carrier=resolved_intl or "INTL_CARRIER",
                status_label=ev.get("status", "해외 발송 처리"),
                location=ev.get("location", ""),
                timestamp=ev.get("timestamp"),
            )
        )

    if customs is not None:
        if customs.supplement_required:
            note = "; ".join(customs.supplement_documents) or "통관 보완 서류 제출 필요"
            prompts.append(f"관세청 통관 보완 필요: {note}")
        for cev in customs.events:
            is_hold = any(kw in f"{cev.step_name} {cev.notes or ''}" for kw in ("보류", "보완", "서류"))
            milestones.append(
                TrackingMilestone(
                    stage="exception" if is_hold else "customs_clearance",
                    carrier="UNI-PASS",
                    status_label=cev.step_name or customs.progress_status,
                    location=cev.shed_name or cev.office or "인천세관",
                    timestamp=cev.processed_at,
                    requires_action=is_hold,
                    action_note=cev.notes if is_hold else None,
                )
            )
        if not customs.events:
            milestones.append(
                TrackingMilestone(
                    stage="exception" if customs.supplement_required else "customs_clearance",
                    carrier="UNI-PASS",
                    status_label=customs.clearance_status or customs.progress_status,
                    location="한국 세관",
                    requires_action=customs.supplement_required,
                    action_note="; ".join(customs.supplement_documents) if customs.supplement_required else None,
                )
            )

    for kev in kr_events or []:
        st_label = kev.get("status", "국내 배송 중")
        stage = "delivered" if any(k in st_label for k in ("배달완료", "배송완료", "수령완료")) else "kr_last_mile"
        milestones.append(
            TrackingMilestone(
                stage=stage,
                carrier=resolved_kr or "KR_COURIER",
                status_label=st_label,
                location=kev.get("location", ""),
                timestamp=kev.get("timestamp"),
            )
        )

    if any(m.stage == "delivered" for m in milestones):
        current = "delivered"
    elif prompts or any(m.stage == "exception" for m in milestones):
        current = "customs_action_required"
    elif any(m.stage == "kr_last_mile" for m in milestones):
        current = "kr_last_mile"
    elif any(m.stage == "customs_clearance" for m in milestones):
        current = "customs_clearance"
    elif milestones:
        current = "intl_dispatch"
    else:
        current = "preparing"

    return UnifiedShipmentTimeline(
        order_id=order_id,
        intl_carrier=resolved_intl,
        intl_tracking_no=intl_tracking_no,
        kr_carrier=resolved_kr,
        kr_tracking_no=kr_tracking_no,
        current_stage=current,
        needs_buyer_action=bool(prompts),
        action_prompts=prompts,
        milestones=milestones,
    )
