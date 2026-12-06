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
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

const (
	syncDataDispatch = "gh workflow run sync-data.yml -R colophon-group/jobseek -f revision=" + "abcdef0123456789abcdef0123456789abcdef01"
	deployDispatch   = "gh workflow run deploy-crawler-browser.yml -R colophon-group/jobseek --ref main"
)

func TestRegistryBoardRemovalLimit(t *testing.T) {
	for _, c := range []struct{ Enabled, Allowance, Want int }{
		{0, 0, 25},
		{2599, 0, 25},
		{2600, 0, 26},
		{8554, 0, 85},
		{8554, 400, 400},
		// An allowance never lowers the default limit.
		{8554, 3, 85},
	} {
		if got := registryBoardRemovalLimit(c.Enabled, c.Allowance); got != c.Want {
			t.Fatalf("limit(%d, %d) = %d, want %d", c.Enabled, c.Allowance, got, c.Want)
		}
	}
}

func TestRegistryBoardRemovalFlagCombinations(t *testing.T) {
	for _, c := range []struct {
		Args []string
		Want string
	}{
		{[]string{"--check-board-disables", "--allow-board-disables", "-1"}, "usage: --sync-registry"},
		{[]string{"--check-board-disables", "--allow-board-disables", "many"}, "usage: --sync-registry"},
		{[]string{"--check-board-disables", "extra"}, "usage: --sync-registry"},
		{[]string{"--check-board-disables", "--dry-run"}, "--check-board-disables cannot use --dry-run or --require-native"},
		{[]string{"--check-board-disables", "--require-native"}, "--check-board-disables cannot use --dry-run or --require-native"},
		{[]string{"--allow-board-disables", "5"}, "require --check-board-disables"},
		{[]string{"--refusal-dispatch", deployDispatch}, "require --check-board-disables"},
		{[]string{"--require-native", "--allow-board-disables", "5"}, "require --check-board-disables"},
	} {
		err := runRegistry(c.Args)
		if err == nil || !strings.Contains(err.Error(), c.Want) {
			t.Fatalf("%v: got %v, want %q", c.Args, err, c.Want)
		}
		if status := registryExitStatus(err); status != 1 {
			t.Fatalf("%v: usage error exits %d, want 1", c.Args, status)
		}
	}
}

func TestRegistryBoardRemovalRefusalText(t *testing.T) {
	sample := []string{"https://a.invalid", "https://b.invalid"}
	for _, c := range []struct {
		Refusal registryBoardRemovalRefusal
		Want    string
	}{
		{
			registryBoardRemovalRefusal{Count: 26, Limit: 25, Enabled: 30, Sample: sample, Dispatch: syncDataDispatch},
			"registry sync refused: it would disable 26 enabled boards, above the limit of 25 (default max(25, 1% of 30 enabled boards)); nothing was changed; boards include: https://a.invalid, https://b.invalid; if the removal is intended, run: gh workflow run sync-data.yml -R colophon-group/jobseek -f revision=abcdef0123456789abcdef0123456789abcdef01 -f allow_board_disables=26",
		},
		{
			registryBoardRemovalRefusal{Count: 8000, Limit: 400, Enabled: 8554, Allowance: 400, Sample: sample, Dispatch: deployDispatch},
			"registry sync refused: it would disable 8000 enabled boards, above the limit of 400 (operator allowance); nothing was changed; boards include: https://a.invalid, https://b.invalid; if the removal is intended, run: gh workflow run deploy-crawler-browser.yml -R colophon-group/jobseek --ref main -f allow_board_disables=8000",
		},
		{
			registryBoardRemovalRefusal{Count: 90, Limit: 85, Enabled: 8554, Allowance: 3, Sample: sample},
			"registry sync refused: it would disable 90 enabled boards, above the limit of 85 (default max(25, 1% of 8554 enabled boards)); nothing was changed; boards include: https://a.invalid, https://b.invalid; if the removal is intended, rerun with --allow-board-disables 90",
		},
	} {
		if got := c.Refusal.Error(); got != c.Want {
			t.Fatalf("refusal text:\n%s\nwant:\n%s", got, c.Want)
		}
	}
}

