-- Running upgrade 0043 -> 0044

ALTER TABLE public.job_posting ADD COLUMN payload_archive_generation uuid;

CREATE TABLE public.job_posting_payload_archive (
    posting_id uuid PRIMARY KEY REFERENCES public.job_posting(id) ON DELETE RESTRICT,
    generation uuid NOT NULL,
    source_updated_at timestamptz NOT NULL,
    reconciliation_run_id uuid NOT NULL,
    reconciliation_started_at timestamptz NOT NULL,
    archive_manifest_sha256 text NOT NULL CHECK (archive_manifest_sha256 ~ '^[0-9a-f]{64}$'),
    archived_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    titles text[] NOT NULL,
    locales text[] NOT NULL,
    location_ids integer[],
    location_types text[],
    UNIQUE (posting_id, generation),
    CHECK (source_updated_at < reconciliation_started_at),
    CHECK (location_ids IS NULL OR location_types IS NULL OR array_length(location_ids, 1) = array_length(location_types, 1))
);
CREATE TABLE public.job_posting_payload_archive_ready (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    deployment_sha text NOT NULL CHECK (deployment_sha ~ '^[0-9a-f]{40}$'),
    manifest_sha256 text NOT NULL CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    tablespace_oid oid NOT NULL,
    tablespace_location text NOT NULL CHECK (tablespace_location LIKE '/_%'),
    enabled_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Enforce these constraints on new writes without scanning all existing rows.
ALTER TABLE public.job_posting
    ADD CONSTRAINT job_posting_payload_archive_stub
        CHECK (payload_archive_generation IS NULL OR (
            NOT is_active AND titles = '{}'::text[] AND locales = '{}'::text[]
            AND location_ids IS NULL AND location_types IS NULL
        )) NOT VALID,
    ADD CONSTRAINT job_posting_payload_archive_generation_fk
        FOREIGN KEY (id, payload_archive_generation)
        REFERENCES public.job_posting_payload_archive(posting_id, generation) NOT VALID;

CREATE VIEW public.job_posting_with_inactive_payload AS
SELECT posting.id, posting.company_id, posting.board_id,
       posting.is_active, posting.locales, posting.titles,
       posting.location_ids, posting.location_types, posting.description_r2_hash,
       posting.employment_type, posting.source_url, posting.first_seen_at,
       posting.last_seen_at, posting.next_scrape_at, posting.last_scraped_at,
       posting.leased_until, posting.scrape_failures, posting.missing_count,
       posting.salary_min, posting.salary_max, posting.salary_currency,
       posting.salary_period, posting.salary_eur, posting.experience_min,
       posting.experience_max, posting.occupation_id, posting.seniority_id,
       posting.technology_ids, posting.enrichment, posting.to_be_enriched,
       posting.enrich_version, posting.last_enriched_at, posting.updated_at,
       posting.source_identity, posting.tdm_reserved, posting.tdm_reservation
FROM public.job_posting AS posting WHERE posting.payload_archive_generation IS NULL
UNION ALL
SELECT posting.id, posting.company_id, posting.board_id,
       posting.is_active, archive.locales, archive.titles,
       archive.location_ids, archive.location_types, posting.description_r2_hash,
       posting.employment_type, posting.source_url, posting.first_seen_at,
       posting.last_seen_at, posting.next_scrape_at, posting.last_scraped_at,
       posting.leased_until, posting.scrape_failures, posting.missing_count,
       posting.salary_min, posting.salary_max, posting.salary_currency,
       posting.salary_period, posting.salary_eur, posting.experience_min,
       posting.experience_max, posting.occupation_id, posting.seniority_id,
       posting.technology_ids, posting.enrichment, posting.to_be_enriched,
       posting.enrich_version, posting.last_enriched_at, posting.updated_at,
       posting.source_identity, posting.tdm_reserved, posting.tdm_reservation
FROM public.job_posting AS posting
JOIN public.job_posting_payload_archive AS archive
  ON archive.posting_id = posting.id AND archive.generation = posting.payload_archive_generation;
COMMENT ON VIEW public.job_posting_with_inactive_payload IS
    'Original typed posting columns with cold arrays restored by posting id and generation.';

CREATE FUNCTION public.jobseek_posting_payload_archive_storage(expected_location text)
RETURNS oid LANGUAGE plpgsql SET search_path = pg_catalog AS $$
DECLARE
    cold_tablespace oid;
    feed_role oid;
    feed_columns text[];
BEGIN
    SELECT tablespace.oid INTO cold_tablespace FROM pg_tablespace AS tablespace
    WHERE spcname = 'jobseek_posting_archive'
      AND expected_location LIKE '/_%'
      AND pg_tablespace_location(tablespace.oid) = expected_location;
    IF cold_tablespace IS NULL THEN
        RAISE EXCEPTION 'posting payload archive tablespace is missing or is not at the attested location'
            USING ERRCODE = '55000';
    END IF;
    IF EXISTS (
        WITH heap AS (
            SELECT oid, reltoastrelid FROM pg_class WHERE oid = 'public.job_posting_payload_archive'::regclass
        )
        SELECT 1 FROM pg_class AS relation, heap
        WHERE relation.reltablespace <> cold_tablespace
          AND (relation.oid IN (heap.oid, heap.reltoastrelid)
               OR relation.oid IN (SELECT indexrelid FROM pg_index WHERE indrelid IN (heap.oid, heap.reltoastrelid)))
    ) THEN
        RAISE EXCEPTION 'posting payload archive heap, TOAST and indexes must be on jobseek_posting_archive'
            USING ERRCODE = '55000';
    END IF;
    SELECT oid INTO feed_role FROM pg_roles WHERE rolname = 'justup_feed_readonly';
    IF FOUND THEN
        SELECT array_agg(attname::text ORDER BY attname COLLATE "C") INTO feed_columns
        FROM pg_attribute
        WHERE attrelid = 'public.job_posting_with_inactive_payload'::regclass AND attnum > 0 AND NOT attisdropped
          AND has_column_privilege(feed_role, attrelid, attnum, 'SELECT');
        IF feed_columns IS DISTINCT FROM ARRAY[
            'company_id', 'description_r2_hash', 'employment_type', 'experience_max', 'experience_min',
            'first_seen_at', 'id', 'is_active', 'last_seen_at', 'locales', 'location_ids', 'location_types',
            'occupation_id', 'salary_currency', 'salary_max', 'salary_min', 'salary_period', 'seniority_id',
            'source_url', 'tdm_reserved', 'titles', 'updated_at'
        ]::text[] THEN
            RAISE EXCEPTION 'posting payload archive requires exact overlay column grants for justup_feed_readonly'
                USING ERRCODE = '55000';
        END IF;
    END IF;
    RETURN cold_tablespace;
END;
$$;

CREATE FUNCTION public.jobseek_enable_posting_payload_archive(
    deployment_sha text, manifest_sha256 text,
    expected_location text DEFAULT '/var/lib/postgresql/cold/jobseek_posting_archive'
)
RETURNS void LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE
    target_tablespace oid;
BEGIN
    LOCK TABLE public.job_posting_payload_archive IN ROW EXCLUSIVE MODE NOWAIT;
    target_tablespace := public.jobseek_posting_payload_archive_storage(expected_location);
    INSERT INTO public.job_posting_payload_archive_ready AS ready
        (singleton, deployment_sha, manifest_sha256, tablespace_oid, tablespace_location)
    VALUES (true, deployment_sha, manifest_sha256, target_tablespace, expected_location)
    ON CONFLICT (singleton) DO UPDATE SET deployment_sha = EXCLUDED.deployment_sha,
        manifest_sha256 = EXCLUDED.manifest_sha256, tablespace_oid = EXCLUDED.tablespace_oid,
        tablespace_location = EXCLUDED.tablespace_location,
        enabled_at = clock_timestamp();
END;
$$;

CREATE FUNCTION public.jobseek_locked_posting_archive_payload(posting uuid, expected_generation uuid)
RETURNS public.job_posting_payload_archive LANGUAGE plpgsql SET search_path = pg_catalog AS $$
DECLARE
    payload public.job_posting_payload_archive%ROWTYPE;
BEGIN
    SELECT archive.* INTO payload FROM public.job_posting_payload_archive AS archive
    WHERE archive.posting_id = posting AND archive.generation = expected_generation FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'cold posting payload generation no longer matches' USING ERRCODE = '55000';
    END IF;
    RETURN payload;
END;
$$;

CREATE FUNCTION public.jobseek_guard_cold_posting_payload_write()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    payload public.job_posting_payload_archive%ROWTYPE;
BEGIN
    IF NEW.payload_archive_generation IS NOT NULL THEN
        RAISE EXCEPTION 'hydrate cold posting payload before assigning archived columns' USING ERRCODE = '55000';
    END IF;
    payload := public.jobseek_locked_posting_archive_payload(OLD.id, OLD.payload_archive_generation);
    IF ROW(NEW.titles, NEW.locales, NEW.location_ids, NEW.location_types) IS DISTINCT FROM
       ROW(payload.titles, payload.locales, payload.location_ids, payload.location_types) THEN
        RAISE EXCEPTION 'hydrate cold posting payload before assigning replacement values' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.jobseek_verify_posting_payload_marker()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    payload public.job_posting_payload_archive%ROWTYPE;
BEGIN
    IF NEW.payload_archive_generation IS NOT DISTINCT FROM OLD.payload_archive_generation THEN
        RETURN NEW;
    END IF;
    IF OLD.payload_archive_generation IS NOT NULL THEN
        payload := public.jobseek_locked_posting_archive_payload(OLD.id, OLD.payload_archive_generation);
        IF NEW.payload_archive_generation IS NOT NULL
           OR ROW(NEW.titles, NEW.locales, NEW.location_ids, NEW.location_types) IS DISTINCT FROM
              ROW(payload.titles, payload.locales, payload.location_ids, payload.location_types) THEN
            RAISE EXCEPTION 'posting payload marker clears only with matching restored fields' USING ERRCODE = '55000';
        END IF;
        RETURN NEW;
    END IF;
    payload := public.jobseek_locked_posting_archive_payload(OLD.id, NEW.payload_archive_generation);
    IF OLD.is_active OR NEW.is_active OR payload.source_updated_at IS DISTINCT FROM OLD.updated_at
       OR ROW(payload.titles, payload.locales, payload.location_ids, payload.location_types) IS DISTINCT FROM
          ROW(OLD.titles, OLD.locales, OLD.location_ids, OLD.location_types) THEN
        RAISE EXCEPTION 'posting payload marker requires matching inactive source and archive' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.jobseek_rehydrate_posting_archive_on_relist()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    payload public.job_posting_payload_archive%ROWTYPE;
BEGIN
    payload := public.jobseek_locked_posting_archive_payload(OLD.id, OLD.payload_archive_generation);
    NEW.titles := payload.titles;
    NEW.locales := payload.locales;
    NEW.location_ids := payload.location_ids;
    NEW.location_types := payload.location_types;
    NEW.payload_archive_generation := NULL;
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.jobseek_consume_posting_payload_archive()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    DELETE FROM public.job_posting_payload_archive
    WHERE posting_id = OLD.id AND generation = OLD.payload_archive_generation;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'cold posting payload disappeared before consumption' USING ERRCODE = '55000';
    END IF;
    RETURN NULL;
END;
$$;

-- PostgreSQL orders same-kind triggers by name. Run these before CDC stamps
-- the row. Deny an assignment to any cold field until it has been hydrated.
CREATE TRIGGER job_posting_archive_payload_a_guard
    BEFORE UPDATE OF titles, locales, location_ids, location_types ON public.job_posting FOR EACH ROW
    WHEN (OLD.payload_archive_generation IS NOT NULL)
    EXECUTE FUNCTION public.jobseek_guard_cold_posting_payload_write();
CREATE TRIGGER job_posting_archive_payload_b_rehydrate
    BEFORE UPDATE OF is_active ON public.job_posting FOR EACH ROW
    WHEN (OLD.payload_archive_generation IS NOT NULL AND NOT OLD.is_active AND NEW.is_active)
    EXECUTE FUNCTION public.jobseek_rehydrate_posting_archive_on_relist();
CREATE TRIGGER job_posting_archive_payload_c_marker
    BEFORE UPDATE OF payload_archive_generation ON public.job_posting FOR EACH ROW
    EXECUTE FUNCTION public.jobseek_verify_posting_payload_marker();
CREATE TRIGGER job_posting_archive_payload_consume
    AFTER UPDATE ON public.job_posting FOR EACH ROW
    WHEN (OLD.payload_archive_generation IS NOT NULL AND NEW.payload_archive_generation IS NULL)
    EXECUTE FUNCTION public.jobseek_consume_posting_payload_archive();

CREATE FUNCTION public.jobseek_hydrate_posting_archive_payload(posting_id uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    marker uuid;
    payload public.job_posting_payload_archive%ROWTYPE;
BEGIN
    -- The caller retains its existing writer fence. A nonblocking attempt
    -- also handles older call sites that already hold the canonical row lock.
    IF NOT pg_try_advisory_xact_lock_shared(18933879273374539::bigint) THEN
        RAISE EXCEPTION 'cold posting hydration is waiting for the CDC writer barrier' USING ERRCODE = '55P03';
    END IF;
    SELECT posting.payload_archive_generation INTO marker
    FROM public.job_posting AS posting WHERE posting.id = posting_id FOR UPDATE;
    IF marker IS NULL THEN
        RETURN false;
    END IF;
    payload := public.jobseek_locked_posting_archive_payload(posting_id, marker);
    UPDATE public.job_posting SET titles = payload.titles, locales = payload.locales,
        location_ids = payload.location_ids, location_types = payload.location_types,
        payload_archive_generation = NULL
    WHERE id = posting_id;
    RETURN true;
END;
$$;
COMMENT ON FUNCTION public.jobseek_hydrate_posting_archive_payload(uuid) IS
    'Lock the existing posting and restore typed cold fields in the caller transaction before reading or writing those fields.';

CREATE FUNCTION public.jobseek_require_uncondensed_posting_snapshot()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    marker uuid;
BEGIN
    SELECT posting.payload_archive_generation INTO marker
    FROM public.job_posting AS posting WHERE posting.id = NEW.posting_id FOR SHARE;
    IF marker IS NOT NULL THEN
        RAISE EXCEPTION 'whole-posting JSON snapshot requires uncondensed posting payload' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER job_posting_archive_require_uncondensed_payload
    BEFORE INSERT OR UPDATE ON public.job_posting_archive FOR EACH ROW
    EXECUTE FUNCTION public.jobseek_require_uncondensed_posting_snapshot();

CREATE FUNCTION public.jobseek_condense_inactive_posting_payload(
    proof_run uuid, posting_id uuid, expected_updated_at timestamptz,
    expected_titles text[], expected_locales text[], expected_location_ids integer[], expected_location_types text[]
)
RETURNS uuid LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE
    readiness public.job_posting_payload_archive_ready%ROWTYPE;
    proof_started_at timestamptz;
    export_cursor text;
    posting public.job_posting%ROWTYPE;
    new_generation uuid;
BEGIN
    IF proof_run IS NULL OR posting_id IS NULL OR expected_updated_at IS NULL
       OR expected_titles IS NULL OR expected_locales IS NULL THEN
        RAISE EXCEPTION 'posting condensation requires the posting, reconciliation and verified typed payload'
            USING ERRCODE = '22023';
    END IF;
    IF NOT pg_try_advisory_xact_lock(20916294560073035::bigint)
       OR NOT pg_try_advisory_xact_lock_shared(18933879273374539::bigint) THEN
        RAISE EXCEPTION 'posting payload condensation is waiting for the export or CDC fence' USING ERRCODE = '55P03';
    END IF;
    -- Retain the checked placement through commit. Enable takes the same
    -- table lock before it writes the ready row.
    LOCK TABLE public.job_posting_payload_archive IN ROW EXCLUSIVE MODE NOWAIT;
    SELECT ready.* INTO readiness FROM public.job_posting_payload_archive_ready AS ready
    WHERE ready.singleton FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'posting payload archive requires a compatible release and sealed manifest attestation'
            USING ERRCODE = '55000';
    END IF;
    IF public.jobseek_posting_payload_archive_storage(readiness.tablespace_location) <> readiness.tablespace_oid THEN
        RAISE EXCEPTION 'posting payload archive tablespace identity changed after attestation'
            USING ERRCODE = '55000';
    END IF;
    SELECT run.started_at INTO proof_started_at
    FROM public.cross_store_reconciliation_run AS run
    WHERE run.run_id = proof_run AND run.active_postings_only
      AND run.status = 'success' AND run.mode = 'repair' AND run.target_scope = 'typesense'
      AND run.partitions_completed = 256 AND run.unresolved = 0 AND run.completed_at >= run.started_at;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'posting payload condensation requires a completed active-only Typesense repair cycle'
            USING ERRCODE = '55000';
    END IF;
    SELECT state.value INTO export_cursor FROM public.exporter_state AS state
    WHERE state.key = 'last_export_ts:typesense:job_posting';
    IF export_cursor IS NULL OR export_cursor !~
        '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]{1,9})?(Z|[+-][0-9]{2}:[0-9]{2})[|][0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
    THEN
        RAISE EXCEPTION 'posting payload condensation requires an acknowledged Typesense keyset cursor'
            USING ERRCODE = '55000';
    END IF;
    SELECT current_row.* INTO posting FROM public.job_posting AS current_row
    WHERE current_row.id = posting_id FOR UPDATE NOWAIT;
    IF NOT FOUND OR posting.is_active OR posting.payload_archive_generation IS NOT NULL
       OR posting.updated_at IS DISTINCT FROM expected_updated_at
       OR ROW(posting.titles, posting.locales, posting.location_ids, posting.location_types) IS DISTINCT FROM
          ROW(expected_titles, expected_locales, expected_location_ids, expected_location_types) THEN
        RAISE EXCEPTION 'posting changed after sealing the typed payload' USING ERRCODE = '40001';
    END IF;
    IF posting.updated_at >= proof_started_at
       OR (posting.updated_at, posting.id) > (split_part(export_cursor, '|', 1)::timestamptz,
                                              split_part(export_cursor, '|', 2)::uuid) THEN
        RAISE EXCEPTION 'posting falls outside the acknowledged inactive reconciliation cohort' USING ERRCODE = '55000';
    END IF;
    IF posting.titles = '{}'::text[] AND posting.locales = '{}'::text[]
       AND posting.location_ids IS NULL AND posting.location_types IS NULL THEN
        RETURN NULL;
    END IF;
    new_generation := gen_random_uuid();
    INSERT INTO public.job_posting_payload_archive
        (posting_id, generation, source_updated_at, reconciliation_run_id, reconciliation_started_at,
         archive_manifest_sha256, titles, locales, location_ids, location_types)
    VALUES (posting.id, new_generation, posting.updated_at, proof_run, proof_started_at,
            readiness.manifest_sha256, posting.titles, posting.locales, posting.location_ids, posting.location_types);
    UPDATE public.job_posting SET titles = '{}'::text[], locales = '{}'::text[],
        location_ids = NULL, location_types = NULL, payload_archive_generation = new_generation
    WHERE id = posting.id;
    RETURN new_generation;
END;
$$;

REVOKE ALL ON FUNCTION public.jobseek_posting_payload_archive_storage(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.jobseek_enable_posting_payload_archive(text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.jobseek_locked_posting_archive_payload(uuid, uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.jobseek_guard_cold_posting_payload_write() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.jobseek_verify_posting_payload_marker() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.jobseek_rehydrate_posting_archive_on_relist() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.jobseek_consume_posting_payload_archive() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.jobseek_hydrate_posting_archive_payload(uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.jobseek_require_uncondensed_posting_snapshot() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.jobseek_condense_inactive_posting_payload(uuid, uuid, timestamptz, text[], text[], integer[], text[]) FROM PUBLIC;;

UPDATE alembic_version SET version_num='0044' WHERE alembic_version.version_num = '0043';
