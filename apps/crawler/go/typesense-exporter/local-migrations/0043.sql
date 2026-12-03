-- Running upgrade 0042 -> 0043

ALTER TABLE public.cross_store_reconciliation_run
ADD COLUMN active_postings_only boolean NOT NULL DEFAULT false;

CREATE TABLE public.job_posting_archive (
    posting_id uuid PRIMARY KEY REFERENCES public.job_posting(id) ON DELETE RESTRICT,
    source_updated_at timestamptz NOT NULL,
    archived_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    reconciliation_run_id uuid NOT NULL,
    reconciliation_started_at timestamptz NOT NULL,
    payload jsonb NOT NULL,
    CHECK (source_updated_at < reconciliation_started_at),
    CHECK (jsonb_typeof(payload) = 'object'),
    CHECK (payload ->> 'id' IS NOT DISTINCT FROM posting_id::text),
    CHECK (payload -> 'is_active' IS NOT DISTINCT FROM 'false'::jsonb)
);
COMMENT ON TABLE public.job_posting_archive IS
    'Operator-staged inactive posting snapshots. Canonical identities and payloads remain readable in job_posting.';
COMMENT ON COLUMN public.job_posting_archive.payload IS
    'Full source posting as JSON, including its description hash. Restore typed fields with jsonb_populate_record.';

CREATE FUNCTION public.jobseek_stage_inactive_posting_archive(
    proof_run uuid,
    after_posting_id uuid,
    page_limit integer
)
RETURNS TABLE (scanned_count integer, archived_count integer, next_posting_id uuid)
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE
    proof_started_at timestamptz;
    export_cursor text;
    acknowledged_at timestamptz;
    acknowledged_id uuid;
BEGIN
    IF proof_run IS NULL OR page_limit IS NULL OR page_limit NOT BETWEEN 1 AND 1000 THEN
        RAISE EXCEPTION 'posting archive requires an exact reconciliation run and a page size from 1 through 1000'
            USING ERRCODE = '22023';
    END IF;

    -- The native writer, index reconciliation, and archive use the same
    -- Typesense cursor fence. A batch stages rows under one short transaction.
    IF NOT pg_try_advisory_xact_lock(20916294560073035::bigint) THEN
        RAISE EXCEPTION 'posting archive is waiting for the Typesense export cursor fence'
            USING ERRCODE = '55P03';
    END IF;
    SELECT run.started_at INTO proof_started_at
    FROM public.cross_store_reconciliation_run AS run
    WHERE run.run_id = proof_run
      AND run.active_postings_only
      AND run.status = 'success'
      AND run.mode = 'repair'
      AND run.target_scope = 'typesense'
      AND run.partitions_completed = 256
      AND run.unresolved = 0
      AND run.completed_at >= run.started_at;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'posting archive requires a completed active-only Typesense repair cycle'
            USING ERRCODE = '55000';
    END IF;

    SELECT state.value INTO export_cursor
    FROM public.exporter_state AS state
    WHERE state.key = 'last_export_ts:typesense:job_posting';
    IF export_cursor IS NULL OR export_cursor !~
        '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]{1,9})?(Z|[+-][0-9]{2}:[0-9]{2})[|][0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
    THEN
        RAISE EXCEPTION 'posting archive requires an acknowledged Typesense keyset cursor'
            USING ERRCODE = '55000';
    END IF;
    acknowledged_at := split_part(export_cursor, '|', 1)::timestamptz;
    acknowledged_id := split_part(export_cursor, '|', 2)::uuid;

    RETURN QUERY
    WITH page AS MATERIALIZED (
        -- Page over a bounded number of identity rows before filtering by
        -- status. Pages containing only active rows still advance the cursor.
        SELECT posting.id
        FROM public.job_posting AS posting
        WHERE posting.id >= coalesce(after_posting_id, '00000000-0000-0000-0000-000000000000'::uuid)
          AND posting.id IS DISTINCT FROM after_posting_id
        ORDER BY posting.id
        LIMIT page_limit
    ), eligible AS MATERIALIZED (
        SELECT posting.id, posting.updated_at, to_jsonb(posting) AS payload
        FROM page
        JOIN public.job_posting AS posting ON posting.id = page.id
        WHERE NOT posting.is_active
          AND posting.updated_at < proof_started_at
          AND (posting.updated_at, posting.id) <= (acknowledged_at, acknowledged_id)
        ORDER BY posting.id
        -- Refuse to advance past a row currently locked by a relist. The
        -- caller can retry this same page instead of silently losing a row.
        FOR UPDATE OF posting NOWAIT
    ), staged AS (
        INSERT INTO public.job_posting_archive AS retained
            (posting_id, source_updated_at, reconciliation_run_id, reconciliation_started_at, payload)
        SELECT eligible.id, eligible.updated_at, proof_run, proof_started_at, eligible.payload
        FROM eligible
        ON CONFLICT (posting_id) DO UPDATE SET
            source_updated_at = EXCLUDED.source_updated_at,
            archived_at = clock_timestamp(),
            reconciliation_run_id = EXCLUDED.reconciliation_run_id,
            reconciliation_started_at = EXCLUDED.reconciliation_started_at,
            payload = EXCLUDED.payload
        WHERE retained.source_updated_at <= EXCLUDED.source_updated_at
          AND retained.payload IS DISTINCT FROM EXCLUDED.payload
        RETURNING retained.posting_id
    )
    SELECT (SELECT count(*)::integer FROM page),
           (SELECT count(*)::integer FROM staged),
           (SELECT page.id FROM page ORDER BY page.id DESC LIMIT 1);
END;
$$;
REVOKE ALL ON FUNCTION public.jobseek_stage_inactive_posting_archive(uuid, uuid, integer) FROM PUBLIC;
COMMENT ON FUNCTION public.jobseek_stage_inactive_posting_archive(uuid, uuid, integer) IS
    'Stages an explicitly paged, acknowledged inactive posting cohort. Run each page in its own transaction.';;

UPDATE alembic_version SET version_num='0043' WHERE alembic_version.version_num = '0042';
