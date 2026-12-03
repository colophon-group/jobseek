-- Running upgrade 0043 -> 0044

ALTER TABLE public.job_posting ADD COLUMN enrichment_archive_generation uuid;
COMMENT ON COLUMN public.job_posting.enrichment_archive_generation IS
    'Marks a hot taxonomy projection. A whole-row export must recover typed enrichment from the archive by posting id and generation.';

CREATE TABLE public.job_posting_enrichment_archive (
    posting_id uuid PRIMARY KEY REFERENCES public.job_posting(id) ON DELETE RESTRICT,
    generation uuid NOT NULL,
    source_updated_at timestamptz NOT NULL,
    reconciliation_run_id uuid NOT NULL,
    reconciliation_started_at timestamptz NOT NULL,
    archived_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    enrichment jsonb NOT NULL,
    UNIQUE (posting_id, generation),
    CHECK (source_updated_at < reconciliation_started_at)
);
COMMENT ON TABLE public.job_posting_enrichment_archive IS
    'Typed full enrichment for condensed inactive postings. The hot object retains raw taxonomy keys.';

-- Existing postings have no cold marker after the metadata-only column add.
-- Enforce these constraints on new writes without validating millions of rows here.
ALTER TABLE public.job_posting
    ADD CONSTRAINT job_posting_enrichment_archive_inactive
        CHECK (enrichment_archive_generation IS NULL OR NOT is_active) NOT VALID,
    ADD CONSTRAINT job_posting_enrichment_archive_generation_fk
        FOREIGN KEY (id, enrichment_archive_generation)
        REFERENCES public.job_posting_enrichment_archive(posting_id, generation) NOT VALID;

CREATE FUNCTION public.jobseek_hot_posting_enrichment(payload jsonb)
RETURNS jsonb LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog AS $$
    SELECT CASE WHEN jsonb_typeof(payload) = 'object' THEN (
        SELECT coalesce(jsonb_object_agg(key, value), '{}'::jsonb)
        FROM jsonb_each(payload)
        WHERE key IN ('occupation', 'seniority', 'technologies')
    ) END;
$$;

CREATE FUNCTION public.jobseek_locked_posting_enrichment(posting uuid, expected_generation uuid, hot_payload jsonb)
RETURNS jsonb LANGUAGE plpgsql SET search_path = pg_catalog AS $$
DECLARE
    payload jsonb;
BEGIN
    SELECT archive.enrichment INTO payload
    FROM public.job_posting_enrichment_archive AS archive
    WHERE archive.posting_id = posting
      AND archive.generation = expected_generation
      AND public.jobseek_hot_posting_enrichment(archive.enrichment) IS NOT DISTINCT FROM hot_payload
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'cold posting enrichment generation or hot payload no longer matches'
            USING ERRCODE = '55000';
    END IF;
    RETURN payload;
END;
$$;
REVOKE ALL ON FUNCTION public.jobseek_locked_posting_enrichment(uuid, uuid, jsonb) FROM PUBLIC;

