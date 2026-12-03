CREATE OR REPLACE FUNCTION public.jobseek_job_posting_cdc_stamp()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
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

ALTER FUNCTION public.jobseek_job_posting_cdc_stamp() RESET search_path;
GRANT EXECUTE ON FUNCTION public.jobseek_job_posting_cdc_stamp() TO PUBLIC;
