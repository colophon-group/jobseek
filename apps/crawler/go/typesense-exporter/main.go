package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"hash"
	"net/http"
	"os"
	"strconv"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

// Projection consumes offline JSON; --check-maps and --shadow-batch read
// production inputs without writing a cursor or index. --run requires an
// explicit enable flag and exclusive ownership recorded in PostgreSQL.
func main() {
	if len(os.Args) >= 2 && os.Args[1] == "--verify-private-paths" {
		if len(os.Args) != 2 {
			fmt.Fprintln(os.Stderr, "usage: --verify-private-paths")
			os.Exit(1)
		}
		if err := runVerifyPrivatePaths(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) >= 2 && os.Args[1] == "--export-source-coverage" {
		if err := runSourceCoverageExport(os.Args[2:]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) >= 2 && os.Args[1] == "--b0-cutover" {
		if err := runB0PlanApply(os.Args[2:]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}

	if len(os.Args) >= 2 && os.Args[1] == "--b0-cold-rollback" {
		if err := runB0ColdRollback(os.Args[2:]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) >= 2 && os.Args[1] == "--migrate-local" {
		if len(os.Args) != 2 {
			fmt.Fprintln(os.Stderr, "usage: --migrate-local")
			os.Exit(2)
		}
		if err := runLocalMigrate(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) >= 2 && os.Args[1] == "--b0-epoch" {
		if len(os.Args) != 3 || os.Args[2] != "reserve-epoch" && os.Args[2] != "attest-epoch" {
			fmt.Fprintln(os.Stderr, "usage: --b0-epoch reserve-epoch|attest-epoch")
			os.Exit(2)
		}
		if err := runB0Epoch(os.Args[2]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) >= 2 && os.Args[1] == "--redis-capacity" {
		if err := runCapacity(os.Args[2:]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) >= 2 && os.Args[1] == "--refresh-currency-rates" {
		if len(os.Args) != 2 && !(len(os.Args) == 3 && os.Args[2] == "--dry-run") {
			fmt.Fprintln(os.Stderr, "usage: --refresh-currency-rates [--dry-run]")
			os.Exit(2)
		}
		if err := runCurrencyRefresh(os.Args[2:]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) >= 2 && os.Args[1] == "--repair-location-taxonomy-source" {
		if len(os.Args) != 2 {
			fmt.Fprintln(os.Stderr, "usage: --repair-location-taxonomy-source")
			os.Exit(2)
		}
		if err := runLocationTaxonomyRepair(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}

	if len(os.Args) >= 2 && (os.Args[1] == "--repair-worker-route-cutover" || os.Args[1] == "--repair-nw-provider-cutover" || os.Args[1] == "--repair-umantis-identity-cutover") {
		kind, park := "nw", false
		if os.Args[1] == "--repair-worker-route-cutover" {
			kind = "worker-route"
		}
		if os.Args[1] == "--repair-umantis-identity-cutover" {
			kind = "umantis"
			park = len(os.Args) == 3 && os.Args[2] == "--park-monitors"
		}
		if len(os.Args) != 2 && !(kind == "umantis" && park) {
			fmt.Fprintln(os.Stderr, "usage: --repair-worker-route-cutover | --repair-nw-provider-cutover | --repair-umantis-identity-cutover [--park-monitors]")
			os.Exit(2)
		}
		if err := runProviderCutover(kind, park); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) >= 2 && os.Args[1] == "--sync-registry" {
		if err := runRegistry(os.Args[2:]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			if errors.Is(err, context.Canceled) {
				os.Exit(130)
			}
			var refusal *registryBoardRemovalRefusal
			if errors.As(err, &refusal) {
				os.Exit(registryRefusedExitCode)
			}
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 2 && os.Args[1] == "--sync-board-queues" {
		if err := runBoardSync(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}

	if len(os.Args) == 2 && os.Args[1] == "--reap-leases" {
		if err := runLeaseReaper(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 2 && os.Args[1] == "--drain-expired-leases" {
		if err := runLeaseReaperMode(true); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}

	if len(os.Args) == 2 && os.Args[1] == "--inspect-deadletters" {
		if err := runDeadletters([]string{"inspect"}); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}

	if len(os.Args) >= 2 && os.Args[1] == "--deadletters" {
		if err := runDeadletters(os.Args[2:]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}

	if len(os.Args) == 2 && os.Args[1] == "--snapshot-taxonomy-names" {
		if err := snapshotRenameNames(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) >= 2 && os.Args[1] == "--sync-taxonomies" {
		var before renameNameMaps
		if len(os.Args) > 3 || len(os.Args) == 3 && os.Args[2] != "--rename-input" {
			fmt.Fprintln(os.Stderr, "usage: --sync-taxonomies [--rename-input]")
			os.Exit(2)
		}
		if len(os.Args) == 3 {
			var err error
			before, err = decodeRenameInput(os.Stdin)
			if err != nil {
				fmt.Fprintln(os.Stderr, err)
				os.Exit(2)
			}
		}
		if err := runSyncTaxonomies(before); err != nil {
			fmt.Fprintln(os.Stderr, err)
			if errors.Is(err, context.Canceled) {
				os.Exit(130)
			}
			os.Exit(1)
		}
		return
	}

	if len(os.Args) >= 2 && os.Args[1] == "--setup-schemas" {
		if len(os.Args) > 3 || len(os.Args) == 3 && os.Args[2] != "--force" {
			fmt.Fprintln(os.Stderr, "usage: go-typesense-exporter --setup-schemas [--force]")
			os.Exit(2)
		}
		if err := runSchemaSetup(len(os.Args) == 3); err != nil {
			fmt.Fprintln(os.Stderr, err)
			if errors.Is(err, context.Canceled) {
				os.Exit(130)
			}
			os.Exit(1)
		}
		return
	}

	if len(os.Args) >= 2 && os.Args[1] == "--sweep-removed-board-postings" {
		if err := runRemovedBoardPostingSweep(os.Args[2:]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) >= 2 && os.Args[1] == "--reconcile" {
		if err := runReconcile(os.Args[2:]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			if errors.Is(err, context.Canceled) {
				os.Exit(130)
			}
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 2 && os.Args[1] == "--verify-taxonomies" {
		os.Exit(runTaxonomyCLI())
	}
	if len(os.Args) == 2 && os.Args[1] == "--backfill" {
		if err := runBackfill(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 2 && os.Args[1] == "--owner" {
		if err := printOwner(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 4 && os.Args[1] == "--transfer-owner" {
		if err := transferOwner(os.Args[2], os.Args[3]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 2 && os.Args[1] == "--healthcheck" {
		if err := healthcheck(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 2 && os.Args[1] == "--run" {
		if err := runExporter(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 2 && os.Args[1] == "--check-maps" {
		if err := checkMaps(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 2 && os.Args[1] == "--shadow-batch" {
		if err := shadowBatch(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 2 && os.Args[1] == "--project-batch" {
		if err := projectBatch(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 2 && (os.Args[1] == "--refresh-counts" || os.Args[1] == "--shadow-refresh-counts") {
		if err := runRefreshCounts(os.Args[1] == "--shadow-refresh-counts"); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 2 && os.Args[1] == "--project-refresh-counts" {
		if err := projectRefreshSnapshotCLI(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) != 1 {
		fmt.Fprintln(os.Stderr, "usage: typesense-exporter [--verify-private-paths|--refresh-currency-rates [--dry-run]|--repair-location-taxonomy-source|--reap-leases|--deadletters inspect|retry|prune [--entry REF] [--apply]|--inspect-deadletters|--run|--backfill|--reconcile [options]|--verify-taxonomies|--setup-schemas [--force]|--sync-taxonomies [--rename-input]|--snapshot-taxonomy-names|--owner|--healthcheck|--check-maps|--shadow-batch|--project-batch|--refresh-counts|--shadow-refresh-counts|--project-refresh-counts|--transfer-owner python go|--transfer-owner go python]")
		os.Exit(2)
	}
	var input struct {
		Row  Row  `json:"row"`
		Maps Maps `json:"maps"`
	}
	decoder := json.NewDecoder(os.Stdin)
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&input); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	doc, err := project(input.Row, input.Maps)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	if err := json.NewEncoder(os.Stdout).Encode(doc); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func projectBatch() error {
	var input struct {
		Rows []Row `json:"rows"`
		Maps Maps  `json:"maps"`
	}
	decoder := json.NewDecoder(os.Stdin)
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&input); err != nil {
		return fmt.Errorf("decode projection batch: %w", err)
	}
	if len(input.Rows) == 0 || len(input.Rows) > 2000 {
		return fmt.Errorf("projection batch must have 1..2000 rows")
	}
	docs := make([]map[string]any, 0, len(input.Rows))
	for _, row := range input.Rows {
		doc, err := project(row, input.Maps)
		if err != nil {
			return err
		}
		docs = append(docs, doc)
	}
	return json.NewEncoder(os.Stdout).Encode(docs)
}

func healthcheck() error {
	port := 9093
	if raw := os.Getenv("METRICS_PORT"); raw != "" {
		parsed, err := strconv.Atoi(raw)
		if err != nil || parsed < 1 || parsed > 65535 {
			return fmt.Errorf("METRICS_PORT must be valid")
		}
		port = parsed
	}
	client := &http.Client{Timeout: 3 * time.Second}
	response, err := client.Get(fmt.Sprintf("http://127.0.0.1:%d/health", port))
	if err != nil {
		return fmt.Errorf("exporter health request: %w", err)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return fmt.Errorf("exporter health returned HTTP %d", response.StatusCode)
	}
	return nil
}

func checkMaps() error {
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	pool, err := openPool(ctx)
	if err != nil {
		return err
	}
	defer pool.Close()
	maps, err := loadMaps(ctx, pool)
	if err != nil {
		return fmt.Errorf("load taxonomy maps: %w", err)
	}
	return json.NewEncoder(os.Stdout).Encode(map[string]int{
		"locations": len(maps.LocationNames), "location_ancestors": len(maps.LocationAncestors),
		"occupations": len(maps.OccupationNames), "occupation_ancestors": len(maps.OccupationAncestors),
		"seniorities": len(maps.SeniorityNames), "technologies": len(maps.TechnologyNames),
	})
}

func openPool(ctx context.Context) (*pgxpool.Pool, error) {
	connectionString := os.Getenv("LOCAL_DATABASE_URL")
	if connectionString == "" {
		return nil, fmt.Errorf("LOCAL_DATABASE_URL is required")
	}
	config, err := pgxpool.ParseConfig(connectionString)
	if err != nil {
		return nil, fmt.Errorf("invalid local database configuration")
	}
	config.MaxConns = 1
	pool, err := pgxpool.NewWithConfig(ctx, config)
	if err != nil {
		return nil, fmt.Errorf("could not open local database pool")
	}
	if err := pool.Ping(ctx); err != nil {
		pool.Close()
		return nil, fmt.Errorf("local database is unavailable")
	}
	return pool, nil
}

func shadowBatch() error {
	ctx, cancel := context.WithTimeout(context.Background(), 120*time.Second)
	defer cancel()
	pool, err := openPool(ctx)
	if err != nil {
		return err
	}
	defer pool.Close()
	maps, err := loadMaps(ctx, pool)
	if err != nil {
		return fmt.Errorf("load taxonomy maps: %w", err)
	}
	var cutoff time.Time
	if err := pool.QueryRow(ctx, "SELECT clock_timestamp()").Scan(&cutoff); err != nil {
		return fmt.Errorf("capture read-only shadow cutoff: %w", err)
	}
	start := cursor{UpdatedAt: cutoff.Add(-6 * time.Hour), ID: zeroUUID}
	rows, _, err := fetchPostings(ctx, pool, start, cutoff, 200)
	if err != nil {
		return fmt.Errorf("read shadow postings: %w", err)
	}
	var digest hash.Hash = sha256.New()
	includeDocs := os.Getenv("GO_TYPESENSE_SHADOW_DOCS") == "1"
	var projected []map[string]any
	if includeDocs {
		projected = make([]map[string]any, 0, len(rows))
	}
	for _, row := range rows {
		doc, err := project(row, maps)
		if err != nil {
			return fmt.Errorf("project shadow posting: %w", err)
		}
		encoded, err := json.Marshal(doc)
		if err != nil {
			return fmt.Errorf("encode shadow document: %w", err)
		}
		digest.Write(encoded)
		digest.Write([]byte{'\n'})
		if includeDocs {
			projected = append(projected, doc)
		}
	}
	result := map[string]any{
		"rows": len(rows), "document_sha256": fmt.Sprintf("%x", digest.Sum(nil)),
		"cutoff": cutoff.UTC().Format(time.RFC3339Nano),
	}
	if includeDocs {
		result["documents"] = projected
	}
	return json.NewEncoder(os.Stdout).Encode(result)
}
