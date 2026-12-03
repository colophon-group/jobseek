CREATE OR REPLACE FUNCTION public.jobseek_posting_payload_archive_storage(expected_location text)
RETURNS oid LANGUAGE sql SET search_path = pg_catalog AS $$
  SELECT oid FROM pg_tablespace WHERE spcname='pg_default'
$$;
SELECT public.jobseek_enable_posting_payload_archive(repeat('a',40),repeat('b',64));
INSERT INTO job_posting (id,company_id,source_url,is_active,titles,locales,location_ids,location_types,description_r2_hash)
SELECT ('10000000-0000-0000-0000-00000000000'||i)::uuid,'20000000-0000-0000-0000-000000000002',
       'https://example.test/'||i,i=3,'[0:1]={One,Two}'::text[],ARRAY['en'],NULL,ARRAY['remote'],42
FROM generate_series(1,8) i;
CREATE TEMP TABLE baseline AS SELECT id,updated_at FROM job_posting;
CREATE TEMP TABLE checks (scenario text PRIMARY KEY, passed boolean);
INSERT INTO cross_store_reconciliation_run
(run_id,mode,target_scope,started_at,completed_at,status,partitions_completed,unresolved,active_postings_only)
VALUES ('30000000-0000-0000-0000-000000000001','repair','typesense',clock_timestamp(),clock_timestamp(),'success',256,0,true);
INSERT INTO exporter_state(key,value)
SELECT 'last_export_ts:typesense:job_posting',
       to_char(updated_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"')||'|'||id::text
FROM job_posting ORDER BY updated_at DESC,id DESC LIMIT 1;
SELECT public.jobseek_condense_inactive_posting_payload('30000000-0000-0000-0000-000000000001',
   id,updated_at,titles,locales,location_ids,location_types)
FROM job_posting WHERE right(id::text,1) IN ('1','2');
INSERT INTO checks
SELECT 'archive preserves inactive stamp and typed overlay', count(*)=2 AND bool_and(
 p.updated_at=b.updated_at AND p.payload_archive_generation IS NOT NULL AND v.titles='[0:1]={One,Two}'::text[])
FROM job_posting p JOIN baseline b USING (id) JOIN job_posting_with_inactive_payload v USING (id)
WHERE right(p.id::text,1) IN ('1','2');
SELECT public.jobseek_hydrate_posting_archive_payload('10000000-0000-0000-0000-000000000001');
INSERT INTO checks SELECT 'explicit inactive hydration preserves stamp',
 p.updated_at=b.updated_at AND p.payload_archive_generation IS NULL AND p.titles='[0:1]={One,Two}'::text[]
FROM job_posting p JOIN baseline b USING (id) WHERE right(p.id::text,1)='1';
UPDATE job_posting SET titles=ARRAY['real detail change'] WHERE right(id::text,1)='1';
CREATE ROLE material_archive_cdc_writer;
GRANT SELECT, UPDATE (is_active) ON public.job_posting TO material_archive_cdc_writer;
SET LOCAL ROLE material_archive_cdc_writer;
UPDATE job_posting SET is_active=true WHERE right(id::text,1)='2';
RESET ROLE;
DROP OWNED BY material_archive_cdc_writer;
DROP ROLE material_archive_cdc_writer;
UPDATE job_posting SET is_active=false WHERE right(id::text,1)='3';
UPDATE job_posting SET location_types=ARRAY['onsite'] WHERE right(id::text,1)='4';
UPDATE job_posting SET last_seen_at=clock_timestamp() WHERE right(id::text,1)='7';
UPDATE job_posting SET description_r2_hash=43 WHERE right(id::text,1)='8';
INSERT INTO job_posting_payload_archive
(posting_id,generation,source_updated_at,reconciliation_run_id,reconciliation_started_at,archive_manifest_sha256,
 titles,locales,location_ids,location_types)
SELECT p.id,gen_random_uuid(),p.updated_at,r.run_id,r.started_at,repeat('b',64),
       p.titles,p.locales,p.location_ids,p.location_types
FROM job_posting p CROSS JOIN cross_store_reconciliation_run r WHERE right(p.id::text,1) IN ('5','6');
UPDATE job_posting p SET titles='{}',locales='{}',location_ids=NULL,location_types=NULL,
 payload_archive_generation=a.generation,updated_at=p.updated_at + interval '1 second'
FROM job_posting_payload_archive a WHERE a.posting_id=p.id AND right(p.id::text,1)='5';
UPDATE job_posting p SET titles='{}',locales='{}',location_ids=NULL,location_types=NULL,
 payload_archive_generation=a.generation,employment_type='full_time'
FROM job_posting_payload_archive a WHERE a.posting_id=p.id AND right(p.id::text,1)='6';
INSERT INTO checks
SELECT CASE right(p.id::text,1)
 WHEN '1' THEN 'real detail title change stamps'
 WHEN '2' THEN 'relist stamps after restoring payload'
 WHEN '3' THEN 'active deactivation stamps'
 WHEN '4' THEN 'real location change stamps'
 WHEN '5' THEN 'explicit timestamp change with archive transition stamps'
 WHEN '6' THEN 'watched scalar change with archive transition stamps'
 WHEN '7' THEN 'existing last-seen-only behavior is unchanged'
 WHEN '8' THEN 'R2 pointer change stamps'
 END,
 CASE right(p.id::text,1) WHEN '7' THEN p.updated_at=b.updated_at ELSE p.updated_at>b.updated_at END
FROM job_posting p JOIN baseline b USING (id);
DO $$
BEGIN
  IF (SELECT count(*) FROM checks) <> 10 OR EXISTS(SELECT FROM checks WHERE NOT passed) THEN
    RAISE EXCEPTION 'archive CDC stamp verification failed for %',
        (SELECT string_agg(scenario, ', ' ORDER BY scenario) FROM checks WHERE NOT passed);
  END IF;
END;
$$;