func TestRegistryBoardRemovalExitStatus(t *testing.T) {
	refusal := fmt.Errorf("check: %w", &registryBoardRemovalRefusal{Count: 26, Limit: 25})
	for _, c := range []struct {
		Err  error
		Want int
	}{
		{refusal, registryRefusedExitCode},
		{context.Canceled, 130},
		{errors.New("registry database unavailable"), 1},
	} {
		if got := registryExitStatus(c.Err); got != c.Want {
			t.Fatalf("exit status for %v = %d, want %d", c.Err, got, c.Want)
		}
	}
	if registryRefusedExitCode != 65 {
		t.Fatalf("refusal exit status changed to %d; callers rely on 65", registryRefusedExitCode)
	}
}

func registryRemovalBoards(t *testing.T, company, urlPattern string, slugged bool) []registryBoard {
	t.Helper()
	var csv strings.Builder
	csv.WriteString("company_slug,board_slug,board_url,monitor_type,monitor_config\n")
	for i := range 30 {
		slug := ""
		if slugged {
			slug = fmt.Sprintf("board-%02d", i)
		}
		fmt.Fprintf(&csv, "%s,%s,%s,rss,{}\n", company, slug, fmt.Sprintf(urlPattern, i))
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

// registryRemovalFixture commits 30 enabled boards for company "removal".
func registryRemovalFixture(t *testing.T) (context.Context, *pgx.Conn, []registryBoard) {
	t.Helper()
	ctx, conn, _ := registryTestDatabase(t)
	if _, err := conn.Exec(ctx, "INSERT INTO company(slug,name) VALUES ('removal','Removal')"); err != nil {
		t.Fatal(err)
	}
	boards := registryRemovalBoards(t, "removal", "https://removal.invalid/%02d", true)
	if _, err := commitRegistry(ctx, conn, nil, nil, boards); err != nil {
		t.Fatal(err)
	}
	if got := registryEnabledBoards(t, ctx, conn); got != 30 {
		t.Fatalf("fixture enabled %d boards", got)
	}
	return ctx, conn, boards
}

func registryEnabledBoards(t *testing.T, ctx context.Context, conn *pgx.Conn) int {
	t.Helper()
	var count int
	if err := conn.QueryRow(ctx, "SELECT count(*) FROM job_board WHERE is_enabled").Scan(&count); err != nil {
		t.Fatal(err)
	}
	return count
}

// registryRemovalDSN points a new session at the fixture's schema.
func registryRemovalDSN(t *testing.T, ctx context.Context, conn *pgx.Conn) string {
	t.Helper()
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
	return dsn.String()
}

func captureRegistryLog(t *testing.T) *bytes.Buffer {
	t.Helper()
	var output bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&output, nil)))
	t.Cleanup(func() { slog.SetDefault(previous) })
	return &output
}

func registryCheckEvent(t *testing.T, output *bytes.Buffer) map[string]any {
	t.Helper()
	for _, line := range bytes.Split(output.Bytes(), []byte("\n")) {
		var event map[string]any
		if json.Unmarshal(line, &event) == nil && event["msg"] == "sync.registry.board_disable_check" {
			return event
		}
	}
	t.Fatalf("no board_disable_check event in %s", output)
	return nil
}

