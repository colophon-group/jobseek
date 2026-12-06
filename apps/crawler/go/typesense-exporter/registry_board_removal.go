package main

import (
	"context"
	"fmt"
	"strings"

	"github.com/jackc/pgx/v5"
)

// A forward publication may disable at most max(floor, 1% of enabled boards)
// boards unless the operator sets a different ceiling with
// --allow-board-disables. A restore of a previously published generation
// (--restore) has no limit.
const (
	registryBoardRemovalFloor   = 25
	registryBoardRemovalDivisor = 100
	registryBoardRemovalSample  = 10
	// Exit status of a refused sync. Nothing was written.
	registryRefusedExitCode = 65
)

// Enabled boards the sync will disable: their URL is absent from the CSV and
// their slug is not realigned to a CSV URL by _REALIGN_RENAMED_BOARD_URLS_LOCAL.
// The disable step must then affect exactly this many rows.
const registryBoardRemovalPreviewSQL = `
SELECT board_url
FROM job_board
WHERE is_enabled = true
  AND board_url <> ALL($1::text[])
  AND (board_slug IS NULL OR board_slug <> ALL($2::text[]))
ORDER BY board_url`

const registryEnabledBoardsSQL = `SELECT count(*) FROM job_board WHERE is_enabled = true`

type registryBoardRemovalPolicy struct {
	// Restore applies a generation that was already published through the
	// guarded path; the caller proves that before passing --restore.
	Restore bool
	// Allowance > 0 replaces the default limit.
	Allowance int
	// Dispatch is the command prefix that reruns this publication; the
	// refusal appends the allowance argument.
	Dispatch string
}

type registryBoardRemovalRefusal struct {
	Count, Limit, Enabled, Allowance int
	Sample                           []string
	Dispatch                         string
}

func (r *registryBoardRemovalRefusal) Error() string {
	source := fmt.Sprintf("default max(%d, 1%% of %d enabled boards)", registryBoardRemovalFloor, r.Enabled)
	if r.Allowance > 0 {
		source = "operator allowance"
	}
	rerun := fmt.Sprintf("rerun the publication with allow_board_disables=%d", r.Count)
	if r.Dispatch != "" {
		rerun = fmt.Sprintf("run: %s -f allow_board_disables=%d", r.Dispatch, r.Count)
	}
	return fmt.Sprintf("registry sync refused: it would disable %d enabled boards, above the limit of %d (%s); nothing was changed; boards include: %s; if the removal is intended, %s",
		r.Count, r.Limit, source, strings.Join(r.Sample, ", "), rerun)
}

func registryBoardRemovalLimit(enabled, allowance int) int {
	if allowance > 0 {
		return allowance
	}
	return max(registryBoardRemovalFloor, enabled/registryBoardRemovalDivisor)
}

func previewRegistryBoardRemovals(ctx context.Context, tx pgx.Tx, boards []registryBoard) (int, []string, error) {
	urls, slugs := make([]string, 0, len(boards)), []string{}
	for _, board := range boards {
		urls = append(urls, board.URL)
		if board.Slug != nil {
			slugs = append(slugs, *board.Slug)
		}
	}
	var enabled int
	if err := tx.QueryRow(ctx, registryEnabledBoardsSQL).Scan(&enabled); err != nil {
		return 0, nil, err
	}
	rows, err := tx.Query(ctx, registryBoardRemovalPreviewSQL, urls, slugs)
	if err != nil {
		return 0, nil, err
	}
	removed, err := pgx.CollectRows(rows, pgx.RowTo[string])
	return enabled, removed, err
}

// guardRegistryBoardRemovals runs inside the registry transaction before any
// registry write. It returns the exact number of boards the disable step must
// affect. Without valid boards the sync skips the disable step.
func guardRegistryBoardRemovals(ctx context.Context, tx pgx.Tx, boards []registryBoard, policy registryBoardRemovalPolicy) (int, error) {
	if len(boards) == 0 {
		return 0, nil
	}
	enabled, removed, err := previewRegistryBoardRemovals(ctx, tx, boards)
	if err != nil {
		return 0, err
	}
	if policy.Restore {
		return len(removed), nil
	}
	if limit := registryBoardRemovalLimit(enabled, policy.Allowance); len(removed) > limit {
		return 0, &registryBoardRemovalRefusal{Count: len(removed), Limit: limit, Enabled: enabled, Allowance: policy.Allowance, Sample: removed[:min(len(removed), registryBoardRemovalSample)], Dispatch: policy.Dispatch}
	}
	return len(removed), nil
}
