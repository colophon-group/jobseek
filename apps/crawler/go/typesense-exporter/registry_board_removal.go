package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strings"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

// One registry sync may disable at most max(floor, 1% of enabled boards)
// boards. An operator allowance above that limit raises it for one run.
const (
	registryBoardRemovalFloor   = 25
	registryBoardRemovalDivisor = 100
	registryBoardRemovalSample  = 10
	// Exit status of a refused --check-board-disables run.
	registryRefusedExitCode = 65
)

// Enabled boards the sync disables: their URL is absent from the CSV and their
// slug is not realigned to a CSV URL by _REALIGN_RENAMED_BOARD_URLS_LOCAL.
const registryBoardRemovalPreviewSQL = `
SELECT board_url
FROM job_board
WHERE is_enabled = true
  AND board_url <> ALL($1::text[])
  AND (board_slug IS NULL OR board_slug <> ALL($2::text[]))
ORDER BY board_url`

const registryEnabledBoardsSQL = `SELECT count(*) FROM job_board WHERE is_enabled = true`

type registryBoardRemovalRefusal struct {
	Count, Limit, Enabled, Allowance int
	Sample                           []string
	// Dispatch is the command that reruns this publication; the refusal
	// appends the allowance argument.
	Dispatch string
}

func (r *registryBoardRemovalRefusal) Error() string {
	source := fmt.Sprintf("default max(%d, 1%% of %d enabled boards)", registryBoardRemovalFloor, r.Enabled)
	if r.Allowance > registryBoardRemovalDefaultLimit(r.Enabled) {
		source = "operator allowance"
	}
	rerun := fmt.Sprintf("rerun with --allow-board-disables %d", r.Count)
	if r.Dispatch != "" {
		rerun = fmt.Sprintf("run: %s -f allow_board_disables=%d", r.Dispatch, r.Count)
	}
	return fmt.Sprintf("registry sync refused: it would disable %d enabled boards, above the limit of %d (%s); nothing was changed; boards include: %s; if the removal is intended, %s",
		r.Count, r.Limit, source, strings.Join(r.Sample, ", "), rerun)
}

func registryBoardRemovalDefaultLimit(enabled int) int {
	return max(registryBoardRemovalFloor, enabled/registryBoardRemovalDivisor)
}

func registryBoardRemovalLimit(enabled, allowance int) int {
	return max(registryBoardRemovalDefaultLimit(enabled), allowance)
}

// previewRegistryBoardRemovals returns the number of enabled boards and the
// URLs of the enabled boards that _DISABLE_REMOVED_BOARDS_LOCAL would disable
// for this board list. The sync skips the disable step when the list is empty.
func previewRegistryBoardRemovals(ctx context.Context, tx pgx.Tx, boards []registryBoard) (int, []string, error) {
	var enabled int
	if err := tx.QueryRow(ctx, registryEnabledBoardsSQL).Scan(&enabled); err != nil {
		return 0, nil, err
	}
	if len(boards) == 0 {
		return enabled, []string{}, nil
	}
	urls, slugs := make([]string, 0, len(boards)), []string{}
	for _, board := range boards {
		urls = append(urls, board.URL)
		if board.Slug != nil {
			slugs = append(slugs, *board.Slug)
		}
	}
	rows, err := tx.Query(ctx, registryBoardRemovalPreviewSQL, urls, slugs)
	if err != nil {
		return 0, nil, err
	}
	removed, err := pgx.CollectRows(rows, pgx.RowTo[string])
	return enabled, removed, err
}

// registryCheckPoolConfig opens sessions in which every transaction is
// read-only.
func registryCheckPoolConfig(dsn string) (*pgxpool.Config, error) {
	config, err := registryPoolConfig(dsn, "jobseek:crawler:deploy-sync|registry:check")
	if err != nil {
		return nil, err
	}
	config.ConnConfig.RuntimeParams["default_transaction_read_only"] = "on"
	return config, nil
}

// checkRegistryBoardDisables counts, in a read-only snapshot, the enabled
// boards a sync of these boards would disable, and refuses above the limit.
// It runs no DDL and writes nothing.
func checkRegistryBoardDisables(ctx context.Context, dsn string, boards []registryBoard, allowance int, dispatch string) error {
	config, err := registryCheckPoolConfig(dsn)
	if err != nil {
		return err
	}
	pool, err := openRegistryPool(ctx, config)
	if err != nil {
		return err
	}
	defer pool.Close()
	tx, err := pool.BeginTx(ctx, pgx.TxOptions{IsoLevel: pgx.RepeatableRead, AccessMode: pgx.ReadOnly})
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback(context.Background()) }()
	enabled, removed, err := previewRegistryBoardRemovals(ctx, tx, boards)
	if err != nil {
		return err
	}
	limit := registryBoardRemovalLimit(enabled, allowance)
	slog.Info("sync.registry.board_disable_check", "engine", "go", "enabled_boards", enabled, "board_disables", len(removed), "limit", limit, "allowance", allowance, "refused", len(removed) > limit)
	if len(removed) > limit {
		return &registryBoardRemovalRefusal{Count: len(removed), Limit: limit, Enabled: enabled, Allowance: allowance, Sample: removed[:min(len(removed), registryBoardRemovalSample)], Dispatch: dispatch}
	}
	return nil
}

// registryExitStatus maps a --sync-registry error to the process exit status.
func registryExitStatus(err error) int {
	var refusal *registryBoardRemovalRefusal
	switch {
	case errors.Is(err, context.Canceled):
		return 130
	case errors.As(err, &refusal):
		return registryRefusedExitCode
	default:
		return 1
	}
}