// The check's preview must name exactly the boards the sync's disable step
// changes, including boards realigned to a new URL by slug.
func TestRegistryPostgresBoardRemovalPreviewMatchesDisabledRows(t *testing.T) {
	ctx, conn, boards := registryRemovalFixture(t)
	moved := registryRemovalBoards(t, "removal", "https://moved.invalid/%02d", true)
	rehomed := registryRemovalBoards(t, "other", "https://other.invalid/%02d", true)
	slugless := registryRemovalBoards(t, "removal", "https://removal.invalid/%02d", false)
	added := boards[0]
	added.URL, added.Slug = "https://removal.invalid/added", nil
	for _, c := range []struct {
		Name      string
		Companies string
		Setup     string
		Input     []registryBoard
		Want      int
	}{
		{Name: "unchanged", Input: boards, Want: 0},
		{Name: "keep five", Input: boards[:5], Want: 25},
		{Name: "added without slug", Input: append([]registryBoard{added}, boards[:3]...), Want: 27},
		{Name: "every URL realigned", Input: moved, Want: 0},
		{Name: "renamed, kept and removed", Input: slices.Concat(moved[:10], boards[10:20]), Want: 10},
		{Name: "realigned to a new company", Companies: "slug,name\nother,Other\n", Input: rehomed[:12], Want: 18},
		{Name: "kept URLs without slugs", Input: slugless[:20], Want: 10},
		{Name: "already disabled", Setup: "UPDATE job_board SET is_enabled=false, board_status='disabled' WHERE board_url='https://removal.invalid/29'", Input: boards[:5], Want: 24},
	} {
		t.Run(c.Name, func(t *testing.T) {
			tx, err := conn.Begin(ctx)
			if err != nil {
				t.Fatal(err)
			}
			defer tx.Rollback(ctx)
			if c.Setup != "" {
				if _, err = tx.Exec(ctx, c.Setup); err != nil {
					t.Fatal(err)
				}
			}
			_, previewed, err := previewRegistryBoardRemovals(ctx, tx, c.Input)
			if err != nil {
				t.Fatal(err)
			}
			var plan registryPlan
			if c.Companies != "" {
				companies, err := parseRegistryCSV([]byte(c.Companies))
				if err != nil {
					t.Fatal(err)
				}
				if plan, err = registryCompanyPlan(companies, registryTable{}); err != nil {
					t.Fatal(err)
				}
			}
			if err = executeRegistryPlan(ctx, tx, plan); err != nil {
				t.Fatal(err)
			}
			_, disabled, err := stageRegistryBoards(ctx, tx, c.Input, time.Now)
			if err != nil {
				t.Fatal(err)
			}
			rows, err := tx.Query(ctx, "SELECT board_url FROM job_board WHERE metadata ? '_configuration_removal_receipt' AND NOT is_enabled ORDER BY board_url")
			if err != nil {
				t.Fatal(err)
			}
			changed, err := pgx.CollectRows(rows, pgx.RowTo[string])
			if err != nil {
				t.Fatal(err)
			}
			if len(previewed) != c.Want || disabled != int64(c.Want) || !slices.Equal(previewed, changed) {
				t.Fatalf("preview %d %v, disable step affected %d rows %v; want %d", len(previewed), previewed, disabled, changed, c.Want)
			}
		})
	}
}

func TestRegistryPostgresBoardDisableCheckRefusesAboveLimit(t *testing.T) {
	ctx, conn, boards := registryRemovalFixture(t)
	output := captureRegistryLog(t)
	// Keeping 4 of 30 boards would disable 26, one above the floor of 25.
	err := checkRegistryBoardDisables(ctx, registryRemovalDSN(t, ctx, conn), boards[:4], 0, syncDataDispatch)
	var refusal *registryBoardRemovalRefusal
	if !errors.As(err, &refusal) || refusal.Count != 26 || refusal.Limit != 25 || len(refusal.Sample) != registryBoardRemovalSample {
		t.Fatalf("expected a typed refusal: %#v", err)
	}
	if registryExitStatus(err) != 65 {
		t.Fatalf("refusal exits %d", registryExitStatus(err))
	}
	for _, want := range []string{"would disable 26 enabled boards", "limit of 25", "https://removal.invalid/04", "run: " + syncDataDispatch + " -f allow_board_disables=26"} {
		if !strings.Contains(err.Error(), want) {
			t.Fatalf("refusal %q lacks %q", err, want)
		}
	}
	event := registryCheckEvent(t, output)
	if event["board_disables"] != float64(26) || event["limit"] != float64(25) || event["enabled_boards"] != float64(30) || event["refused"] != true {
		t.Fatalf("check event: %v", event)
	}
	if got := registryEnabledBoards(t, ctx, conn); got != 30 {
		t.Fatalf("refused check changed boards: %d enabled", got)
	}
}

