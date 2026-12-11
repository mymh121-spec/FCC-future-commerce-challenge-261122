"""초기 통합 스키마 v3 (주문·승인·결제시도·웹훅·배송·환불·반복구매·제휴정산·가격알림·스케줄러·KMS감사).

Revision ID: 0001_initial_v3
Revises:
Create Date: 2026-12-11
"""

from __future__ import annotations

from fcc_commerce.repository import Base

revision = "0001_initial_v3"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:  # pragma: no cover
    from alembic import op

    Base.metadata.create_all(bind=op.get_bind())


def downgrade() -> None:  # pragma: no cover
    from alembic import op

    Base.metadata.drop_all(bind=op.get_bind())
