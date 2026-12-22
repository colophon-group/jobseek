package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
)

//go:embed local-migrations/*.sql local-migrations/manifest.json
var localMigrationFiles embed.FS

const (
	localMigrationSchema   = "jobseek.local-schema-migrations/v2"
	localMigrationSplit    = "-- split-statement"
	localMigrationRepair   = "phantom-chunks.sql"
	localMigrationLedger   = "alembic_version"
	localMigrationMaxCount = 9999
)

// localMigration is one manifest entry. Statements are read from File and
// split on lines that equal localMigrationSplit.
type localMigration struct {
	ID            string   `json:"id"`
	File          string   `json:"file"`
	SHA256        string   `json:"sha256"`
	Special       string   `json:"special"`
	RepairSHA256  string   `json:"repair_sha256,omitempty"`
	Chunk         int      `json:"chunk,omitempty"`
	MaxIterations int      `json:"max_iterations,omitempty"`
	IndexName     string   `json:"index_name,omitempty"`
	Statements    []string `json:"-"`
}
type localMigrationManifest struct {
	Schema    string           `json:"schema"`
	Head      string           `json:"head"`
	Revisions []localMigration `json:"revisions"`
}

func loadLocalMigrations() (localMigrationManifest, error) {
	return loadLocalMigrationsFrom(localMigrationFiles, "local-migrations")
}

// loadLocalMigrationsFrom validates the chain in dir: revisions are numbered
// 0001, 0002, ... without gaps, every file matches its manifest digest, every
// SQL file in dir is listed, autocommit scopes are closed, and each revision
// ends by stamping its own ID into the ledger.
func loadLocalMigrationsFrom(files fs.FS, dir string) (localMigrationManifest, error) {
	var manifest localMigrationManifest
	body, err := fs.ReadFile(files, path.Join(dir, "manifest.json"))
	if err != nil {
		return manifest, errors.New("local migration manifest invalid")
	}
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.DisallowUnknownFields()
	if decoder.Decode(&manifest) != nil || manifest.Schema != localMigrationSchema || len(manifest.Revisions) == 0 || len(manifest.Revisions) > localMigrationMaxCount {
		return manifest, errors.New("local migration manifest invalid")
	}
	listed := map[string]bool{}
	previous := ""
	for i := range manifest.Revisions {
		revision := &manifest.Revisions[i]
		if revision.ID != fmt.Sprintf("%04d", i+1) || revision.File != revision.ID+".sql" || revision.Special != "" && revision.Special != "phantom-chunks" && revision.Special != "location-name-index" {
			return manifest, fmt.Errorf("local migration chain invalid at %s", revision.ID)
		}
		body, err := fs.ReadFile(files, path.Join(dir, revision.File))
		if err != nil || sha256Hex(body) != revision.SHA256 {
			return manifest, fmt.Errorf("local migration %s SQL identity invalid", revision.ID)
		}
		listed[revision.File] = true
		statements, err := splitLocalMigration(string(body))
		if err != nil {
			return manifest, fmt.Errorf("local migration %s %v", revision.ID, err)
		}
		if statements[len(statements)-1] != localMigrationStamp(revision.ID, previous) {
			return manifest, fmt.Errorf("local migration %s does not end with its ledger stamp", revision.ID)
		}
		revision.Statements = statements
		if revision.Special == "phantom-chunks" {
			body, err := fs.ReadFile(files, path.Join(dir, localMigrationRepair))
			if err != nil || sha256Hex(body) != revision.RepairSHA256 {
				return manifest, errors.New("local repair statement identity invalid")
			}
			listed[localMigrationRepair] = true
		}
		previous = revision.ID
	}
	if previous != manifest.Head {
		return manifest, errors.New("local migration head invalid")
	}
	entries, err := fs.ReadDir(files, dir)
	if err != nil {
		return manifest, errors.New("local migration directory unreadable")
	}
	for _, entry := range entries {
		if strings.HasSuffix(entry.Name(), ".sql") && !listed[entry.Name()] {
			return manifest, fmt.Errorf("local migration file %s is not in the manifest", entry.Name())
		}
	}
	return manifest, nil
}

