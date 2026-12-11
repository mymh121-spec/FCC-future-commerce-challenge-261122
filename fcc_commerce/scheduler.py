"""내구성 장기 워크플로 스케줄러(반복 구매 회차 실행·목표가 감시·통관 보완 리마인더).

- SQLAlchemy `scheduled_jobs` 테이블에 작업을 영구 저장해 프로세스 재시작·장애 후에도 유실 없이 재개한다.
- 실패 시 지수 백오프로 재시도(`RETRY_WAIT`)하고 최대 시도 초과 시 `DEAD_LETTER`로 격리한다.
- APScheduler가 설치된 환경에서는 백그라운드 인터벌 실행 브리지(`attach_apscheduler`)를 즉시 연결할 수 있다.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy import select

from fcc_commerce.customs_unipass import PcccVerificationRecord
from fcc_commerce.order_engine import LiveQuoteCheck, OrderWorkflowEngine
from fcc_commerce.pg_adapters import MockPaymentGateway, PaymentGateway
from fcc_commerce.price_watcher import PriceWatchEngine
from fcc_commerce.repository import CommerceDatabase, RecurringPlanRecord, ScheduledJobRecord

try:
    from apscheduler.schedulers.background import BackgroundScheduler as _BackgroundScheduler  # type: ignore[import-not-found]
except ImportError:
    _BackgroundScheduler = None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


class JobExecutionRecord(BaseModel):
    job_id: str
    job_type: str
    target_ref: str
    status: str
    attempts: int
    summary: str
    next_job_id: str | None = None


class SchedulerTickSummary(BaseModel):
    tick_at: datetime
    processed_count: int = 0
    succeeded_count: int = 0
    retried_count: int = 0
    dead_letter_count: int = 0
    apscheduler_available: bool = _BackgroundScheduler is not None
    results: list[JobExecutionRecord] = Field(default_factory=list)


class DurableCommerceScheduler:
    """SQLAlchemy 기반 내구성 작업 스케줄러 (반복 구매 · 가격 알림 · 통관 리마인더)."""

    def __init__(self, db: CommerceDatabase):
        self.db = db
        self.order_engine = OrderWorkflowEngine(db)
        self.price_watcher = PriceWatchEngine(db)

    def enqueue_job(
        self,
        *,
        job_type: str,
        buyer_id: str,
        target_ref: str,
        run_at: datetime,
        payload: dict[str, Any] | None = None,
        max_attempts: int = 3,
    ) -> ScheduledJobRecord:
        job = ScheduledJobRecord(
            job_id=f"job_{uuid4().hex[:12]}",
            job_type=job_type,
            buyer_id=buyer_id,
            target_ref=target_ref,
            run_at=_ensure_aware(run_at),
            status="PENDING",
            attempts=0,
            max_attempts=max(1, max_attempts),
            payload_json=json.dumps(payload or {}, ensure_ascii=False, default=str),
        )
        with self.db.session() as session:
            session.add(job)
            session.commit()
            session.refresh(job)
            return job

    def cancel_job(self, *, buyer_id: str, job_id: str) -> bool:
        with self.db.session() as session:
            job = session.get(ScheduledJobRecord, job_id)
            if job is None or job.buyer_id != buyer_id or job.status not in ("PENDING", "RETRY_WAIT"):
                return False
            job.status = "CANCELLED"
            session.commit()
            return True

    def list_jobs(self, *, buyer_id: str | None = None, status: str | None = None) -> list[ScheduledJobRecord]:
        with self.db.session() as session:
            stmt = select(ScheduledJobRecord).order_by(ScheduledJobRecord.run_at.asc())
            if buyer_id is not None:
                stmt = stmt.where(ScheduledJobRecord.buyer_id == buyer_id)
            if status is not None:
                stmt = stmt.where(ScheduledJobRecord.status == status)
            return list(session.scalars(stmt).all())

    def _run_recurring_job(
        self,
        job: ScheduledJobRecord,
        payload: dict[str, Any],
        *,
        now: datetime,
        pg: PaymentGateway,
        quote_resolver: Callable[[RecurringPlanRecord], LiveQuoteCheck] | None,
    ) -> tuple[str, dict[str, Any], datetime | None]:
        with self.db.session() as session:
            plan = session.get(RecurringPlanRecord, job.target_ref)
            if plan is None or plan.buyer_id != job.buyer_id:
                raise ValueError(f"반복 구매 플랜을 찾을 수 없습니다: {job.target_ref}")
            expected_version = int(payload.get("expected_version", plan.approval_version))
            interval_days = plan.interval_days

        if quote_resolver is not None:
            live_quote = quote_resolver(plan)
        else:
            amt = int(payload.get("current_total_krw", plan.max_krw_per_cycle))
            live_quote = LiveQuoteCheck(current_amount_minor=amt, current_total_krw=amt)

        outcome = self.order_engine.execute_recurring_cycle(
            buyer_id=job.buyer_id,
            plan_id=job.target_ref,
            expected_version=expected_version,
            live_quote=live_quote,
            pg=pg,
            now=now,
        )
        next_run: datetime | None = None
        if outcome.status == "EXECUTED":
            next_run = now + timedelta(days=interval_days)
        return (
            f"반복 구매 {outcome.cycle_number}회차 결과: {outcome.status} ({outcome.message})",
            outcome.model_dump(mode="json"),
            next_run,
        )

    def _run_price_alert_job(
        self,
        job: ScheduledJobRecord,
        payload: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        triggered = self.price_watcher.record_observation(
            product_key=job.target_ref,
            title=str(payload.get("title") or job.target_ref),
            seller=str(payload.get("seller") or "모니터링 판매처"),
            total_krw=int(payload["observed_krw"]),
            arrival_days=payload.get("arrival_days"),
        )
        msgs = [a.message for a in triggered]
        return (
            f"가격 관측 완료 ({int(payload['observed_krw']):,}원, 알림 {len(triggered)}건 발송)",
            {"triggered_count": len(triggered), "messages": msgs},
        )

    def _run_customs_reminder_job(
        self,
        job: ScheduledJobRecord,
        payload: dict[str, Any],
        *,
        now: datetime,
    ) -> tuple[str, dict[str, Any]]:
        notices: list[str] = []
        if payload.get("pccc_expires_on"):
            rec = PcccVerificationRecord(
                buyer_id=job.buyer_id,
                verified_valid=bool(payload.get("pccc_verified_valid", True)),
                expires_on=date.fromisoformat(str(payload["pccc_expires_on"])),
            )
            needs_notice, msg = rec.needs_renewal_notice(today=now.date())
            if needs_notice:
                notices.append(msg)
        if payload.get("supplement_due_date"):
            due = date.fromisoformat(str(payload["supplement_due_date"]))
            rem = (due - now.date()).days
            notices.append(
                f"통관 보완 서류 제출 기한({due.isoformat()}) D-{max(0, rem)}: 구매영수증·결제내역을 확인하세요."
            )
        summary = " / ".join(notices) if notices else "만료 임박 통관·개인통관고유부호 리마인더 없음"
        return summary, {"notices": notices}

    def run_due_jobs(
        self,
        *,
        now: datetime | None = None,
        pg: PaymentGateway | None = None,
        quote_resolver: Callable[[RecurringPlanRecord], LiveQuoteCheck] | None = None,
    ) -> SchedulerTickSummary:
        """현재 시각 기준으로 도래한 대기/재시도 작업을 실행하고 결과를 영구 기록한다."""
        ts = _ensure_aware(now or _utc_now())
        gateway = pg or MockPaymentGateway()

        with self.db.session() as session:
            due_ids = [
                j.job_id
                for j in session.scalars(
                    select(ScheduledJobRecord)
                    .where(
                        ScheduledJobRecord.status.in_(("PENDING", "RETRY_WAIT")),
                        ScheduledJobRecord.run_at <= ts,
                    )
                    .order_by(ScheduledJobRecord.run_at.asc())
                ).all()
            ]

        summary = SchedulerTickSummary(tick_at=ts)
        for job_id in due_ids:
            with self.db.session() as session:
                job = session.get(ScheduledJobRecord, job_id)
                if job is None or job.status not in ("PENDING", "RETRY_WAIT"):
                    continue
                job.status = "RUNNING"
                job.attempts += 1
                session.commit()
                session.refresh(job)
                payload = json.loads(job.payload_json or "{}")

            summary.processed_count += 1
            next_job_id: str | None = None
            try:
                if job.job_type == "RECURRING_CYCLE":
                    msg, res_dict, next_run = self._run_recurring_job(
                        job,
                        payload,
                        now=ts,
                        pg=gateway,
                        quote_resolver=quote_resolver,
                    )
                    if next_run is not None:
                        next_payload = dict(payload)
                        next_job = self.enqueue_job(
                            job_type="RECURRING_CYCLE",
                            buyer_id=job.buyer_id,
                            target_ref=job.target_ref,
                            run_at=next_run,
                            payload=next_payload,
                            max_attempts=job.max_attempts,
                        )
                        next_job_id = next_job.job_id
                elif job.job_type == "PRICE_ALERT_SCAN":
                    msg, res_dict = self._run_price_alert_job(job, payload)
                elif job.job_type == "CUSTOMS_SUPPLEMENT_REMINDER":
                    msg, res_dict = self._run_customs_reminder_job(job, payload, now=ts)
                else:
                    raise ValueError(f"지원하지 않는 스케줄 작업 유형: {job.job_type}")

                with self.db.session() as session:
                    done_job = session.get(ScheduledJobRecord, job_id)
                    if done_job is not None:
                        done_job.status = "SUCCEEDED"
                        done_job.last_error = None
                        done_job.result_json = json.dumps(res_dict, ensure_ascii=False, default=str)
                        session.commit()
                summary.succeeded_count += 1
                summary.results.append(
                    JobExecutionRecord(
                        job_id=job_id,
                        job_type=job.job_type,
                        target_ref=job.target_ref,
                        status="SUCCEEDED",
                        attempts=job.attempts,
                        summary=msg,
                        next_job_id=next_job_id,
                    )
                )
            except Exception as exc:
                err_text = str(exc)
                with self.db.session() as session:
                    failed_job = session.get(ScheduledJobRecord, job_id)
                    if failed_job is not None:
                        failed_job.last_error = err_text
                        if failed_job.attempts >= failed_job.max_attempts:
                            failed_job.status = "DEAD_LETTER"
                            final_status = "DEAD_LETTER"
                            summary.dead_letter_count += 1
                        else:
                            failed_job.status = "RETRY_WAIT"
                            backoff_sec = 60 * (2 ** (failed_job.attempts - 1))
                            failed_job.run_at = ts + timedelta(seconds=backoff_sec)
                            final_status = "RETRY_WAIT"
                            summary.retried_count += 1
                        session.commit()
                    else:
                        final_status = "DEAD_LETTER"
                summary.results.append(
                    JobExecutionRecord(
                        job_id=job_id,
                        job_type=job.job_type,
                        target_ref=job.target_ref,
                        status=final_status,
                        attempts=job.attempts,
                        summary=f"실패({final_status}): {err_text}",
                    )
                )
        return summary

    def attach_apscheduler(self, *, interval_seconds: int = 60):
        """APScheduler 설치 환경에서 주기적 `run_due_jobs` 백그라운드 스케줄러를 생성해 반환한다."""
        if _BackgroundScheduler is None:
            raise RuntimeError("apscheduler가 설치되어 있지 않습니다. `pip install '.[scheduler]'`로 설치하세요.")
        sched = _BackgroundScheduler(timezone="UTC")
        sched.add_job(self.run_due_jobs, "interval", seconds=interval_seconds, id="fcc_durable_tick")
        return sched
