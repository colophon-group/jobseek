package main

import (
	"context"
	"fmt"
	"strings"

	"github.com/jackc/pgx/v5"
)

// A registry sync may disable at most max(floor, 1% of enabled boards) boards
// unless the operator states a larger allowance with --allow-board-disables.
const (
	registryBoardRemovalFloor   = 25
	registryBoardRemovalDivisor = 100
	registryBoardRemovalSample  = 10
)

// Enabled boards the sync will disable: their URL is absent from the CSV and
// their slug is not realigned to a CSV URL by _REALIGN_RENAMED_BOARD_URLS_LOCAL.
// Rows are locked so the later disable statement sees the same set.
const registryBoardRemovalPreviewSQL = `
SELECT board_url
FROM job_board
WHERE is_enabled = true
  AND board_url <> ALL($1::text[])
  AND (board_slug IS NULL OR board_slug <> ALL($2::text[]))
ORDER BY board_url
FOR UPDATE`

const registryEnabledBoardsSQL = `SELECT count(*) FROM job_board WHERE is_enabled = true`

func registryBoardRemovalLimit(enabled, override int) int {
	if override > 0 {
		return override
	}
	return max(registryBoardRemovalFloor, enabled/registryBoardRemovalDivisor)
}

func registryBoardRemovalError(count, limit, enabled, override int, sample []string) error {
	source := fmt.Sprintf("default max(%d, 1%% of %d enabled boards)", registryBoardRemovalFloor, enabled)
	if override > 0 {
		source = "operator allowance --allow-board-disables"
	}
	return fmt.Errorf("registry sync refused: it would disable %d enabled boards, above the limit of %d (%s); nothing was changed; boards include: %s; if the removal is intended, rerun with --allow-board-disables %d",
		count, limit, source, strings.Join(sample, ", "), count)
}

// checkRegistryBoardRemovals runs inside the registry transaction before any
// registry write and returns the number of boards the disable step may affect.
// Without valid boards the sync skips the disable step, so nothing is checked.
func checkRegistryBoardRemovals(ctx context.Context, tx pgx.Tx, boards []registryBoard, override int) (int, error) {
	if len(boards) == 0 {
		return 0, nil
	}
	urls, slugs := make([]string, 0, len(boards)), []string{}
	for _, board := range boards {
		urls = append(urls, board.URL)
		if board.Slug != nil {
			slugs = append(slugs, *board.Slug)
		}
	}
	var enabled int
	if err := tx.QueryRow(ctx, registryEnabledBoardsSQL).Scan(&enabled); err != nil {
		return 0, err
	}
	rows, err := tx.Query(ctx, registryBoardRemovalPreviewSQL, urls, slugs)
	if err != nil {
		return 0, err
	}
	removed, err := pgx.CollectRows(rows, pgx.RowTo[string])
	if err != nil {
		return 0, err
	}
	limit := registryBoardRemovalLimit(enabled, override)
	if len(removed) > limit {
		return 0, registryBoardRemovalError(len(removed), limit, enabled, override, removed[:min(len(removed), registryBoardRemovalSample)])
	}
	return limit, nil
}