// splitLocalMigration returns the statements of one migration file. Each
// statement is executed with one Exec call, so DO bodies and functions need
// no special quoting. The statements "COMMIT;" and "BEGIN;" bracket SQL
// that must run outside a transaction, such as CREATE INDEX CONCURRENTLY.
func splitLocalMigration(body string) ([]string, error) {
	statements := []string{}
	current := []string{}
	flush := func() error {
		statement := strings.TrimSpace(strings.Join(current, "\n"))
		if statement == "" {
			return errors.New("has an empty statement")
		}
		statements = append(statements, statement)
		current = current[:0]
		return nil
	}
	for _, line := range strings.Split(body, "\n") {
		if line == localMigrationSplit {
			if err := flush(); err != nil {
				return nil, err
			}
			continue
		}
		current = append(current, line)
	}
	if err := flush(); err != nil {
		return nil, err
	}
	autocommit := false
	for _, statement := range statements {
		switch statement {
		case "COMMIT;":
			if autocommit {
				return nil, errors.New("opens a second autocommit scope")
			}
			autocommit = true
		case "BEGIN;":
			if !autocommit {
				return nil, errors.New("closes an autocommit scope that is not open")
			}
			autocommit = false
		}
	}
	if autocommit {
		return nil, errors.New("leaves an autocommit scope open")
	}
	return statements, nil
}

// localMigrationStamp is the ledger write that must end each revision. The
// ledger table keeps its Alembic name so existing databases stay valid.
func localMigrationStamp(id, previous string) string {
	if previous == "" {
		return "INSERT INTO " + localMigrationLedger + " (version_num) VALUES ('" + id + "') RETURNING " + localMigrationLedger + ".version_num;"
	}
	return "UPDATE " + localMigrationLedger + " SET version_num='" + id + "' WHERE " + localMigrationLedger + ".version_num = '" + previous + "';"
}

func sha256Hex(body []byte) string {
	sum := sha256.Sum256(body)
	return hex.EncodeToString(sum[:])
}

func currentLocalMigration(ctx context.Context, conn *pgx.Conn) (string, error) {
	var relation *string
	if err := conn.QueryRow(ctx, "SELECT to_regclass('public.alembic_version')::text").Scan(&relation); err != nil {
		return "", err
	}
	if relation == nil {
		return "", nil
	}
	rows, err := conn.Query(ctx, "SELECT version_num FROM public.alembic_version")
	if err != nil {
		return "", err
	}
	defer rows.Close()
	current := ""
	for rows.Next() {
		if current != "" {
			return "", errors.New("multiple local migration heads")
		}
		if err := rows.Scan(&current); err != nil {
			return "", err
		}
	}
	return current, rows.Err()
}

// migrateLocal applies every revision after the one recorded in the ledger.
// Statements between "COMMIT;" and "BEGIN;" run in autocommit; all others run
// in a transaction that commits at the next autocommit scope or at the end.
// An interrupted special operation leaves the previous revision stamped so
// the bounded repair or retry runs again.
func migrateLocal(ctx context.Context, conn *pgx.Conn) (string, error) {
	return migrateLocalThrough(ctx, conn, "")
}

