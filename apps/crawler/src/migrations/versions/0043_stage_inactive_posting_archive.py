"""Stage restorable inactive posting records after active index reconciliation.

Revision ID: 0043
Revises: 0042
"""

from __future__ import annotations

from pathlib import Path

from alembic import op

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None


def upgrade() -> None:
    source = Path(__file__).parent.parent / "sql" / "posting_archive.sql"
    op.execute(source.read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("""
        LOCK TABLE public.job_posting_archive IN ACCESS EXCLUSIVE MODE;
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.job_posting_archive) THEN
                RAISE EXCEPTION 'cannot discard retained posting archive records';
            END IF;
        END;
        $$;
        DROP FUNCTION public.jobseek_stage_inactive_posting_archive(uuid, uuid, integer);
        DROP TABLE public.job_posting_archive;
        ALTER TABLE public.cross_store_reconciliation_run DROP COLUMN active_postings_only;
    """)
