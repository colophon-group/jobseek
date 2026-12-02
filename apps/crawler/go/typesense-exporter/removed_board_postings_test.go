package main

import (
	"crypto/sha256"
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"

	queue "github.com/colophon-group/jobseek/apps/crawler/go/ordinary-queue"
	"github.com/jackc/pgx/v5"
)

func TestRemovedBoardRegistryRequiresExactCSV(t *testing.T) {
	data := []byte("board_url,metadata\nhttps://example.invalid/board,{}\n")
	path := filepath.Join(t.TempDir(), "boards.csv")
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	configured, err := readRemovedBoardRegistry(path, fmt.Sprintf("%x", sha256.Sum256(data)))
	if err != nil || !configured["https://example.invalid/board"] {
		t.Fatal("exact CSV was refused", err)
	}
	if _, err := readRemovedBoardRegistry(path, "different"); err == nil {
		t.Fatal("unattested CSV was accepted")
	}
}

func TestRemovedBoardPostingSweepRequiresUnchangedScopedPlan(t *testing.T) {
	ctx, conn, observer := registryTestDatabase(t)
	var company string
	if err := conn.QueryRow(ctx, "INSERT INTO company (slug,name) VALUES ('removed-board-test','Test') RETURNING id::text").Scan(&company); err != nil {
		t.Fatal(err)
	}
	var eligible string
	cutoff := time.Now().UTC().Truncate(time.Second).Add(-7 * 24 * time.Hour)
	stale := cutoff.Add(-time.Hour)
	recent := cutoff.Add(time.Hour)
	for _, fixture := range []struct {
		slug, status string
		receipt      bool
		seen         []*time.Time
	}{
		{"eligible", "disabled", true, []*time.Time{&stale}},
		{"configured", "disabled", true, []*time.Time{&stale}},
		{"no-receipt", "disabled", false, []*time.Time{&stale}},
		{"seen-recently", "disabled", true, []*time.Time{&stale, &recent}},
		{"unknown-last-seen", "disabled", true, []*time.Time{&stale, nil}},
		{"quarantined", "quarantined", true, []*time.Time{&stale}},
	} {
		var board string
		url := "https://example.invalid/" + fixture.slug
		err := conn.QueryRow(ctx, `
INSERT INTO job_board (company_id,board_slug,board_url,crawler_type,board_status,is_enabled,metadata)
VALUES ($1::uuid,$2,$3,'dom',$4,$4<>'disabled',
        CASE WHEN $5 THEN jsonb_build_object('_configuration_removal_receipt',
             jsonb_build_object('board_url',$3::text,'board_slug',$2::text,'removed_at',$6::timestamptz))
             ELSE '{}'::jsonb END)
RETURNING id::text`, company, fixture.slug, url, fixture.status, fixture.receipt, recent).Scan(&board)
		if err != nil {
			t.Fatal(err)
		}
		if fixture.slug == "eligible" {
			eligible = board
		}
		for i, seen := range fixture.seen {
			if _, err := conn.Exec(ctx, `
INSERT INTO job_posting (company_id,board_id,source_url,is_active,last_seen_at,next_scrape_at,updated_at)
VALUES ($1::uuid,$2::uuid,$3,true,$4,now()+interval '1 day',$5)`, company, board, fmt.Sprintf("%s/%d", url, i), seen, stale); err != nil {
				t.Fatal(err)
			}
		}
	}
	configured := map[string]bool{"https://example.invalid/configured": true}
	inspect := func() removedBoardSweepSummary {
		t.Helper()
		summary, err := sweepRemovedBoardPostings(ctx, conn, configured, "fixture-csv-sha", "fixture-revision", cutoff, "")
		if err != nil {
			t.Fatal(err)
		}
		return summary
	}
	initial := inspect()
	if initial.Boards != 1 || initial.Candidates != 1 || initial.Updated != 0 {
		t.Fatalf("dry run included records outside the receipt-backed scope: %+v", initial)
	}
	if _, err := observer.Exec(ctx, "UPDATE job_posting SET last_seen_at=last_seen_at+interval '1 minute' WHERE board_id=$1::uuid", eligible); err != nil {
		t.Fatal(err)
	}
	if _, err := sweepRemovedBoardPostings(ctx, conn, configured, "fixture-csv-sha", "fixture-revision", cutoff, initial.SHA256); err == nil {
		t.Fatal("repair accepted changed source evidence")
	}
	fresh := inspect()
	if fresh.SHA256 == initial.SHA256 || fresh.Candidates != 1 {
		t.Fatal("dry-run digest missed the change")
	}
	writer, err := observer.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Rollback(ctx)
	if _, err := writer.Exec(ctx, "SELECT pg_advisory_xact_lock_shared($1)", queue.OrdinaryLeaseBarrier); err != nil {
		t.Fatal(err)
	}
	blocked, err := pgx.ConnectConfig(ctx, conn.Config())
	if err != nil {
		t.Fatal(err)
	}
	defer blocked.Close(ctx)
	var searchPath string
	if err := conn.QueryRow(ctx, "SHOW search_path").Scan(&searchPath); err != nil {
		t.Fatal(err)
	}
	if _, err := blocked.Exec(ctx, "SELECT set_config('search_path',$1,false)", searchPath); err != nil {
		t.Fatal(err)
	}
	if _, err := blocked.Exec(ctx, "SET lock_timeout='20ms'"); err != nil {
		t.Fatal(err)
	}
	if _, err := sweepRemovedBoardPostings(ctx, blocked, configured, "fixture-csv-sha", "fixture-revision", cutoff, fresh.SHA256); err == nil || err.Error() != "native writer barrier unavailable for removed board repair" {
		t.Fatal("repair did not stop at the held ordinary writer barrier", err)
	}
	if err := writer.Rollback(ctx); err != nil {
		t.Fatal(err)
	}
	if got := inspect(); got != fresh {
		t.Fatal("failed repair during writer contention modified the plan")
	}

	repaired, err := sweepRemovedBoardPostings(ctx, conn, configured, "fixture-csv-sha", "fixture-revision", cutoff, fresh.SHA256)
	if err != nil || repaired.Updated != 1 || repaired.SHA256 != fresh.SHA256 {
		t.Fatal("matching dry run did not repair one exact row", repaired, err)
	}
	var active, tombstoned int
	if err := observer.QueryRow(ctx, `
SELECT count(*) FILTER (WHERE is_active),
       count(*) FILTER (WHERE NOT is_active AND board_id=$1::uuid AND next_scrape_at IS NULL AND updated_at>$2)
FROM job_posting`, eligible, stale).Scan(&active, &tombstoned); err != nil || active != 7 || tombstoned != 1 {
		t.Fatal("repair failed to publish a CDC tombstone or changed an out-of-scope row", active, tombstoned, err)
	}
	if remaining := inspect(); remaining.Candidates != 0 {
		t.Fatal("completed cohort did not converge", remaining)
	}
}
