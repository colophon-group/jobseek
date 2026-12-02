package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/signal"
	"slices"
	"syscall"
	"time"

	queue "github.com/colophon-group/jobseek/apps/crawler/go/ordinary-queue"
	"github.com/jackc/pgx/v5"
)

const removedBoardPostingLimit = 1000

var errRemovedBoardSweepPlanChanged = errors.New("removed board repair requires a fresh matching non-empty dry run")

type removedBoard struct {
	ID, URL, RemovedAt string
}

type removedBoardPosting struct {
	ID, BoardID       string
	LastSeen, Updated time.Time
}

type removedBoardSweepSummary struct {
	Boards     int    `json:"boards"`
	Candidates int    `json:"candidates"`
	Updated    int    `json:"updated"`
	SHA256     string `json:"sha256"`
}

func readRemovedBoardRegistry(path, expectedSHA string) (map[string]bool, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, errors.New("active boards CSV unavailable")
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, 128<<20+1))
	if err != nil || len(data) > 128<<20 || fmt.Sprintf("%x", sha256.Sum256(data)) != expectedSHA {
		return nil, errors.New("active boards CSV failed digest verification")
	}
	table, err := parseRegistryCSV(data)
	if err != nil || !slices.Contains(table.Columns, "board_url") || len(table.Rows) == 0 {
		return nil, errors.New("active boards CSV failed parsing")
	}
	configured := make(map[string]bool, len(table.Rows))
	for _, row := range table.Rows {
		url := registryTrim(registryText(row, "board_url"))
		if url == "" {
			return nil, errors.New("active boards CSV has an empty board URL")
		}
		configured[url] = true
	}
	return configured, nil
}

func sweepRemovedBoardPostings(ctx context.Context, conn *pgx.Conn, configured map[string]bool, csvSHA, revision string, cutoff time.Time, expected string) (removedBoardSweepSummary, error) {
	var summary removedBoardSweepSummary
	opts := pgx.TxOptions{IsoLevel: pgx.RepeatableRead, AccessMode: pgx.ReadOnly}
	if expected != "" {
		opts.AccessMode = pgx.ReadWrite
		// Sibling monitor writes can relist a foreign canonical posting
		// without changing its board_id. Take the same barrier used by
		// native writers and the reaper before creating the read snapshot.
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, 10*time.Second)
		defer cancel()
		if _, err := conn.Exec(ctx, "SELECT pg_advisory_lock($1)", queue.OrdinaryLeaseBarrier); err != nil {
			// A reply may have been lost after the session lock was acquired.
			closeRemovedBoardConnection(conn)
			return summary, errors.New("native writer barrier unavailable for removed board repair")
		}
		defer func() {
			cleanup, stop := context.WithTimeout(context.Background(), time.Second)
			defer stop()
			var released bool
			if err := conn.QueryRow(cleanup, "SELECT pg_advisory_unlock($1)", queue.OrdinaryLeaseBarrier).Scan(&released); err != nil || !released {
				// A disconnect also releases a possibly acquired session lock.
				closeRemovedBoardConnection(conn)
			}
		}()
	}
	err := pgx.BeginTxFunc(ctx, conn, opts, func(tx pgx.Tx) error {
		if expected != "" {
			var acquired bool
			if err := tx.QueryRow(ctx, "SELECT pg_try_advisory_xact_lock(6158)").Scan(&acquired); err != nil || !acquired {
				return errors.New("phantom-posting repair lock unavailable")
			}
		}
		rows, err := tx.Query(ctx, `
SELECT id::text, board_url, metadata->'_configuration_removal_receipt'->>'removed_at'
FROM job_board
WHERE NOT is_enabled AND board_status='disabled'
  AND metadata->'_configuration_removal_receipt'->>'board_url'=board_url
  AND metadata->'_configuration_removal_receipt'->>'board_slug'=board_slug
  AND metadata->'_configuration_removal_receipt'->>'removed_at' IS NOT NULL
ORDER BY id LIMIT 1001`)
		if err != nil {
			return errors.New("removed board selection failed")
		}
		boards, err := pgx.CollectRows(rows, pgx.RowToStructByPos[removedBoard])
		if err != nil || len(boards) > removedBoardPostingLimit {
			return errors.New("removed board selection exceeded bounds")
		}
		ids := make([]string, 0, len(boards))
		boardByID := make(map[string]removedBoard, len(boards))
		now := time.Now()
		for _, board := range boards {
			removedAt, err := time.Parse(time.RFC3339Nano, board.RemovedAt)
			if err != nil || removedAt.After(now) || configured[board.URL] {
				continue
			}
			ids = append(ids, board.ID)
			boardByID[board.ID] = board
		}
		rows, err = tx.Query(ctx, `
SELECT p.id::text, p.board_id::text, p.last_seen_at, p.updated_at
FROM job_posting p
WHERE p.board_id=ANY($1::uuid[]) AND p.is_active AND p.last_seen_at<$2
  AND NOT EXISTS (
    SELECT 1 FROM job_posting recent
    WHERE recent.board_id=p.board_id AND recent.is_active
      AND (recent.last_seen_at IS NULL OR recent.last_seen_at >= $2)
  )
ORDER BY p.board_id, p.id LIMIT $3`, ids, cutoff, removedBoardPostingLimit)
		if err != nil {
			return errors.New("removed board postings could not be selected")
		}
		postings, err := pgx.CollectRows(rows, pgx.RowToStructByPos[removedBoardPosting])
		if err != nil {
			return errors.New("removed board postings could not be read")
		}
		var selectedBoards, selectedPostings []string
		digest := sha256.New()
		encode := json.NewEncoder(digest)
		if err := encode.Encode([]string{csvSHA, revision, cutoff.UTC().Format(time.RFC3339Nano)}); err != nil {
			return err
		}
		for _, posting := range postings {
			if len(selectedBoards) == 0 || selectedBoards[len(selectedBoards)-1] != posting.BoardID {
				selectedBoards = append(selectedBoards, posting.BoardID)
				if err := encode.Encode(boardByID[posting.BoardID]); err != nil {
					return err
				}
			}
			selectedPostings = append(selectedPostings, posting.ID)
			posting.LastSeen, posting.Updated = posting.LastSeen.UTC(), posting.Updated.UTC()
			if err := encode.Encode(posting); err != nil {
				return err
			}
		}
		summary.Boards, summary.Candidates, summary.SHA256 = len(selectedBoards), len(postings), fmt.Sprintf("%x", digest.Sum(nil))
		if expected == "" {
			return nil
		}
		if expected != summary.SHA256 || len(postings) == 0 {
			return errRemovedBoardSweepPlanChanged
		}
		// Repeatable read fails if a selected row has changed since classification.
		// Keep matching board rows locked through the exact posting update.
		locked, err := tx.Exec(ctx, "SELECT id FROM job_board WHERE id=ANY($1::uuid[]) ORDER BY id FOR SHARE", selectedBoards)
		if err != nil || locked.RowsAffected() != int64(len(selectedBoards)) {
			return errors.New("removed board repair could not lock the attested boards")
		}
		updated, err := tx.Exec(ctx, `
UPDATE job_posting SET is_active=false, next_scrape_at=NULL, updated_at=clock_timestamp()
WHERE id=ANY($1::uuid[]) AND is_active AND last_seen_at<$2`, selectedPostings, cutoff)
		if err != nil || updated.RowsAffected() != int64(len(postings)) {
			return errors.New("removed board repair could not update the exact attested posting set")
		}
		summary.Updated = len(postings)
		return nil
	})
	if errors.Is(err, errRemovedBoardSweepPlanChanged) {
		return removedBoardSweepSummary{}, err
	}
	if err != nil {
		return removedBoardSweepSummary{}, errors.New("removed board posting transaction rejected")
	}
	return summary, nil
}

