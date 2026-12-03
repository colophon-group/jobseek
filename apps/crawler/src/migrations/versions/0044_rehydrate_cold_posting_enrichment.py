"""Restore typed enrichment when an inactive posting relists.

Revision ID: 0044
Revises: 0043
"""

from __future__ import annotations

from pathlib import Path

from alembic import op

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    source = Path(__file__).parent.parent / "sql" / "posting_enrichment_archive.sql"
    op.execute(source.read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("""
        LOCK TABLE public.job_posting IN ACCESS EXCLUSIVE MODE;
        LOCK TABLE public.job_posting_enrichment_archive IN ACCESS EXCLUSIVE MODE;
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.job_posting_enrichment_archive) THEN
                RAISE EXCEPTION 'cannot discard retained cold posting enrichment';
            END IF;
        END;
        $$;
        DROP TRIGGER job_posting_archive_require_uncondensed_enrichment
            ON public.job_posting_archive;
        DROP TRIGGER job_posting_archive_enrichment_consume ON public.job_posting;
        DROP TRIGGER job_posting_archive_enrichment_c_marker ON public.job_posting;
        DROP TRIGGER job_posting_archive_enrichment_b_rehydrate ON public.job_posting;
        DROP TRIGGER job_posting_archive_enrichment_a_replace ON public.job_posting;
        DROP FUNCTION public.jobseek_condense_inactive_posting_enrichment(
            uuid, uuid, timestamptz, jsonb
        );
        DROP FUNCTION public.jobseek_require_uncondensed_posting_snapshot();
        DROP FUNCTION public.jobseek_consume_posting_enrichment_archive();
        DROP FUNCTION public.jobseek_verify_posting_enrichment_marker();
        DROP FUNCTION public.jobseek_rehydrate_posting_enrichment();
        DROP FUNCTION public.jobseek_replace_cold_posting_enrichment();
        DROP FUNCTION public.jobseek_locked_posting_enrichment(uuid, uuid, jsonb);
        DROP FUNCTION public.jobseek_hot_posting_enrichment(jsonb);
        ALTER TABLE public.job_posting
          DROP CONSTRAINT job_posting_enrichment_archive_generation_fk,
          DROP CONSTRAINT job_posting_enrichment_archive_inactive,
          DROP COLUMN enrichment_archive_generation;
        DROP TABLE public.job_posting_enrichment_archive;
    """)
