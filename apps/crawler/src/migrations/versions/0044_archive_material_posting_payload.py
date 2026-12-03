"""Add typed storage and rehydration for inactive posting arrays.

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
    source = Path(__file__).parent.parent / "sql" / "posting_payload_archive.sql"
    op.execute(source.read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("""
        LOCK TABLE public.job_posting IN ACCESS EXCLUSIVE MODE;
        LOCK TABLE public.job_posting_payload_archive IN ACCESS EXCLUSIVE MODE;
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.job_posting_payload_archive) THEN
                RAISE EXCEPTION 'cannot discard retained cold posting payloads';
            END IF;
        END;
        $$;
        DROP TRIGGER job_posting_archive_require_uncondensed_payload
            ON public.job_posting_archive;
        DROP TRIGGER job_posting_archive_payload_consume ON public.job_posting;
        DROP TRIGGER job_posting_archive_payload_c_marker ON public.job_posting;
        DROP TRIGGER job_posting_archive_payload_b_rehydrate ON public.job_posting;
        DROP TRIGGER job_posting_archive_payload_a_guard ON public.job_posting;
        DROP FUNCTION public.jobseek_condense_inactive_posting_payload(
            uuid, uuid, timestamptz, text[], text[], integer[], text[]
        );
        DROP FUNCTION public.jobseek_require_uncondensed_posting_snapshot();
        DROP FUNCTION public.jobseek_hydrate_posting_archive_payload(uuid);
        DROP FUNCTION public.jobseek_consume_posting_payload_archive();
        DROP FUNCTION public.jobseek_rehydrate_posting_archive_on_relist();
        DROP FUNCTION public.jobseek_verify_posting_payload_marker();
        DROP FUNCTION public.jobseek_guard_cold_posting_payload_write();
        DROP FUNCTION public.jobseek_locked_posting_archive_payload(uuid, uuid);
        DROP FUNCTION public.jobseek_enable_posting_payload_archive(text, text, text);
        DROP FUNCTION public.jobseek_posting_payload_archive_storage(text);
        DROP VIEW public.job_posting_with_inactive_payload;
        ALTER TABLE public.job_posting
            DROP CONSTRAINT job_posting_payload_archive_generation_fk,
            DROP CONSTRAINT job_posting_payload_archive_stub,
            DROP COLUMN payload_archive_generation;
        DROP TABLE public.job_posting_payload_archive_ready;
        DROP TABLE public.job_posting_payload_archive;
    """)
