"""Keep CDC timestamps stable when only the inactive payload representation changes.

Revision ID: 0045
Revises: 0044
"""

from __future__ import annotations

from pathlib import Path

from alembic import op

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None

_SQL = Path(__file__).parent.parent / "sql"


def upgrade() -> None:
    op.execute((_SQL / "posting_payload_cdc.sql").read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute((_SQL / "posting_payload_cdc_rollback.sql").read_text(encoding="utf-8"))