CREATE FUNCTION public.jobseek_replace_cold_posting_enrichment()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    -- UPDATE OF fires for explicit replacements even when the assigned value
    -- equals the hot projection or is SQL NULL. Retire this cold generation.
    PERFORM public.jobseek_locked_posting_enrichment(OLD.id, OLD.enrichment_archive_generation, OLD.enrichment);
    NEW.enrichment_archive_generation := NULL;
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.jobseek_rehydrate_posting_enrichment()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    -- An explicit replacement in this statement already retired the marker.
    IF NEW.enrichment_archive_generation IS NOT NULL THEN
        NEW.enrichment := public.jobseek_locked_posting_enrichment(
            OLD.id, OLD.enrichment_archive_generation, OLD.enrichment
        );
        NEW.enrichment_archive_generation := NULL;
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.jobseek_verify_posting_enrichment_marker()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF NEW.enrichment_archive_generation IS NOT DISTINCT FROM OLD.enrichment_archive_generation THEN
        RETURN NEW;
    END IF;
    IF OLD.enrichment_archive_generation IS NOT NULL
       OR NEW.enrichment_archive_generation IS NULL
       OR OLD.is_active OR NEW.is_active
       OR NOT EXISTS (
           SELECT 1 FROM public.job_posting_enrichment_archive AS archive
           WHERE archive.posting_id = OLD.id
             AND archive.generation = NEW.enrichment_archive_generation
             AND archive.source_updated_at = OLD.updated_at
             AND archive.enrichment IS NOT DISTINCT FROM OLD.enrichment
             AND public.jobseek_hot_posting_enrichment(archive.enrichment) IS NOT DISTINCT FROM NEW.enrichment
       ) THEN
        RAISE EXCEPTION 'posting enrichment marker requires a matching inactive source row and archive'
            USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.jobseek_consume_posting_enrichment_archive()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    -- The canonical row already stopped referring to this generation, so the
    -- foreign key remains valid even with immediate constraint checking.
    DELETE FROM public.job_posting_enrichment_archive
    WHERE posting_id = OLD.id AND generation = OLD.enrichment_archive_generation;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'cold posting enrichment generation disappeared before consumption'
            USING ERRCODE = '55000';
    END IF;
    RETURN NULL;
END;
$$;

-- PostgreSQL runs same-kind triggers alphabetically. Explicit replacement and
-- relist hydration run in this order before job_posting_cdc_stamp_update.
CREATE TRIGGER job_posting_archive_enrichment_a_replace
    BEFORE UPDATE OF enrichment ON public.job_posting FOR EACH ROW
    WHEN (OLD.enrichment_archive_generation IS NOT NULL)
    EXECUTE FUNCTION public.jobseek_replace_cold_posting_enrichment();
CREATE TRIGGER job_posting_archive_enrichment_b_rehydrate
    BEFORE UPDATE OF is_active ON public.job_posting FOR EACH ROW
    WHEN (OLD.enrichment_archive_generation IS NOT NULL AND NOT OLD.is_active AND NEW.is_active)
    EXECUTE FUNCTION public.jobseek_rehydrate_posting_enrichment();
CREATE TRIGGER job_posting_archive_enrichment_c_marker
    BEFORE UPDATE OF enrichment_archive_generation ON public.job_posting FOR EACH ROW
    EXECUTE FUNCTION public.jobseek_verify_posting_enrichment_marker();
CREATE TRIGGER job_posting_archive_enrichment_consume
    AFTER UPDATE ON public.job_posting FOR EACH ROW
    WHEN (OLD.enrichment_archive_generation IS NOT NULL AND NEW.enrichment_archive_generation IS NULL)
    EXECUTE FUNCTION public.jobseek_consume_posting_enrichment_archive();

CREATE FUNCTION public.jobseek_require_uncondensed_posting_snapshot()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    marker uuid;
BEGIN
    SELECT posting.enrichment_archive_generation INTO marker
    FROM public.job_posting AS posting WHERE posting.id = NEW.posting_id FOR SHARE;
    IF marker IS NOT NULL THEN
        RAISE EXCEPTION 'whole-posting JSON snapshot requires uncondensed enrichment'
            USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER job_posting_archive_require_uncondensed_enrichment
    BEFORE INSERT OR UPDATE ON public.job_posting_archive FOR EACH ROW
    EXECUTE FUNCTION public.jobseek_require_uncondensed_posting_snapshot();

CREATE FUNCTION public.jobseek_condense_inactive_posting_enrichment(
    proof_run uuid, posting_id uuid, expected_updated_at timestamptz, expected_enrichment jsonb
)
RETURNS uuid LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE
    proof_started_at timestamptz;
    export_cursor text;
    posting public.job_posting%ROWTYPE;
    hot_payload jsonb;
    new_generation uuid;