func migrateLocalThrough(ctx context.Context, conn *pgx.Conn, target string) (string, error) {
	manifest, err := loadLocalMigrations()
	if err != nil {
		return "", err
	}
	if target != "" {
		found := false
		for i, revision := range manifest.Revisions {
			if revision.ID == target {
				manifest.Revisions = manifest.Revisions[:i+1]
				manifest.Head = target
				found = true
				break
			}
		}
		if !found {
			return "", errors.New("unsupported local migration target")
		}
	}
	current, err := currentLocalMigration(ctx, conn)
	if err != nil {
		return "", errors.New("local schema revision unavailable")
	}
	start := 0
	if current != "" {
		start = -1
		for i, r := range manifest.Revisions {
			if r.ID == current {
				start = i + 1
				break
			}
		}
		if start < 0 {
			return "", errors.New("unsupported local schema revision")
		}
	}
	var tx pgx.Tx
	defer func() {
		if tx != nil {
			rollback, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			_ = tx.Rollback(rollback)
		}
	}()
	commit := func() error {
		if tx == nil {
			return nil
		}
		err := tx.Commit(ctx)
		tx = nil
		return err
	}
	for _, revision := range manifest.Revisions[start:] {
		// The special handling below (the 0004 chunk loop and the 0027
		// DROP/CREATE INDEX CONCURRENTLY) is part of those revisions but is
		// not covered by the manifest digests. Do not change it: deployed
		// databases have already run it.
		if revision.Special != "" {
			if revision.Special == "phantom-chunks" {
				if err := commit(); err != nil {
					return "", fmt.Errorf("local migration %s commit rejected", revision.ID)
				}
				query, err := localMigrationFiles.ReadFile("local-migrations/" + localMigrationRepair)
				if err != nil {
					return "", err
				}
				if revision.Chunk != 1000 || revision.MaxIterations != 500 {
					return "", errors.New("phantom migration bounds invalid")
				}
				for i := 0; i < revision.MaxIterations; i++ {
					tag, err := conn.Exec(ctx, string(query), revision.Chunk)
					if err != nil {
						return "", fmt.Errorf("local migration %s repair rejected", revision.ID)
					}
					if tag.RowsAffected() == 0 {
						break
					}
				}
			} else {
				var table *string
				query := conn.QueryRow
				if tx != nil {
					query = tx.QueryRow
				}
				if err := query(ctx, "SELECT to_regclass('public.location_name')::text").Scan(&table); err != nil {
					return "", errors.New("local location index preflight rejected")
				}
				if table != nil {
					if err := commit(); err != nil {
						return "", fmt.Errorf("local migration %s commit rejected", revision.ID)
					}
					if revision.IndexName != "idx_location_name_lower_lookup" {
						return "", errors.New("local index identity invalid")
					}
					for _, sql := range []string{"DROP INDEX CONCURRENTLY IF EXISTS idx_location_name_lower_lookup", "CREATE INDEX CONCURRENTLY idx_location_name_lower_lookup ON location_name (lower(name)) INCLUDE (location_id)"} {
						if _, err := conn.Exec(ctx, sql); err != nil {
							return "", errors.New("local concurrent index migration rejected")
						}
					}
				}
			}
		}
		autocommit := false
		for _, sql := range revision.Statements {
			switch sql {
			case "COMMIT;":
				if err := commit(); err != nil {
					return "", fmt.Errorf("local migration %s commit rejected", revision.ID)
				}
				autocommit = true
				continue
			case "BEGIN;":
				autocommit = false
				continue
			}
			if autocommit {
				if _, err := conn.Exec(ctx, sql); err != nil {
					return "", fmt.Errorf("local migration %s autocommit SQL rejected", revision.ID)
				}
			} else {
				if tx == nil {
					tx, err = conn.Begin(ctx)
					if err != nil {
						return "", errors.New("local schema transaction rejected")
					}
				}
				if _, err := tx.Exec(ctx, sql); err != nil {
					return "", fmt.Errorf("local migration %s SQL rejected", revision.ID)
				}
			}
		}
	}
	if err := commit(); err != nil {
		return "", errors.New("local schema final commit rejected")
	}
	return manifest.Head, nil
}

func runLocalMigrate() error {
	dsn := os.Getenv("LOCAL_DATABASE_URL")
	if dsn == "" {
		return errors.New("LOCAL_DATABASE_URL is required")
	}
	role := os.Getenv("CRAWLER_DB_ROLE")
	if role == "" {
		role = "deploy-migrate"
	}
	config, err := providerCutoverPoolConfig(dsn, role)
	if err != nil {
		return errors.New("local migration connection invalid")
	}
	delete(config.ConnConfig.RuntimeParams, "statement_timeout")
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Minute)
	defer cancel()
	conn, err := pgx.ConnectConfig(ctx, config.ConnConfig)
	if err != nil {
		return errors.New("local migration database unavailable")
	}
	defer conn.Close(context.Background())
	head, err := migrateLocal(ctx, conn)
	if err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(map[string]string{"schema_revision": head})
}
