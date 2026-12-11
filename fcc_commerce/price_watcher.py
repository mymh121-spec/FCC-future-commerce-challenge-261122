"""가격 추이 기록 및 목표가·도착일 알림 엔진.

thinking.md(구매자 유료 기능: 가격·도착일 알림, 과거 가격 추이 기록)를 SQLAlchemy로 구현한다.
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy import select

from fcc_commerce.repository import CommerceDatabase, PriceAlertRuleRecord, PriceObservationRecord


class TriggeredAlert(BaseModel):
    alert_id: str
    buyer_id: str
    product_key: str
    title: str
    target_krw: int
    observed_krw: int
    savings_vs_target_krw: int
    arrival_days: int | None = None
    message: str


class PriceHistorySummary(BaseModel):
    product_key: str
    observation_count: int
    min_krw: int | None = None
    max_krw: int | None = None
    avg_krw: float | None = None
    latest_krw: int | None = None
    delta_from_min_krw: int | None = None
    is_historical_low: bool = False
    points: list[dict] = Field(default_factory=list)


class PriceWatchEngine:
    """상품 가격·도착일 이력을 누적하고 조건 충족 시 구매자별 알림을 발동한다."""

    def __init__(self, db: CommerceDatabase):
        self.db = db

    def create_alert(
        self,
        *,
        buyer_id: str,
        product_key: str,
        title: str,
        target_krw: int,
        max_arrival_days: int | None = None,
    ) -> PriceAlertRuleRecord:
        if target_krw <= 0:
            raise ValueError("목표 금액은 0원보다 커야 합니다.")
        rule = PriceAlertRuleRecord(
            alert_id=f"alt_{uuid4().hex[:12]}",
            buyer_id=buyer_id,
            product_key=product_key,
            title=title,
            target_krw=target_krw,
            max_arrival_days=max_arrival_days,
            status="ACTIVE",
        )
        with self.db.session() as session:
            session.add(rule)
            session.commit()
            session.refresh(rule)
            return rule

    def cancel_alert(self, *, buyer_id: str, alert_id: str) -> bool:
        with self.db.session() as session:
            rule = session.get(PriceAlertRuleRecord, alert_id)
            if rule is None or rule.buyer_id != buyer_id:
                return False
            rule.status = "CANCELLED"
            session.commit()
            return True

    def record_observation(
        self,
        *,
        product_key: str,
        title: str,
        seller: str,
        total_krw: int,
        amount_minor: int | None = None,
        currency: str = "KRW",
        market: str = "KR",
        arrival_days: int | None = None,
        source_ref: str = "catalog",
        observed_at: datetime | None = None,
    ) -> list[TriggeredAlert]:
        ts = observed_at or datetime.now(timezone.utc)
        obs = PriceObservationRecord(
            product_key=product_key,
            title=title,
            seller=seller,
            market=market.upper(),
            currency=currency.upper(),
            amount_minor=amount_minor if amount_minor is not None else total_krw,
            total_krw=total_krw,
            arrival_days=arrival_days,
            source_ref=source_ref,
            observed_at=ts,
        )
        triggered: list[TriggeredAlert] = []
        with self.db.session() as session:
            session.add(obs)
            rules = session.scalars(
                select(PriceAlertRuleRecord).where(
                    PriceAlertRuleRecord.product_key == product_key,
                    PriceAlertRuleRecord.status == "ACTIVE",
                )
            ).all()
            for rule in rules:
                price_ok = total_krw <= rule.target_krw
                arrival_ok = (
                    rule.max_arrival_days is None
                    or (arrival_days is not None and arrival_days <= rule.max_arrival_days)
                )
                if price_ok and arrival_ok:
                    rule.status = "TRIGGERED"
                    rule.last_triggered_at = ts
                    savings = rule.target_krw - total_krw
                    triggered.append(
                        TriggeredAlert(
                            alert_id=rule.alert_id,
                            buyer_id=rule.buyer_id,
                            product_key=product_key,
                            title=title,
                            target_krw=rule.target_krw,
                            observed_krw=total_krw,
                            savings_vs_target_krw=savings,
                            arrival_days=arrival_days,
                            message=(
                                f"[가격 알림] {title} ({seller}): {total_krw:,}원 도달 "
                                f"(목표 {rule.target_krw:,}원 대비 {savings:,}원 절약)"
                            ),
                        )
                    )
            session.commit()
        return triggered

    def get_history(self, product_key: str) -> PriceHistorySummary:
        with self.db.session() as session:
            rows = session.scalars(
                select(PriceObservationRecord)
                .where(PriceObservationRecord.product_key == product_key)
                .order_by(PriceObservationRecord.observed_at.asc(), PriceObservationRecord.id.asc())
            ).all()
        if not rows:
            return PriceHistorySummary(product_key=product_key, observation_count=0)

        totals = [r.total_krw for r in rows]
        min_v = min(totals)
        max_v = max(totals)
        latest = totals[-1]
        return PriceHistorySummary(
            product_key=product_key,
            observation_count=len(rows),
            min_krw=min_v,
            max_krw=max_v,
            avg_krw=round(sum(totals) / len(totals), 2),
            latest_krw=latest,
            delta_from_min_krw=latest - min_v,
            is_historical_low=(latest == min_v),
            points=[
                {
                    "observed_at": r.observed_at.isoformat(),
                    "seller": r.seller,
                    "market": r.market,
                    "total_krw": r.total_krw,
                    "arrival_days": r.arrival_days,
                }
                for r in rows
            ],
        )
