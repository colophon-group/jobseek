-- Running upgrade 0044 -> 0045

CREATE OR REPLACE FUNCTION public.jobseek_job_posting_cdc_stamp()
RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog
AS $$
BEGIN
    -- Only suppress a representation change while both rows are inactive.
    -- The cold row is still present here, before the AFTER trigger consumes it.
    IF TG_OP = 'UPDATE' THEN
        IF NOT OLD.is_active AND NOT NEW.is_active
           AND OLD.payload_archive_generation IS DISTINCT FROM NEW.payload_archive_generation
           AND NEW.updated_at IS NOT DISTINCT FROM OLD.updated_at THEN
            IF ROW(NEW.id, NEW.company_id, NEW.board_id,
                     NEW.source_url, NEW.source_identity, NEW.description_r2_hash,
                     NEW.employment_type, NEW.first_seen_at, NEW.last_seen_at,
                     NEW.next_scrape_at, NEW.last_scraped_at, NEW.leased_until,
                     NEW.scrape_failures, NEW.missing_count, NEW.salary_min,
                     NEW.salary_max, NEW.salary_currency, NEW.salary_period,
                     NEW.salary_eur, NEW.experience_min, NEW.experience_max,
                     NEW.occupation_id, NEW.seniority_id, NEW.technology_ids,
                     NEW.enrichment, NEW.to_be_enriched, NEW.enrich_version,
                     NEW.last_enriched_at, NEW.tdm_reserved, NEW.tdm_reservation) IS NOT DISTINCT FROM
                   ROW(OLD.id, OLD.company_id, OLD.board_id,
                     OLD.source_url, OLD.source_identity, OLD.description_r2_hash,
                     OLD.employment_type, OLD.first_seen_at, OLD.last_seen_at,
                     OLD.next_scrape_at, OLD.last_scraped_at, OLD.leased_until,
                     OLD.scrape_failures, OLD.missing_count, OLD.salary_min,
                     OLD.salary_max, OLD.salary_currency, OLD.salary_period,
                     OLD.salary_eur, OLD.experience_min, OLD.experience_max,
                     OLD.occupation_id, OLD.seniority_id, OLD.technology_ids,
                     OLD.enrichment, OLD.to_be_enriched, OLD.enrich_version,
                     OLD.last_enriched_at, OLD.tdm_reserved, OLD.tdm_reservation)
               AND EXISTS (
                    SELECT 1 FROM public.job_posting_payload_archive AS cold
                    WHERE cold.posting_id = OLD.id AND (
                      (OLD.payload_archive_generation IS NULL AND NEW.payload_archive_generation = cold.generation
                       AND NEW.titles = '{}'::text[] AND NEW.locales = '{}'::text[]
                       AND NEW.location_ids IS NULL AND NEW.location_types IS NULL
                       AND ROW(OLD.titles, OLD.locales, OLD.location_ids, OLD.location_types) IS NOT DISTINCT FROM
                           ROW(cold.titles, cold.locales, cold.location_ids, cold.location_types))
                      OR
                      (NEW.payload_archive_generation IS NULL AND OLD.payload_archive_generation = cold.generation
                       AND OLD.titles = '{}'::text[] AND OLD.locales = '{}'::text[]
                       AND OLD.location_ids IS NULL AND OLD.location_types IS NULL
                       AND ROW(NEW.titles, NEW.locales, NEW.location_ids, NEW.location_types) IS NOT DISTINCT FROM
                           ROW(cold.titles, cold.locales, cold.location_ids, cold.location_types))
                    )
               ) THEN
                RETURN NEW;
            END IF;
        END IF;
    END IF;
    IF TG_OP = 'INSERT' THEN
        NEW.updated_at := clock_timestamp();
    ELSIF NEW.updated_at IS DISTINCT FROM OLD.updated_at
          OR ROW(
              NEW.source_url, NEW.is_active, NEW.titles, NEW.locales,
              NEW.location_ids, NEW.location_types, NEW.employment_type,
              NEW.salary_min, NEW.salary_max, NEW.salary_currency,
              NEW.salary_period, NEW.salary_eur, NEW.experience_min,
              NEW.experience_max, NEW.occupation_id, NEW.seniority_id,
              NEW.technology_ids, NEW.description_r2_hash
          ) IS DISTINCT FROM ROW(
              OLD.source_url, OLD.is_active, OLD.titles, OLD.locales,
              OLD.location_ids, OLD.location_types, OLD.employment_type,
              OLD.salary_min, OLD.salary_max, OLD.salary_currency,
              OLD.salary_period, OLD.salary_eur, OLD.experience_min,
              OLD.experience_max, OLD.occupation_id, OLD.seniority_id,
              OLD.technology_ids, OLD.description_r2_hash
          )
    THEN
        NEW.updated_at := clock_timestamp();
    END IF;
    RETURN NEW;
END;
$$;

REVOKE ALL ON FUNCTION public.jobseek_job_posting_cdc_stamp() FROM PUBLIC;;

UPDATE alembic_version SET version_num='0045' WHERE alembic_version.version_num = '0044';
