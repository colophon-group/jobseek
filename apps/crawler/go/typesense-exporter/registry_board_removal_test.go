package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/url"
	"os"
	"strings"
	"testing"
	"time"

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

func TestRegistryBoardRemovalFlagCombinations(t *testing.T) {
	err := runRegistry([]string{"--allow-board-disables", "-1"})
	if err == nil || !strings.Contains(err.Error(), "--allow-board-disables N | --restore") {
		t.Fatalf("negative allowance accepted: %v", err)
	}
	for _, args := range [][]string{
		{"--restore", "--allow-board-disables", "5"},
		{"--restore", "--dry-run"},
		{"--restore", "--source-data-dir", t.TempDir()},
	} {
		err := runRegistry(args)
		if err == nil || !strings.Contains(err.Error(), "--restore applies only the installed /app/data generation") {
			t.Fatalf("%v accepted: %v", args, err)
		}
	}
}

func TestRegistryBoardRemovalRefusalText(t *testing.T) {
	refusal := &registryBoardRemovalRefusal{Count: 26, Limit: 25, Enabled: 30, Sample: []string{"https://a.invalid", "https://b.invalid"},
		Dispatch: "gh workflow run sync-data.yml -R colophon-group/jobseek -f revision=" + strings.Repeat("a", 40)}
	want := "registry sync refused: it would disable 26 enabled boards, above the limit of 25 (default max(25, 1% of 30 enabled boards)); nothing was changed; boards include: https://a.invalid, https://b.invalid; if the removal is intended, run: gh workflow run sync-data.yml -R colophon-group/jobseek -f revision=" + strings.Repeat("a", 40) + " -f allow_board_disables=26"
	if got := refusal.Error(); got != want {
		t.Fatalf("refusal text:\n%s\nwant:\n%s", got, want)
	}
	refusal.Allowance, refusal.Limit, refusal.Dispatch = 20, 20, ""
	want = "registry sync refused: it would disable 26 enabled boards, above the limit of 20 (operator allowance); nothing was changed; boards include: https://a.invalid, https://b.invalid; if the removal is intended, rerun the publication with allow_board_disables=26"
	if got := refusal.Error(); got != want {
		t.Fatalf("refusal text:\n%s\nwant:\n%s", got, want)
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
	effects, err := commitRegistryWithNativeEligibility(ctx, conn, nil, plan, input, false, registryBoardRemovalPolicy{Dispatch: "gh workflow run sync-data.yml -R colophon-group/jobseek -f revision=abc"})
	if err == nil || len(effects.Schedules) != 0 || len(effects.Orphans) != 0 {
		t.Fatalf("mass disable authorized: %+v %v", effects, err)
	}
	var refusal *registryBoardRemovalRefusal
	if !errors.As(err, &refusal) || refusal.Count != 26 || refusal.Limit != 25 || len(refusal.Sample) != registryBoardRemovalSample {
		t.Fatalf("refusal is not typed for exit status %d: %#v", registryRefusedExitCode, err)
	}
	for _, want := range []string{"would disable 26 enabled boards", "limit of 25", "https://removal.invalid/04", "run: gh workflow run sync-data.yml -R colophon-group/jobseek -f revision=abc -f allow_board_disables=26"} {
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
	_, err := commitRegistryWithNativeEligibility(ctx, conn, nil, nil, boards[:1], false, registryBoardRemovalPolicy{Allowance: 28})
	if err == nil || !strings.Contains(err.Error(), "would disable 29 enabled boards, above the limit of 28 (operator allowance)") {
		t.Fatalf("allowance below the removal count accepted: %v", err)
	}
	if got := registryEnabledBoards(t, ctx, conn); got != 30 {
		t.Fatalf("refused override changed boards: %d enabled", got)
	}
	if _, err = commitRegistryWithNativeEligibility(ctx, conn, nil, nil, boards[:1], false, registryBoardRemovalPolicy{Allowance: 29}); err != nil {
		t.Fatal(err)
	}
	if got := registryEnabledBoards(t, ctx, conn); got != 1 {
		t.Fatalf("override did not disable removed boards: %d enabled", got)
	}
}

func TestRegistryPostgresBoardRemovalRestoreHasNoLimit(t *testing.T) {
	ctx, conn, boards := registryRemovalFixture(t)
	effects, err := commitRegistryWithNativeEligibility(ctx, conn, nil, nil, boards[:1], false, registryBoardRemovalPolicy{Restore: true})
	if err != nil {
		t.Fatal(err)
	}
	if len(effects.Orphans) != 29 || registryEnabledBoards(t, ctx, conn) != 1 {
		t.Fatalf("restore did not apply the published generation: %d orphans", len(effects.Orphans))
	}
}

// The disable statement must affect exactly the previewed boards; any other
// count rolls back the whole transaction.
func TestRegistryPostgresBoardRemovalBackstopRequiresPreviewedCount(t *testing.T) {
	ctx, conn, boards := registryRemovalFixture(t)
	for _, expected := range []int{4, 6} {
		tx, err := conn.Begin(ctx)
		if err != nil {
			t.Fatal(err)
		}
		_, err = stageRegistryBoards(ctx, tx, boards[:25], expected, func() time.Time { return time.Now() })
		_ = tx.Rollback(ctx)
		if err == nil || !strings.Contains(err.Error(), fmt.Sprintf("disable step affected 5 boards but the guard counted %d", expected)) {
			t.Fatalf("backstop accepted %d: %v", expected, err)
		}
	}
	if got := registryEnabledBoards(t, ctx, conn); got != 30 {
		t.Fatalf("backstop failure changed boards: %d enabled", got)
	}
	tx, err := conn.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback(ctx)
	expected, err := guardRegistryBoardRemovals(ctx, tx, boards[:25], registryBoardRemovalPolicy{})
	if err != nil || expected != 5 {
		t.Fatalf("guard counted %d: %v", expected, err)
	}
	if _, err = stageRegistryBoards(ctx, tx, boards[:25], expected, time.Now); err != nil {
		t.Fatal(err)
	}
}

func TestRegistryPostgresDryRunReportsBoardDisables(t *testing.T) {
	ctx, conn, boards := registryRemovalFixture(t)
	var schema string
	if err := conn.QueryRow(ctx, "SHOW search_path").Scan(&schema); err != nil {
		t.Fatal(err)
	}
	dsn, err := url.Parse(os.Getenv("GO_TYPESENSE_TEST_DATABASE_URL"))
	if err != nil {
		t.Fatal(err)
	}
	query := dsn.Query()
	query.Set("search_path", schema)
	dsn.RawQuery = query.Encode()
	var output bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&output, nil)))
	defer slog.SetDefault(previous)
	if err = registryDryRun(ctx, dsn.String(), map[string]registryTable{}, boards[:2], nil, registryBoardRemovalPolicy{}); err != nil {
		t.Fatal(err)
	}
	var event map[string]any
	if err = json.Unmarshal(output.Bytes(), &event); err != nil {
		t.Fatal(err)
	}
	if event["msg"] != "sync.registry.dry_run" || event["board_disables"] != float64(28) || event["board_disable_limit"] != float64(25) || event["would_refuse"] != true {
		t.Fatalf("dry run event: %v", event)
	}
	if got := registryEnabledBoards(t, ctx, conn); got != 30 {
		t.Fatalf("dry run changed boards: %d enabled", got)
	}
}