func closeRemovedBoardConnection(conn *pgx.Conn) {
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	_ = conn.Close(ctx)
}

func runRemovedBoardPostingSweep(args []string) error {
	usage := errors.New("usage: --sweep-removed-board-postings <boards CSV> <CSV SHA-256> <runtime revision> <last seen UTC cutoff> [<dry-run SHA-256 to apply>]")
	if len(args) != 4 && len(args) != 5 {
		return usage
	}
	if revision, err := hex.DecodeString(args[2]); err != nil || len(revision) != 20 {
		return usage
	}
	cutoff, err := time.Parse(time.RFC3339, args[3])
	if err != nil || cutoff.UTC().Format(time.RFC3339) != args[3] || cutoff.After(time.Now().Add(-7*24*time.Hour)) {
		return errors.New("last-seen cutoff must be a UTC timestamp at least seven days old")
	}
	expected := ""
	if len(args) == 5 {
		expected = args[4]
		if plan, err := hex.DecodeString(expected); err != nil || len(plan) != 32 {
			return usage
		}
	}
	configured, err := readRemovedBoardRegistry(args[0], args[1])
	if err != nil {
		return err
	}
	dsn := os.Getenv("LOCAL_DATABASE_URL")
	if dsn == "" {
		return errors.New("local database configuration required")
	}
	cfg, err := providerCutoverPoolConfig(dsn, "removed-board-postings")
	if err != nil {
		return err
	}
	cfg.ConnConfig.RuntimeParams["lock_timeout"] = "3s"
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	ctx, cancel := context.WithTimeout(ctx, 60*time.Second)
	defer cancel()
	conn, err := pgx.ConnectConfig(ctx, cfg.ConnConfig)
	if err != nil {
		return errors.New("local database unavailable")
	}
	defer closeRemovedBoardConnection(conn)
	summary, err := sweepRemovedBoardPostings(ctx, conn, configured, args[1], args[2], cutoff, expected)
	if err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(summary)
}
