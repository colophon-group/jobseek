package main

import (
	"context"
	"errors"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

func TestMaterialPostingArchiveRoundTrip(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	location := os.Getenv("JOBSEEK_MATERIAL_ARCHIVE_TEST_TABLESPACE_PATH")
	ownsTablespace, ownsFeedRole := false, false
	t.Cleanup(func() {
		if !ownsTablespace && !ownsFeedRole {
			return
		}
		cleanup, stop := context.WithTimeout(context.Background(), 5*time.Second)
		defer stop()
		admin, err := pgx.Connect(cleanup, os.Getenv("JOBSEEK_ORDINARY_QUEUE_TEST_DATABASE_URL"))
		if err != nil {
			t.Error(err)
			return
		}
		defer admin.Close(cleanup)
		if ownsTablespace {
			if _, err := admin.Exec(cleanup, "DROP TABLESPACE jobseek_posting_archive"); err != nil {
				t.Error(err)
			}
		}
		if ownsFeedRole {
			if _, err := admin.Exec(cleanup, "DROP ROLE justup_feed_readonly"); err != nil {
				t.Error(err)
			}
		}
	})
	conn, dsn := migrationFixtureConnection(t, ctx, "jobseek_material_archive_test")
	if _, err := migrateLocal(ctx, conn); err != nil {
		t.Fatal(err)
	}
	const (
		postingID = "10000000-0000-0000-0000-000000000001"
		secondID  = "10000000-0000-0000-0000-000000000002"
		newerID   = "10000000-0000-0000-0000-000000000003"
		proof     = "20000000-0000-0000-0000-000000000001"
		legacy    = "20000000-0000-0000-0000-000000000002"
		titles    = `[0:1]={Engineer,Forscherin}`
		locales   = `[0:1]={en,de}`
		locTypes  = `[0:1]={remote,onsite}`
		locIDs    = `[-1:0]={42,55}`
		condense  = `SELECT public.jobseek_condense_inactive_posting_payload(
  $1::uuid,$2::uuid,$3,$4::text[],$5::text[],$6::integer[],$7::text[])::text`
	)
	exec := func(query string, args ...any) {
		t.Helper()
		if _, err := conn.Exec(ctx, query, args...); err != nil {
			t.Fatal(err)
		}
	}
	wantError := func(err error, code string) {
		t.Helper()
		var failure *pgconn.PgError
		if !errors.As(err, &failure) || failure.Code != code {
			t.Fatalf("expected PostgreSQL %s, got %v", code, err)
		}
	}
	want := func(query string, args ...any) {
		t.Helper()
		var ok bool
		if err := conn.QueryRow(ctx, query, args...).Scan(&ok); err != nil || !ok {
			t.Fatalf("archive assertion = %t, %v\n%s", ok, err, query)
		}
	}
	want(`SELECT (
    SELECT array_agg(attname || ':' || format_type(atttypid,atttypmod) ORDER BY attnum)
    FROM pg_attribute WHERE attrelid='public.job_posting'::regclass AND attnum>0 AND NOT attisdropped
      AND attname <> 'payload_archive_generation'
) = (
    SELECT array_agg(attname || ':' || format_type(atttypid,atttypmod) ORDER BY attnum)
    FROM pg_attribute WHERE attrelid='public.job_posting_with_inactive_payload'::regclass AND attnum>0 AND NOT attisdropped
)`)
	const productionLocation = "/var/lib/postgresql/cold/jobseek_posting_archive"
	const productionAttest = `SELECT public.jobseek_enable_posting_payload_archive(repeat('a',40),repeat('b',64))`
	const explicitAttest = `SELECT public.jobseek_enable_posting_payload_archive(repeat('a',40),repeat('b',64),$1::text)`
	attest := func() {
		t.Helper()
		if location == "" {
			exec(productionAttest)
		} else {
			exec(explicitAttest, location)
		}
	}
	_, err := conn.Exec(ctx, productionAttest)
	wantError(err, "55000")

	if location != "" {
		u, err := url.Parse(dsn)
		if err != nil || u.Hostname() != "127.0.0.1" || !filepath.IsAbs(location) ||
			!strings.HasPrefix(filepath.Base(location), "jobseek-cold-fixture-") {
			t.Fatal("cold tablespace path must be an owned scratch fixture")
		}
		var create string
		if err := conn.QueryRow(ctx, "SELECT format('CREATE TABLESPACE jobseek_posting_archive LOCATION %L',$1::text)", location).Scan(&create); err != nil {
			t.Fatal(err)
		}
		exec(create)
		ownsTablespace = true
		exec(`ALTER TABLE public.job_posting_payload_archive SET TABLESPACE jobseek_posting_archive`)
		_, err = conn.Exec(ctx, explicitAttest, location)
		wantError(err, "55000") // Moving the heap does not move its regular indexes.
		exec(`ALTER INDEX public.job_posting_payload_archive_pkey SET TABLESPACE jobseek_posting_archive;
ALTER INDEX public.job_posting_payload_archive_posting_id_generation_key SET TABLESPACE jobseek_posting_archive`)
		exec(`CREATE ROLE justup_feed_readonly`)
		ownsFeedRole = true
		_, err = conn.Exec(ctx, explicitAttest, location)
		wantError(err, "55000")
		exec(`GRANT SELECT ON public.job_posting_with_inactive_payload TO justup_feed_readonly`)
		_, err = conn.Exec(ctx, explicitAttest, location)
		wantError(err, "55000") // The licensed role is restricted to its column allowlist.
		exec(`REVOKE SELECT ON public.job_posting_with_inactive_payload FROM justup_feed_readonly;
GRANT SELECT (company_id,description_r2_hash,employment_type,experience_max,experience_min,
 first_seen_at,id,is_active,last_seen_at,locales,location_ids,location_types,occupation_id,salary_currency,
 salary_max,salary_min,salary_period,seniority_id,source_url,tdm_reserved,titles,updated_at)
 ON public.job_posting_with_inactive_payload TO justup_feed_readonly`)
		_, err = conn.Exec(ctx, productionAttest)
		wantError(err, "55000") // The named, correctly placed tablespace still needs the expected path.
		_, err = conn.Exec(ctx, explicitAttest, location+"/unattested")
		wantError(err, "55000")
	} else {
		// Hosted CI may run PostgreSQL on a different filesystem from the test
		// binary. A local run can supply an empty path to test real placement.
		exec(`CREATE OR REPLACE FUNCTION public.jobseek_posting_payload_archive_storage(expected_location text)
RETURNS oid LANGUAGE sql SET search_path = pg_catalog AS $$ SELECT oid FROM pg_tablespace WHERE spcname='pg_default' $$`)
	}

	exec(`INSERT INTO job_board (id,company_id,board_url) VALUES
('30000000-0000-0000-0000-000000000001','30000000-0000-0000-0000-000000000002','https://example.test/board')`)
	insert := func(id string, locationIDs any) time.Time {
		t.Helper()
		var updated time.Time
		err := conn.QueryRow(ctx, `INSERT INTO job_posting
 (id,company_id,board_id,source_url,source_identity,is_active,titles,locales,location_ids,location_types,description_r2_hash)
VALUES ($1::uuid,'30000000-0000-0000-0000-000000000002','30000000-0000-0000-0000-000000000001',
 'https://example.test/'||$1::text,'provider:'||$1::text,false,$2::text[],$3::text[],$4::integer[],$5::text[],9223372036854775805)
RETURNING updated_at`, id, titles, locales, locationIDs, locTypes).Scan(&updated)
		if err != nil {
			t.Fatal(err)
		}
		return updated
	}
	stamp := insert(postingID, nil)
	secondStamp := insert(secondID, locIDs)
	exec(`INSERT INTO cross_store_reconciliation_run
 (run_id,mode,target_scope,started_at,completed_at,status,partitions_completed,unresolved,active_postings_only)
VALUES ($1::uuid,'repair','typesense',clock_timestamp(),clock_timestamp(),'success',256,0,true),
       ($2::uuid,'repair','typesense',clock_timestamp(),clock_timestamp(),'success',256,0,false)`, proof, legacy)
	newerStamp := insert(newerID, nil)
	_, err = conn.Exec(ctx, condense, proof, postingID, stamp, titles, locales, nil, locTypes)
	wantError(err, "55000") // Ready row still absent.
	attest()
	recordedLocation := productionLocation
	if location != "" {
		recordedLocation = location
	}
	want(`SELECT tablespace_location=$1 FROM public.job_posting_payload_archive_ready`, recordedLocation)
	_, err = conn.Exec(ctx, condense, proof, postingID, stamp, titles, locales, nil, locTypes)
	wantError(err, "55000") // Ready, but no cursor acknowledgement.
	if err := saveCursor(ctx, conn, cursor{UpdatedAt: stamp, ID: postingID}); err != nil {
		t.Fatal(err)
	}
	_, err = conn.Exec(ctx, condense, proof, secondID, secondStamp, titles, locales, locIDs, locTypes)
	wantError(err, "55000")
	if err := saveCursor(ctx, conn, cursor{UpdatedAt: newerStamp, ID: newerID}); err != nil {
		t.Fatal(err)
	}
	if location != "" {
		exec(`UPDATE public.job_posting_payload_archive_ready SET tablespace_location=$1`, location+"/unattested")
		_, err = conn.Exec(ctx, condense, proof, postingID, stamp, titles, locales, nil, locTypes)
		wantError(err, "55000") // No physical write after path drift.
		attest()
	}
	exec(`UPDATE public.job_posting_payload_archive_ready SET tablespace_oid=0`)
	_, err = conn.Exec(ctx, condense, proof, postingID, stamp, titles, locales, nil, locTypes)
	wantError(err, "55000") // The name and location alone do not authorize a different tablespace.
	attest()
	_, err = conn.Exec(ctx, condense, legacy, postingID, stamp, titles, locales, nil, locTypes)
	wantError(err, "55000")
	_, err = conn.Exec(ctx, condense, proof, newerID, newerStamp, titles, locales, nil, locTypes)
	wantError(err, "55000")
	_, err = conn.Exec(ctx, condense, proof, postingID, stamp, `{Engineer,Forscherin}`, locales, nil, locTypes)
	wantError(err, "40001") // Equal elements with different lower bounds are a different payload.
	_, err = conn.Exec(ctx, condense, proof, postingID, stamp, titles, locales, "{}", locTypes)
	wantError(err, "40001") // SQL NULL and an empty array have different meanings.

	exec(`INSERT INTO job_posting_source_alias (source_url,posting_id) VALUES ('https://example.test/alias',$1::uuid)`, postingID)
	exec(`INSERT INTO lightpanda_b0_write_fence
 (job_posting_id,shard_id,routing_epoch,engine_owner,config_revision,payload_sha256,claim_token,claim_sequence,state)
VALUES ($1::uuid,'typed-material-fixture',1,'python',1,repeat('0',64),'1:1',1,'revoked')`, postingID)
	exec(`INSERT INTO descriptions(posting_id,locale,html,hash,r2_uploaded)
VALUES ($1::uuid,'en','<p>Retained</p>',9223372036854775805,true)`, postingID)

	other, err := pgx.Connect(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer other.Close(context.Background())
	if _, err := other.Exec(ctx, `SELECT pg_advisory_lock($1::bigint)`, cdcWriterBarrierID); err != nil {
		t.Fatal(err)
	}
	_, err = conn.Exec(ctx, `SELECT public.jobseek_hydrate_posting_archive_payload($1::uuid)`, postingID)
	wantError(err, "55P03") // Even a hot-row caller must take the barrier before the row lock.
	if _, err := other.Exec(ctx, `SELECT pg_advisory_unlock($1::bigint)`, cdcWriterBarrierID); err != nil {
		t.Fatal(err)
	}
	tx, err := other.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback(context.Background())
	if _, err := tx.Exec(ctx, `SELECT id FROM job_posting WHERE id=$1::uuid FOR UPDATE`, postingID); err != nil {
		t.Fatal(err)
	}
	_, err = conn.Exec(ctx, condense, proof, postingID, stamp, titles, locales, nil, locTypes)
	wantError(err, "55P03")
	if err := tx.Rollback(ctx); err != nil {
		t.Fatal(err)
	}

	archive := func(id string, updated time.Time, locationIDs any) string {
		t.Helper()
		var generation string
		if err := conn.QueryRow(ctx, condense, proof, id, updated, titles, locales, locationIDs, locTypes).Scan(&generation); err != nil {
			t.Fatal(err)
		}
		return generation
	}
	generation := archive(postingID, stamp, nil)
	archive(secondID, secondStamp, locIDs)
	_, err = conn.Exec(ctx, condense, proof, postingID, stamp, titles, locales, nil, locTypes)
	wantError(err, "40001")
	want(`SELECT NOT p.is_active AND p.titles='{}' AND p.locales='{}' AND p.location_types IS NULL
 AND p.payload_archive_generation=$2::uuid AND f.titles=$3::text[] AND f.locales=$4::text[]
 AND f.location_ids IS NULL AND f.location_types=$5::text[] AND f.source_identity='provider:'||$1::text
FROM job_posting p JOIN job_posting_with_inactive_payload f USING (id) WHERE p.id=$1::uuid`,
		postingID, generation, titles, locales, locTypes)
	if ownsFeedRole {
		reader, err := conn.Begin(ctx)
		if err != nil {
			t.Fatal(err)
		}
		defer reader.Rollback(context.Background())
		if _, err := reader.Exec(ctx, "SET LOCAL ROLE justup_feed_readonly"); err != nil {
			t.Fatal(err)
		}
		var archiveTitle string
		if err := reader.QueryRow(ctx, `SELECT titles::text FROM public.job_posting_with_inactive_payload WHERE id=$1::uuid`, postingID).Scan(&archiveTitle); err != nil || archiveTitle != titles {
			t.Fatalf("licensed feed sees incorrect title %q: %v", archiveTitle, err)
		}
		if err := reader.Rollback(ctx); err != nil {
			t.Fatal(err)
		}
	}

	_, err = conn.Exec(ctx, `UPDATE job_posting SET titles=COALESCE(NULL::text[],titles) WHERE id=$1::uuid`, postingID)
	wantError(err, "55000")
	_, err = conn.Exec(ctx, `UPDATE job_posting SET payload_archive_generation=NULL WHERE id=$1::uuid`, postingID)
	wantError(err, "55000")
	_, err = conn.Exec(ctx, `UPDATE job_posting_payload_archive SET generation=gen_random_uuid() WHERE posting_id=$1::uuid`, postingID)
	wantError(err, "23503")
	_, err = conn.Exec(ctx, `DELETE FROM job_posting WHERE id=$1::uuid`, postingID)
	wantError(err, "23503")
	_, err = conn.Exec(ctx, `UPDATE job_posting SET is_active=true,source_url=NULL WHERE id=$1::uuid`, postingID)
	wantError(err, "23502")
	want(`SELECT NOT p.is_active AND p.payload_archive_generation=a.generation
FROM job_posting p JOIN job_posting_payload_archive a ON a.posting_id=p.id WHERE p.id=$1::uuid`, postingID)
	// Advance the proof/cursor so the legacy staging operation selects the
	// condensed rows and exercises its explicit guard.
	exec(`UPDATE cross_store_reconciliation_run SET started_at=clock_timestamp(),completed_at=clock_timestamp() WHERE run_id=$1::uuid`, proof)
	var latest cursor
	if err := conn.QueryRow(ctx, `SELECT updated_at,id::text FROM job_posting ORDER BY updated_at DESC,id DESC LIMIT 1`).Scan(&latest.UpdatedAt, &latest.ID); err != nil {
		t.Fatal(err)
	}
	if err := saveCursor(ctx, conn, latest); err != nil {
		t.Fatal(err)
	}
	_, err = conn.Exec(ctx, `SELECT * FROM public.jobseek_stage_inactive_posting_archive($1::uuid,NULL,100)`, proof)
	wantError(err, "55000")

	var preRelistStamp time.Time
	if err := conn.QueryRow(ctx, `SELECT updated_at FROM job_posting WHERE id=$1::uuid`, postingID).Scan(&preRelistStamp); err != nil {
		t.Fatal(err)
	}
	exec(`CREATE FUNCTION check_payload_before_cdc() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.titles = '{}'::text[] OR NEW.payload_archive_generation IS NOT NULL
       OR NEW.updated_at IS DISTINCT FROM OLD.updated_at THEN
        RAISE EXCEPTION 'typed payload must be restored before the CDC timestamp';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER job_posting_archive_payload_z_test_before_cdc
BEFORE UPDATE OF is_active ON job_posting FOR EACH ROW WHEN (OLD.payload_archive_generation IS NOT NULL AND NEW.is_active)
EXECUTE FUNCTION check_payload_before_cdc()`)
	var matches bool
	if err := conn.QueryRow(ctx, `UPDATE job_posting SET is_active=true WHERE id=$1::uuid
RETURNING is_active AND updated_at>$2 AND payload_archive_generation IS NULL AND titles=$3::text[]
 AND locales=$4::text[] AND location_ids IS NULL AND location_types=$5::text[]`, postingID,
		preRelistStamp, titles, locales, locTypes).Scan(&matches); err != nil || !matches {
		t.Fatalf("legacy relist failed typed hydration: %t %v", matches, err)
	}

	tx, err = other.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback(context.Background())
	if err := tx.QueryRow(ctx, `SELECT public.jobseek_hydrate_posting_archive_payload($1::uuid)`, secondID).Scan(&matches); err != nil || !matches {
		t.Fatalf("explicit hydration failed: %t %v", matches, err)
	}
	if _, err := tx.Exec(ctx, `UPDATE job_posting SET titles=COALESCE(NULL::text[],titles),locales=ARRAY['fr'] WHERE id=$1::uuid`, secondID); err != nil {
		t.Fatal(err)
	}
	type relistResult struct {
		matches bool
		err     error
	}
	finished := make(chan relistResult, 1)
	go func() {
		var matches bool
		err := conn.QueryRow(ctx, `UPDATE job_posting SET is_active=true WHERE id=$1::uuid
RETURNING titles=$2::text[] AND location_ids=$3::integer[] AND locales=ARRAY['fr']
 AND payload_archive_generation IS NULL`, secondID, titles, locIDs).Scan(&matches)
		finished <- relistResult{matches: matches, err: err}
	}()
	for {
		var waiting bool
		if err := tx.QueryRow(ctx, `SELECT $1=ANY(pg_blocking_pids($2))`, other.PgConn().PID(), conn.PgConn().PID()).Scan(&waiting); err != nil {
			t.Fatal(err)
		}
		if waiting {
			break
		}
		select {
		case result := <-finished:
			t.Fatalf("relist did not wait for earlier explicit hydration: %+v", result)
		default:
			time.Sleep(time.Millisecond)
		}
	}
	if err := tx.Commit(ctx); err != nil {
		t.Fatal(err)
	}
	result := <-finished
	if result.err != nil || !result.matches {
		t.Fatalf("relist overwrote the concurrently committed replacement: %+v", result)
	}
	want(`SELECT EXISTS (SELECT FROM job_posting_source_alias WHERE posting_id=$1::uuid)
 AND EXISTS (SELECT FROM lightpanda_b0_write_fence WHERE job_posting_id=$1::uuid)
 AND EXISTS (SELECT FROM descriptions WHERE posting_id=$1::uuid AND hash=9223372036854775805)
 AND NOT EXISTS (SELECT FROM job_posting_payload_archive)`, postingID)
}

func TestPostingPayloadRepresentationPreservesCDCStamp(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	conn, _ := migrationFixtureConnection(t, ctx, "jobseek_material_archive_test")
	if _, err := migrateLocal(ctx, conn); err != nil {
		t.Fatal(err)
	}
	body, err := os.ReadFile("testdata/posting_payload_cdc_contract.sql")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := conn.Exec(ctx, string(body)); err != nil {
		t.Fatal(err)
	}
}