BEGIN
    IF proof_run IS NULL OR posting_id IS NULL OR expected_updated_at IS NULL THEN
        RAISE EXCEPTION 'posting enrichment condensation requires a posting, source timestamp and reconciliation run'
            USING ERRCODE = '22023';
    END IF;
    -- Same fence as the exporter and whole-posting staging operation.
    IF NOT pg_try_advisory_xact_lock(20916294560073035::bigint) THEN
        RAISE EXCEPTION 'posting enrichment condensation is waiting for the Typesense export cursor fence'
            USING ERRCODE = '55P03';
    END IF;
    SELECT run.started_at INTO proof_started_at
    FROM public.cross_store_reconciliation_run AS run
    WHERE run.run_id = proof_run AND run.active_postings_only
      AND run.status = 'success' AND run.mode = 'repair' AND run.target_scope = 'typesense'
      AND run.partitions_completed = 256 AND run.unresolved = 0 AND run.completed_at >= run.started_at;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'posting enrichment condensation requires a completed active-only Typesense repair cycle'
            USING ERRCODE = '55000';
    END IF;
    SELECT state.value INTO export_cursor FROM public.exporter_state AS state
    WHERE state.key = 'last_export_ts:typesense:job_posting';
    IF export_cursor IS NULL OR export_cursor !~
        '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]{1,9})?(Z|[+-][0-9]{2}:[0-9]{2})[|][0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
    THEN
        RAISE EXCEPTION 'posting enrichment condensation requires an acknowledged Typesense keyset cursor'
            USING ERRCODE = '55000';
    END IF;
    SELECT current_row.* INTO posting
    FROM public.job_posting AS current_row WHERE current_row.id = posting_id FOR UPDATE NOWAIT;
    IF NOT FOUND OR posting.is_active OR posting.enrichment_archive_generation IS NOT NULL
       OR posting.updated_at IS DISTINCT FROM expected_updated_at
       OR posting.enrichment IS DISTINCT FROM expected_enrichment THEN
        RAISE EXCEPTION 'posting changed while preparing enrichment condensation'
            USING ERRCODE = '40001';
    END IF;
    IF posting.updated_at >= proof_started_at
       OR (posting.updated_at, posting.id) > (split_part(export_cursor, '|', 1)::timestamptz,
                                              split_part(export_cursor, '|', 2)::uuid) THEN
        RAISE EXCEPTION 'posting falls outside the acknowledged inactive reconciliation cohort'
            USING ERRCODE = '55000';
    END IF;

    hot_payload := public.jobseek_hot_posting_enrichment(posting.enrichment);
    IF hot_payload IS NOT DISTINCT FROM posting.enrichment THEN
        RETURN NULL;
    END IF;
    new_generation := gen_random_uuid();
    INSERT INTO public.job_posting_enrichment_archive
        (posting_id, generation, source_updated_at, reconciliation_run_id, reconciliation_started_at, enrichment)
    VALUES (posting.id, new_generation, posting.updated_at, proof_run, proof_started_at, posting.enrichment);
    UPDATE public.job_posting SET enrichment = hot_payload, enrichment_archive_generation = new_generation
    WHERE id = posting.id;
    RETURN new_generation;
END;
$$;
COMMENT ON FUNCTION public.jobseek_condense_inactive_posting_enrichment(uuid, uuid, timestamptz, jsonb) IS
    'Moves one acknowledged inactive posting enrichment to typed cold storage under its row lock.';

REVOKE ALL ON FUNCTION public.jobseek_replace_cold_posting_enrichment() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.jobseek_rehydrate_posting_enrichment() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.jobseek_verify_posting_enrichment_marker() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.jobseek_consume_posting_enrichment_archive() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.jobseek_require_uncondensed_posting_snapshot() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.jobseek_condense_inactive_posting_enrichment(uuid, uuid, timestamptz, jsonb) FROM PUBLIC;;

UPDATE alembic_version SET version_num='0044' WHERE alembic_version.version_num = '0043';
