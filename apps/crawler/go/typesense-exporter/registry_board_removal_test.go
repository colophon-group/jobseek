package main

import (
	"context"
	"fmt"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5"
)

func TestRegistryBoardRemovalLimit(t *testing.T) {
	for _, c := range []struct{ Enabled, Override, Want int }{
		{0, 0, 25},
		{2599, 0, 25},
		{8554, 0, 85},
		{8554, 400, 400},
		{8554, 3, 3},
	} {
		if got := registryBoardRemovalLimit(c.Enabled, c.Override); got != c.Want {
			t.Fatalf("limit(%d, %d) = %d, want %d", c.Enabled, c.Override, got, c.Want)
		}
	}
}

func TestRegistryRejectsNegativeBoardDisableAllowance(t *testing.T) {
	err := runRegistry([]string{"--allow-board-disables", "-1"})
	if err == nil || !strings.Contains(err.Error(), "--allow-board-disables N") {
		t.Fatalf("negative allowance accepted: %v", err)
	}
}

// registryRemovalFixture commits 30 enabled boards for company "removal".
func registryRemovalFixture(t *testing.T) (context.Context, *pgx.Conn, []registryBoard) {
	t.Helper()
	ctx, conn, _ := registryTestDatabase(t)
	if _, err := conn.Exec(ctx, "INSERT INTO company(slug,name) VALUES ('removal','Removal')"); err != nil {
		t.Fatal(err)
	}
	boards := registryRemovalBoards(t, "https://removal.invalid/%02d")
	if _, err := commitRegistry(ctx, conn, nil, nil, boards); err != nil {
		t.Fatal(err)
	}
	if got := registryEnabledBoards(t, ctx, conn); got != 30 {
		t.Fatalf("fixture enabled %d boards", got)
	}
	return ctx, conn, boards
}

func registryRemovalBoards(t *testing.T, urlPattern string) []registryBoard {
	t.Helper()
	var csv strings.Builder
	csv.WriteString("company_slug,board_slug,board_url,monitor_type,monitor_config\n")
	for i := range 30 {
		fmt.Fprintf(&csv, "removal,board-%02d,%s,rss,{}\n", i, fmt.Sprintf(urlPattern, i))
	}
	table, err := parseRegistryCSV([]byte(csv.String()))
	if err != nil {
		t.Fatal(err)
	}
	boards, err := prepareRegistryBoards(table)
	if err != nil || len(boards) != 30 {
		t.Fatalf("prepared %d boards: %v", len(boards), err)
	}
	return boards
}

func registryEnabledBoards(t *testing.T, ctx context.Context, conn *pgx.Conn) int {
	t.Helper()
	var count int
	if err := conn.QueryRow(ctx, "SELECT count(*) FROM job_board WHERE is_enabled").Scan(&count); err != nil {
		t.Fatal(err)
	}
	return count
}

func TestRegistryPostgresBoardRemovalAboveLimitChangesNothing(t *testing.T) {
	ctx, conn, boards := registryRemovalFixture(t)
	companies, err := parseRegistryCSV([]byte("slug,name\nremoval,Renamed\n"))
	if err != nil {
		t.Fatal(err)
	}
	plan, err := registryCompanyPlan(companies, registryTable{})
	if err != nil {
		t.Fatal(err)
	}
	added := boards[0]
	added.URL, added.Slug = "https://removal.invalid/added", nil
	// Keeping 4 of 30 boards disables 26, one above the floor of 25.
	input := append([]registryBoard{added}, boards[:4]...)
	effects, err := commitRegistry(ctx, conn, nil, plan, input)
	if err == nil || len(effects.Schedules) != 0 || len(effects.Orphans) != 0 {
		t.Fatalf("mass disable authorized: %+v %v", effects, err)
	}
	for _, want := range []string{"would disable 26 enabled boards", "limit of 25", "https://removal.invalid/04", "--allow-board-disables 26"} {
		if !strings.Contains(err.Error(), want) {
			t.Fatalf("refusal %q lacks %q", err, want)
		}
	}
	if got := registryEnabledBoards(t, ctx, conn); got != 30 {
		t.Fatalf("refused sync disabled boards: %d enabled", got)
	}
	var name string
	var count int
	if err = conn.QueryRow(ctx, "SELECT name FROM company WHERE slug='removal'").Scan(&name); err != nil || name != "Removal" {
		t.Fatalf("refused sync updated company: %q %v", name, err)
	}
	if err = conn.QueryRow(ctx, "SELECT count(*) FROM job_board WHERE board_url=$1", added.URL).Scan(&count); err != nil || count != 0 {
		t.Fatalf("refused sync added board: %d %v", count, err)
	}
}

func TestRegistryPostgresBoardRemovalAtLimitCommits(t *testing.T) {
	ctx, conn, boards := registryRemovalFixture(t)
	effects, err := commitRegistry(ctx, conn, nil, nil, boards[:5])
	if err != nil {
		t.Fatal(err)
	}
	if len(effects.Orphans) != 25 {
		t.Fatalf("expected 25 orphaned schedules, got %d", len(effects.Orphans))
	}
	if got := registryEnabledBoards(t, ctx, conn); got != 5 {
		t.Fatalf("expected 5 enabled boards, got %d", got)
	}
}

func TestRegistryPostgresBoardRemovalIgnoresRealignedURLs(t *testing.T) {
	ctx, conn, _ := registryRemovalFixture(t)
	// Every slug moves to a new URL; realignment keeps all boards enabled.
	if _, err := commitRegistry(ctx, conn, nil, nil, registryRemovalBoards(t, "https://moved.invalid/%02d")); err != nil {
		t.Fatal(err)
	}
	if got := registryEnabledBoards(t, ctx, conn); got != 30 {
		t.Fatalf("realigned boards were disabled: %d enabled", got)
	}
}

func TestRegistryPostgresBoardRemovalOverride(t *testing.T) {
	ctx, conn, boards := registryRemovalFixture(t)
	_, err := commitRegistryWithNativeEligibility(ctx, conn, nil, nil, boards[:1], false, 28)
	if err == nil || !strings.Contains(err.Error(), "would disable 29 enabled boards, above the limit of 28 (operator allowance") {
		t.Fatalf("allowance below the removal count accepted: %v", err)
	}
	if got := registryEnabledBoards(t, ctx, conn); got != 30 {
		t.Fatalf("refused override changed boards: %d enabled", got)
	}
	if _, err = commitRegistryWithNativeEligibility(ctx, conn, nil, nil, boards[:1], false, 29); err != nil {
		t.Fatal(err)
	}
	if got := registryEnabledBoards(t, ctx, conn); got != 1 {
		t.Fatalf("override did not disable removed boards: %d enabled", got)
	}
}
