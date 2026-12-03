package main

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

func TestColdPostingEnrichmentRehydratesOnRelist(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	conn, dsn := migrationFixtureConnection(t, ctx, "jobseek_cold_enrichment_test")
	if _, err := migrateLocal(ctx, conn); err != nil {
		t.Fatal(err)
	}

	const (
		archivedID = "10000000-0000-0000-0000-000000000001"
		jsonNullID = "10000000-0000-0000-0000-000000000002"
		sqlNullID  = "10000000-0000-0000-0000-000000000003"
		newerID    = "10000000-0000-0000-0000-000000000004"
		sameHotID  = "10000000-0000-0000-0000-000000000005"
		clearID    = "10000000-0000-0000-0000-000000000006"
		proof      = "20000000-0000-0000-0000-000000000001"
		legacy     = "20000000-0000-0000-0000-000000000002"
		fullJSON   = `{"occupation":"Engineer","seniority":null,"technologies":["Go","SQL"],"details":{"large":9007199254740993}}`
		hotJSON    = `{"occupation":"Engineer","seniority":null,"technologies":["Go","SQL"]}`
		replace    = `{"occupation":"Engineer","newer":true}`
		condense   = "SELECT public.jobseek_condense_inactive_posting_enrichment($1::uuid,$2::uuid,$3,$4::jsonb)::text"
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
			t.Fatalf("expected PostgreSQL error %s, got %v", code, err)
		}
	}
	exec(`INSERT INTO job_board(id,company_id,board_url) VALUES
('30000000-0000-0000-0000-000000000001','30000000-0000-0000-0000-000000000002','https://example.test/board')`)
	insert := func(id string, enrichment any) time.Time {
		t.Helper()
		var updated time.Time
		err := conn.QueryRow(ctx, `INSERT INTO job_posting
 (id,company_id,board_id,source_url,source_identity,is_active,enrichment,description_r2_hash,titles)
VALUES ($1::uuid,'30000000-0000-0000-0000-000000000002','30000000-0000-0000-0000-000000000001',
 'https://example.test/'||$1::text,'provider:'||$1::text,false,$2::jsonb,9223372036854775805,ARRAY['Retained'])
RETURNING updated_at`, id, enrichment).Scan(&updated)
		if err != nil {
			t.Fatal(err)
		}
		return updated
	}
	stamp := insert(archivedID, fullJSON)
	jsonNullStamp := insert(jsonNullID, `null`)
	sqlNullStamp := insert(sqlNullID, nil)
	sameHotStamp := insert(sameHotID, fullJSON)
	clearStamp := insert(clearID, fullJSON)
	exec(`INSERT INTO cross_store_reconciliation_run
 (run_id,mode,target_scope,started_at,completed_at,status,partitions_completed,unresolved,active_postings_only)
VALUES ($1::uuid,'repair','typesense',clock_timestamp(),clock_timestamp(),'success',256,0,true),
       ($2::uuid,'repair','typesense',clock_timestamp(),clock_timestamp(),'success',256,0,false)`, proof, legacy)
	newerStamp := insert(newerID, fullJSON)
	exec(`INSERT INTO job_posting_source_alias (source_url,posting_id) VALUES ('https://example.test/alias',$1::uuid)`, archivedID)
	exec(`INSERT INTO lightpanda_b0_write_fence
 (job_posting_id,shard_id,routing_epoch,engine_owner,config_revision,payload_sha256,claim_token,claim_sequence,state)
VALUES ($1::uuid,'typed-cold-fixture',1,'python',1,repeat('0',64),'1:1',1,'revoked')`, archivedID)
	exec(`INSERT INTO descriptions(posting_id,locale,html,hash,r2_uploaded)
VALUES ($1::uuid,'en','<p>Retained</p>',9223372036854775805,true)`, archivedID)
	exec(`CREATE FUNCTION check_hydration_before_cdc() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.enrichment IS DISTINCT FROM 'null'::jsonb OR NEW.updated_at IS DISTINCT FROM OLD.updated_at THEN
        RAISE EXCEPTION 'hydration must finish before the CDC stamp';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER job_posting_archive_enrichment_z_test_before_cdc
BEFORE UPDATE OF is_active ON job_posting FOR EACH ROW
WHEN (NEW.id='10000000-0000-0000-0000-000000000002'::uuid AND NOT OLD.is_active AND NEW.is_active)
EXECUTE FUNCTION check_hydration_before_cdc()`)

	_, err := conn.Exec(ctx, condense, proof, archivedID, stamp, fullJSON)
	wantError(err, "55000")
	if err := saveCursor(ctx, conn, cursor{UpdatedAt: stamp, ID: archivedID}); err != nil {
		t.Fatal(err)
	}
	_, err = conn.Exec(ctx, condense, legacy, archivedID, stamp, fullJSON)
	wantError(err, "55000")
	_, err = conn.Exec(ctx, condense, proof, archivedID, stamp, replace)
	wantError(err, "40001")
	_, err = conn.Exec(ctx, condense, proof, jsonNullID, jsonNullStamp, `null`)
	wantError(err, "55000")
	if err := saveCursor(ctx, conn, cursor{UpdatedAt: newerStamp, ID: newerID}); err != nil {
		t.Fatal(err)
	}
	_, err = conn.Exec(ctx, condense, proof, newerID, newerStamp, fullJSON)
	wantError(err, "55000")

	other, err := pgx.Connect(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer other.Close(context.Background())
	for _, lock := range []struct {
		query string
		arg   any
	}{
		{`SELECT pg_advisory_xact_lock($1::bigint)`, exportCursorFenceID},
		{`SELECT id FROM job_posting WHERE id=$1::uuid FOR UPDATE`, archivedID},
	} {
		tx, err := other.Begin(ctx)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := tx.Exec(ctx, lock.query, lock.arg); err != nil {
			t.Fatal(err)
		}
		_, err = conn.Exec(ctx, condense, proof, archivedID, stamp, fullJSON)
		wantError(err, "55P03")
		if err := tx.Rollback(ctx); err != nil {
			t.Fatal(err)
		}
	}

	archive := func(id string, at time.Time, payload any) *string {
		t.Helper()
		var generation *string
		if err := conn.QueryRow(ctx, condense, proof, id, at, payload).Scan(&generation); err != nil {
			t.Fatal(err)
		}
		return generation
	}
	prior := archive(archivedID, stamp, fullJSON)
	if prior == nil || archive(jsonNullID, jsonNullStamp, `null`) == nil || archive(sqlNullID, sqlNullStamp, nil) != nil {
		t.Fatal("expected only nonempty cold payloads to receive a generation")
	}
	var matches bool
	if err := conn.QueryRow(ctx, `SELECT p.enrichment=$3::jsonb AND p.updated_at=$2
 AND a.enrichment=$4::jsonb AND a.generation=p.enrichment_archive_generation
FROM job_posting p JOIN job_posting_enrichment_archive a ON a.posting_id=p.id
WHERE p.id=$1::uuid`, archivedID, stamp, hotJSON, fullJSON).Scan(&matches); err != nil || !matches {
		t.Fatalf("cold payload or hot taxonomy projection differs, or CDC stamp moved: %t %v", matches, err)
	}
	_, err = conn.Exec(ctx, `SELECT * FROM public.jobseek_stage_inactive_posting_archive($1::uuid,NULL,100)`, proof)
	wantError(err, "55000")
	_, err = conn.Exec(ctx, `UPDATE job_posting SET enrichment_archive_generation=NULL WHERE id=$1::uuid`, archivedID)
	wantError(err, "55000")
	_, err = conn.Exec(ctx, `UPDATE job_posting_enrichment_archive SET generation=gen_random_uuid() WHERE posting_id=$1::uuid`, archivedID)
	wantError(err, "23503")
	_, err = conn.Exec(ctx, `DELETE FROM job_posting WHERE id=$1::uuid`, archivedID)
	wantError(err, "23503")
	exec(`UPDATE job_posting_enrichment_archive SET enrichment='{"occupation":"corrupt"}' WHERE posting_id=$1::uuid`, archivedID)
	_, err = conn.Exec(ctx, `UPDATE job_posting SET is_active=true WHERE id=$1::uuid`, archivedID)
	wantError(err, "55000")
	exec(`UPDATE job_posting_enrichment_archive SET enrichment=$2::jsonb WHERE posting_id=$1::uuid`, archivedID, fullJSON)

	// A failing statement must roll back both rehydration and cold consumption.
	_, err = conn.Exec(ctx, `UPDATE job_posting SET is_active=true,source_url=NULL WHERE id=$1::uuid`, archivedID)
	wantError(err, "23502")
	if err := conn.QueryRow(ctx, `SELECT NOT p.is_active AND a.enrichment=$3::jsonb AND a.generation=$2::uuid
FROM job_posting p JOIN job_posting_enrichment_archive a ON a.posting_id=p.id
WHERE p.id=$1::uuid`, archivedID, *prior, fullJSON).Scan(&matches); err != nil || !matches {
		t.Fatalf("failing relist changed canonical or cold data: %t %v", matches, err)
	}

	// An explicit new payload supersedes cold data even if the listing remains
	// dormant. A concurrent relist waits and sees that committed replacement.
	tx, err := other.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback(context.Background())
	if _, err := tx.Exec(ctx, `UPDATE job_posting SET enrichment=$2::jsonb WHERE id=$1::uuid`, archivedID, replace); err != nil {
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
RETURNING id=$1::uuid AND enrichment=$3::jsonb AND updated_at>$2 AND enrichment_archive_generation IS NULL
 AND description_r2_hash=9223372036854775805 AND source_identity='provider:'||$1::text`,
			archivedID, stamp, replace).Scan(&matches)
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
			t.Fatalf("relist did not wait for newer payload: %+v", result)
		default:
			time.Sleep(time.Millisecond)
		}
	}
	if err := tx.Commit(ctx); err != nil {
		t.Fatal(err)
	}
	result := <-finished
	if result.err != nil || !result.matches {
		t.Fatalf("relist overwrote a newer explicit payload: %+v", result)
	}

	// Runtime can hydrate via its canonical update privileges without receiving
	// direct permission to read or remove cold payloads.
	runtime, err := conn.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer runtime.Rollback(context.Background())
	if _, err := runtime.Exec(ctx, `CREATE ROLE cold_enrichment_runtime_fixture;
GRANT SELECT, UPDATE (is_active) ON job_posting TO cold_enrichment_runtime_fixture;
SET LOCAL ROLE cold_enrichment_runtime_fixture`); err != nil {
		t.Fatal(err)
	}
	if err := runtime.QueryRow(ctx, `SELECT has_table_privilege('public.job_posting_enrichment_archive','SELECT')`).Scan(&matches); err != nil || matches {
		t.Fatalf("runtime unexpectedly has direct cold payload access: %t %v", matches, err)
	}
	if err := runtime.QueryRow(ctx, `UPDATE job_posting SET is_active=true WHERE id=$1::uuid
RETURNING enrichment='null'::jsonb AND enrichment IS NOT NULL AND enrichment_archive_generation IS NULL`,
		jsonNullID).Scan(&matches); err != nil || !matches {
		t.Fatalf("legacy relist lost typed JSON null: %t %v", matches, err)
	}
	if _, err := runtime.Exec(ctx, `RESET ROLE;
DROP OWNED BY cold_enrichment_runtime_fixture;
DROP ROLE cold_enrichment_runtime_fixture`); err != nil {
		t.Fatal(err)
	}
	if err := runtime.Commit(ctx); err != nil {
		t.Fatal(err)
	}

	if archive(sameHotID, sameHotStamp, fullJSON) == nil || archive(clearID, clearStamp, fullJSON) == nil {
		t.Fatal("expected explicit replacement fixtures to archive")
	}
	for _, fixture := range []struct {
		id         string
		newPayload any
	}{{sameHotID, hotJSON}, {clearID, nil}} {
		if err := conn.QueryRow(ctx, `UPDATE job_posting SET is_active=true,enrichment=$2::jsonb WHERE id=$1::uuid
RETURNING enrichment IS NOT DISTINCT FROM $2::jsonb AND enrichment_archive_generation IS NULL`,
			fixture.id, fixture.newPayload).Scan(&matches); err != nil || !matches {
			t.Fatalf("relister's explicit payload was overwritten: %t %v", matches, err)
		}
	}
	if err := conn.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM job_posting_source_alias WHERE posting_id=$1::uuid)
 AND EXISTS (SELECT 1 FROM lightpanda_b0_write_fence WHERE job_posting_id=$1::uuid)
 AND EXISTS (SELECT 1 FROM descriptions WHERE posting_id=$1::uuid AND hash=9223372036854775805)
 AND NOT EXISTS(SELECT 1 FROM job_posting_enrichment_archive)
 AND EXISTS(SELECT 1 FROM job_posting WHERE id=$2::uuid AND enrichment IS NULL)`, archivedID, sqlNullID).Scan(&matches); err != nil || !matches {
		t.Fatalf("aliases, write fences, description references or SQL-null posting changed: %t %v", matches, err)
	}
}
