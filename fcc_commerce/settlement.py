"""구매 확정 제휴 수수료 정산 및 운영 비용 대비 순수익성 리포트 엔진.

thinking.md(수익 모델과 정산 조건):
- 제휴처가 확인한 주문과 취소·부분 환불을 대조해 정산 대상액을 산출하고,
- 확정 수수료에서 데이터 갱신 비용과 운영 비용을 차감해 순수익성을 평가한다.
"""

from __future__ import annotations

import csv
import io

from pydantic import BaseModel, Field
from sqlalchemy import select

from fcc_commerce.repository import AffiliateLedgerRecord, CommerceDatabase


class SellerSettlementRow(BaseModel):
    seller: str
    order_count: int
    gross_krw: int
    refunded_krw: int
    net_gmv_krw: int
    net_commission_krw: int


class SettlementReport(BaseModel):
    total_orders: int
    total_gross_krw: int
    total_refunded_krw: int
    total_net_gmv_krw: int
    total_net_commission_krw: int
    data_refresh_cost_krw: int = 0
    ops_cost_krw: int = 0
    net_profit_krw: int = 0
    is_profitable: bool = False
    by_seller: list[SellerSettlementRow] = Field(default_factory=list)


def generate_settlement_report(
    db: CommerceDatabase,
    *,
    data_refresh_cost_krw: int = 0,
    ops_cost_krw: int = 0,
) -> SettlementReport:
    """SQLAlchemy 제휴 정산 원장을 판매처별로 집계하고 비용 차감 순수익을 산출한다."""
    with db.session() as session:
        rows = list(session.scalars(select(AffiliateLedgerRecord)).all())

    buckets: dict[str, list[AffiliateLedgerRecord]] = {}
    for row in rows:
        buckets.setdefault(row.seller, []).append(row)

    seller_rows: list[SellerSettlementRow] = []
    tot_gross = tot_refund = tot_comm = 0
    for seller in sorted(buckets):
        items = buckets[seller]
        g = sum(x.gross_krw for x in items)
        r = sum(x.refunded_krw for x in items)
        c = sum(x.net_commission_krw for x in items)
        tot_gross += g
        tot_refund += r
        tot_comm += c
        seller_rows.append(
            SellerSettlementRow(
                seller=seller,
                order_count=len(items),
                gross_krw=g,
                refunded_krw=r,
                net_gmv_krw=max(0, g - r),
                net_commission_krw=c,
            )
        )

    net_profit = tot_comm - data_refresh_cost_krw - ops_cost_krw
    return SettlementReport(
        total_orders=len(rows),
        total_gross_krw=tot_gross,
        total_refunded_krw=tot_refund,
        total_net_gmv_krw=max(0, tot_gross - tot_refund),
        total_net_commission_krw=tot_comm,
        data_refresh_cost_krw=data_refresh_cost_krw,
        ops_cost_krw=ops_cost_krw,
        net_profit_krw=net_profit,
        is_profitable=net_profit > 0,
        by_seller=seller_rows,
    )


def export_settlement_csv(report: SettlementReport) -> str:
    """판매처별 정산 명세를 CSV 문자열로 내보낸다."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["seller", "order_count", "gross_krw", "refunded_krw", "net_gmv_krw", "net_commission_krw"])
    for row in report.by_seller:
        writer.writerow(
            [row.seller, row.order_count, row.gross_krw, row.refunded_krw, row.net_gmv_krw, row.net_commission_krw]
        )
    return buf.getvalue()