func TestRegistryPostgresBoardDisableCheckAcceptsAtLimit(t *testing.T) {
	ctx, conn, boards := registryRemovalFixture(t)
	output := captureRegistryLog(t)
	if err := checkRegistryBoardDisables(ctx, registryRemovalDSN(t, ctx, conn), boards[:5], 0, syncDataDispatch); err != nil {
		t.Fatal(err)
	}
	event := registryCheckEvent(t, output)
	if event["board_disables"] != float64(25) || event["refused"] != false {
		t.Fatalf("check event: %v", event)
	}
	if err := checkRegistryBoardDisables(ctx, registryRemovalDSN(t, ctx, conn), nil, 0, ""); err != nil {
		t.Fatalf("an empty board list disables nothing: %v", err)
	}
}

func TestRegistryPostgresBoardDisableCheckAllowance(t *testing.T) {
	ctx, conn, boards := registryRemovalFixture(t)
	dsn := registryRemovalDSN(t, ctx, conn)
	captureRegistryLog(t)
	err := checkRegistryBoardDisables(ctx, dsn, boards[:1], 28, deployDispatch)
	if err == nil || !strings.Contains(err.Error(), "would disable 29 enabled boards, above the limit of 28 (operator allowance)") ||
		!strings.Contains(err.Error(), "run: "+deployDispatch+" -f allow_board_disables=29") {
		t.Fatalf("allowance below the count accepted: %v", err)
	}
	if err = checkRegistryBoardDisables(ctx, dsn, boards[:1], 29, deployDispatch); err != nil {
		t.Fatalf("allowance covering the count refused: %v", err)
	}
	if got := registryEnabledBoards(t, ctx, conn); got != 30 {
		t.Fatalf("check changed boards: %d enabled", got)
	}
}

// Every statement in a check session runs read-only, so the check cannot run
// DDL or write even by mistake.
func TestRegistryPostgresBoardDisableCheckSessionIsReadOnly(t *testing.T) {
	ctx, conn, _ := registryRemovalFixture(t)
	config, err := registryCheckPoolConfig(registryRemovalDSN(t, ctx, conn))
	if err != nil {
		t.Fatal(err)
	}
	pool, err := pgxpool.NewWithConfig(ctx, config)
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	for _, statement := range []string{
		"UPDATE job_board SET is_enabled = false",
		"CREATE INDEX check_must_not_create ON job_board (board_url)",
	} {
		if _, err = pool.Exec(ctx, statement); err == nil || !strings.Contains(err.Error(), "read-only transaction") {
			t.Fatalf("%q in a check session: %v", statement, err)
		}
	}
	if got := registryEnabledBoards(t, ctx, conn); got != 30 {
		t.Fatalf("read-only session changed boards: %d enabled", got)
	}
}

// The command-line mode reads the CSV tree, refuses with exit status 65 and
// leaves the database as it was.
func TestRegistryPostgresBoardDisableCheckCommand(t *testing.T) {
	ctx, conn, _ := registryRemovalFixture(t)
	t.Setenv("LOCAL_DATABASE_URL", registryRemovalDSN(t, ctx, conn))
	previous := slog.Default()
	t.Cleanup(func() { slog.SetDefault(previous) })
	// The checkout's CSVs contain none of the fixture's 30 boards.
	err := runRegistry([]string{"--check-board-disables", "--source-data-dir", "../../data", "--refusal-dispatch", deployDispatch})
	if registryExitStatus(err) != 65 || !strings.Contains(err.Error(), "would disable 30 enabled boards") {
		t.Fatalf("check command: %v", err)
	}
	if err = runRegistry([]string{"--check-board-disables", "--source-data-dir", "../../data", "--allow-board-disables", "30"}); err != nil {
		t.Fatalf("allowance covering the count refused: %v", err)
	}
	if got := registryEnabledBoards(t, ctx, conn); got != 30 {
		t.Fatalf("check command changed boards: %d enabled", got)
	}
}
