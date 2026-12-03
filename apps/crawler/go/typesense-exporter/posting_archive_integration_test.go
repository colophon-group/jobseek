package main

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

func TestPostingArchiveRequiresAcknowledgedInactiveRowsAndPreservesIdentity(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	conn, dsn := migrationFixtureConnection(t, ctx, "jobseek_posting_archive_test")
	if _, err := migrateLocal(ctx, conn); err != nil {
		t.Fatal(err)
	}
	exec := func(sql string, args ...any) {
		t.Helper()
		if _, err := conn.Exec(ctx, sql, args...); err != nil {
			t.Fatal(err)
		}
	}
	const (
		activeID       = "00000000-0000-0000-0000-000000000001"
		unackedID      = "00000000-0000-0000-0000-000000000002"
		newerID        = "00000000-0000-0000-0000-000000000003"
		proofID        = "20000000-0000-0000-0000-000000000001"
		legacyProofID  = "20000000-0000-0000-0000-000000000002"
		partialProofID = "20000000-0000-0000-0000-000000000003"
		pendingProofID = "20000000-0000-0000-0000-000000000004"
		archivePage    = `SELECT scanned_count, archived_count, next_posting_id::text
FROM public.jobseek_stage_inactive_posting_archive($1::uuid, $2::uuid, $3)`
	)
	exec(`INSERT INTO job_board (id, company_id, board_slug, board_url) VALUES
('10000000-0000-0000-0000-000000000001', '10000000-0000-0000-0000-000000000002',
 'archive-fixture', 'https://example.test/board')`)
	insert := func(id, source string, active bool) time.Time {
		t.Helper()
		var updated time.Time
		err := conn.QueryRow(ctx, `INSERT INTO job_posting
 (id, company_id, board_id, source_url, is_active, locales, titles, description_r2_hash, enrichment, experience_min)
VALUES ($1::uuid, '10000000-0000-0000-0000-000000000002', '10000000-0000-0000-0000-000000000001',
 $2, $3, '{en,de}', ARRAY['Researcher', 'Forscherin'], 9223372036854775805, '{"variable":[1,null]}', 1.5)
RETURNING updated_at`, id, source, active).Scan(&updated)
		if err != nil {
			t.Fatal(err)
		}
		return updated
	}
	firstStamp := insert(zeroUUID, "https://example.test/posting", false)
	insert(activeID, "https://example.test/active", true)
	insert(unackedID, "https://example.test/unacknowledged", false)
	exec(`INSERT INTO cross_store_reconciliation_run
 (run_id, mode, target_scope, started_at, completed_at, status, partitions_completed, unresolved, active_postings_only)
VALUES ($1::uuid, 'repair', 'typesense', clock_timestamp(), clock_timestamp(), 'success', 256, 0, true),
       ($2::uuid, 'repair', 'typesense', clock_timestamp(), clock_timestamp(), 'success', 256, 0, false),
       ($3::uuid, 'repair', 'typesense', clock_timestamp(), clock_timestamp(), 'success', 255, 0, true),
       ($4::uuid, 'repair', 'typesense', clock_timestamp(), clock_timestamp(), 'success', 256, 1, true)`,
		proofID, legacyProofID, partialProofID, pendingProofID)
	lastStamp := insert(newerID, "https://example.test/after-proof", false)
	exec(`INSERT INTO job_posting_source_alias (source_url, posting_id) VALUES ('https://example.test/alias', $1::uuid)`, zeroUUID)
	exec(`INSERT INTO descriptions (posting_id, locale, html, hash, r2_uploaded)
VALUES ($1::uuid, 'en', '<p>Original description</p>', 9223372036854775805, true)`, zeroUUID)
	exec(`INSERT INTO lightpanda_b0_write_fence
 (job_posting_id, shard_id, routing_epoch, engine_owner, config_revision, payload_sha256, claim_token, claim_sequence, state)
VALUES ($1::uuid, 'archive-fixture', 1, 'python', 1, repeat('0', 64), '1:1', 1, 'revoked')`, zeroUUID)

	wantError := func(err error, code string) {
		t.Helper()
		var failure *pgconn.PgError
		if !errors.As(err, &failure) || failure.Code != code {
			t.Fatalf("expected PostgreSQL error %s, got %v", code, err)
		}
	}
	for _, run := range []string{legacyProofID, partialProofID, pendingProofID, proofID} {
		_, err := conn.Exec(ctx, archivePage, run, nil, 2)
		wantError(err, "55000")
	}
	_, err := conn.Exec(ctx, archivePage, proofID, nil, 1001)
	wantError(err, "22023")
	if err := saveCursor(ctx, conn, cursor{UpdatedAt: firstStamp, ID: zeroUUID}); err != nil {
		t.Fatal(err)
	}
	for _, run := range []string{legacyProofID, partialProofID, pendingProofID} {
		_, err := conn.Exec(ctx, archivePage, run, nil, 2)
		wantError(err, "55000")
	}

	other, err := pgx.Connect(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer other.Close(ctx)
	for _, lock := range []struct {
		query string
		arg   any
	}{
		{`SELECT pg_advisory_xact_lock($1::bigint)`, exportCursorFenceID},
		{`SELECT id FROM job_posting WHERE id = $1::uuid FOR UPDATE`, zeroUUID},
	} {
		tx, err := other.Begin(ctx)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := tx.Exec(ctx, lock.query, lock.arg); err != nil {
			t.Fatal(err)
		}
		_, err = conn.Exec(ctx, archivePage, proofID, nil, 2)
		wantError(err, "55P03")
		if err := tx.Rollback(ctx); err != nil {
			t.Fatal(err)
		}
	}

	wantPage := func(after any, scanned, archived int, next string) {
		t.Helper()
		var gotScanned, gotArchived int
		var gotNext *string
		err := conn.QueryRow(ctx, archivePage, proofID, after, 2).Scan(&gotScanned, &gotArchived, &gotNext)
		if err != nil {
			t.Fatal(err)
		}
		if gotScanned != scanned || gotArchived != archived || (next == "" && gotNext != nil) ||
			(next != "" && (gotNext == nil || *gotNext != next)) {
			t.Fatalf("after %v got scanned=%d archived=%d next=%v, want %d, %d, %s",
				after, gotScanned, gotArchived, gotNext, scanned, archived, next)
		}
	}
	wantPage(nil, 2, 1, activeID)
	wantPage(nil, 2, 0, activeID)
	wantPage(activeID, 2, 0, newerID)
	wantPage(newerID, 0, 0, "")
	if err := saveCursor(ctx, conn, cursor{UpdatedAt: lastStamp, ID: newerID}); err != nil {
		t.Fatal(err)
	}
	wantPage(activeID, 2, 1, newerID)

	var exactSnapshot bool
	err = conn.QueryRow(ctx, `SELECT archive.payload = to_jsonb(posting)
   AND archive.payload = to_jsonb(jsonb_populate_record(NULL::public.job_posting, archive.payload))
   AND archive.source_updated_at = posting.updated_at
   AND archive.reconciliation_run_id = $2::uuid
FROM job_posting_archive archive JOIN job_posting posting ON posting.id = archive.posting_id
WHERE posting.id = $1::uuid`, zeroUUID, proofID).Scan(&exactSnapshot)
	if err != nil || !exactSnapshot {
		t.Fatalf("expected a complete typed snapshot, got %t, %v", exactSnapshot, err)
	}

	// A provider relist uses the same globally unique source identity and UUID.
	var actualID string
	err = conn.QueryRow(ctx, `INSERT INTO job_posting (id, company_id, board_id, source_url, is_active)
 SELECT gen_random_uuid(), company_id, board_id, source_url, true FROM job_posting WHERE id = $1::uuid
 ON CONFLICT (source_identity) DO UPDATE SET is_active = EXCLUDED.is_active
 RETURNING id::text`, zeroUUID).Scan(&actualID)
	if err != nil || actualID != zeroUUID {
		t.Fatalf("relist UUID = %s, %v", actualID, err)
	}
	wantPage(nil, 2, 0, activeID)
	_, err = conn.Exec(ctx, `DELETE FROM job_posting WHERE id = $1::uuid`, zeroUUID)
	wantError(err, "23503")
	var referencesIntact bool
	err = conn.QueryRow(ctx, `SELECT posting.is_active AND posting.source_identity = 'https://example.test/posting'
   AND posting.titles = ARRAY['Researcher', 'Forscherin']
   AND archive.payload -> 'is_active' = 'false'::jsonb
   AND alias.posting_id = posting.id AND fence.state = 'revoked'
   AND descriptions.r2_uploaded AND descriptions.hash = posting.description_r2_hash
FROM job_posting posting
JOIN job_posting_archive archive ON archive.posting_id = posting.id
JOIN job_posting_source_alias alias ON alias.posting_id = posting.id
JOIN lightpanda_b0_write_fence fence ON fence.job_posting_id = posting.id
JOIN descriptions ON descriptions.posting_id = posting.id
WHERE posting.id = $1::uuid`, zeroUUID).Scan(&referencesIntact)
	if err != nil || !referencesIntact {
		t.Fatalf("expected canonical relist and all archived references to survive, got %t, %v", referencesIntact, err)
	}
}
