package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"testing/fstest"
	"time"

	"github.com/jackc/pgx/v5"
)

// recordedLocalMigrationStatements pins, for each revision deployed before the
// chain became hand-written, the SHA-256 of its executed statements joined by
// NUL. Databases record only the revision ID in alembic_version, so these
// revisions must never change: edit by adding a new revision instead.
var recordedLocalMigrationStatements = []string{
	"a60324d5164d2f4a16306f2b97f7b54a629ac13309bc6b65aa49ffe8bbe9d56b", // 0001
	"9867f8c91b78c3ac0c5c00a40cf1db0870b4c28ddcdd8f27757673a96f72cae4", // 0002
	"8557dd6bac551118d2d455b121f6c72b20a358d00da2e8e089bebe80b1e6c596", // 0003
	"b81bcc790f3da84209f28168e5e92dae0f87b2856f1ba45d5377beeed0e0d8ec", // 0004
	"434dcf05cd5be2bb833c9451289f437187f1df80eb075047c4e0a281d6d8c111", // 0005
	"56857c8560d8692f84d037755c0b879fcac52f20194f73e3c4b99de78e4bf9a3", // 0006
	"41e7f78c705729a42368702b61188b8722f792208a63d15ae2f0e1a48fbb0808", // 0007
	"a69559e7868065c97dc254d8d48c8bbde2e5cb7830c05cde0f8c236c2101c505", // 0008
	"50d52be3604aafff2ecad8aac351005796c77259001f34c8f8f8221c91660099", // 0009
	"731155e1baacf266abf795f2188bef6b39f6d5bd6bf991796c5add74fbcd0c8f", // 0010
	"d58f63a277cfc5020a521dbcd9508cd7cbe6c13b660df80b80aef67866985407", // 0011
	"b0438d13e00cb9d5f71f7fffa127a0d39a6d96cce795f0787af25ebeb6dbf3c5", // 0012
	"9dfe6679271f7596879e4ad5d304d999723ddca63031b8756d8d6aa14755e3d3", // 0013
	"e2041c3c8a89a2409a29f354c12e364840ed28afd46a582a55c894754e5a7149", // 0014
	"269d1ad7b6d9d89c896c22be27c617337b8aa669002ef2f9d530d33ed7b39613", // 0015
	"a27aaef992f9d543fa799b8df18989f1959275323360af998f94755905343cb5", // 0016
	"ebf956ff6f48f0a5ea61bc10d29653ced9fa5df7438b48aff5337c8f20287da6", // 0017
	"2118591861ea61104da37994b94218c61adadd8d6464929dfbb4b29ceea11488", // 0018
	"d7b5b09e183dec8c325e843a8fb0c6f3aa2cafb13339a45359a22c759a6ad103", // 0019
	"20b1b077dce64210d03d86d1f13c476973f092917849667991c9f64020d9498f", // 0020
	"e038765f13c322162689ec3327ba0bd6e4fec65e39a584d9dfa2af937544412e", // 0021
	"dc723cdcf0a9f131b7a5be75f78555dc0b5dcc7df9ade48472f5235c27939706", // 0022
	"a2c14f037f4520c40280cda4c8c4f286d861158c07c1292df0f368e737f5cff4", // 0023
	"524b4af02bced8e1fd410ea3cee506071e4badf451356fbb161de31b0fceb816", // 0024
	"ac01c34ca9455927bf328b7c366385529c3d3bf8310b1f57401776fbc8ff4895", // 0025
	"e6671ebaa5cdb61e106f5f22182598ae2977af4647cd9b114b48701ecedc205a", // 0026
	"15c45553324e8ff315fd71beb279e4bc090321b797373394f4e6f1f92b486f6c", // 0027
	"919ae50e325cc0241848bcf7035d3e7b8901051be05ff4e7abb7f55c9e8421a3", // 0028
	"073b6dbcd4ec5e325960458ce8d3340e2612a217d2f04829c8a505e2996498e3", // 0029
	"dbab1b477c2e8feab9f1ada578cf5f903a4cc620ae7d2930be6785a5ecd80744", // 0030
	"419af293d617b52ee5964c1352df2931cd1635de0261cce05a0571206b4c3097", // 0031
	"7c6dfade7087e50478fd2e9e4f9fcdbb7497d0636fae86082e6f86baf6879323", // 0032
	"15c89474eb950cce4905967ceee229ec11adf3f3604f020dc8a96f70de263432", // 0033
	"b218fb7921e2f5db3d8314c30548be4b531f25a50ab88ddb4b2b39f85f1d3d87", // 0034
	"1c6d331c1b1625c38376ee13bc171b102e1e3f22ae6d2b01027c5a27932ae6c9", // 0035
	"b1c62ab2201321fcbb84f45361694b9014f7fa1016bcf497ecee88e42bf8a406", // 0036
	"3cd6cc034050faea58be205d2643ac88c89f0b9885d890e1f51e8c0942af6e18", // 0037
	"c801ed27865fedee6d33ccfe2977a21fc6a640f7a5d9a83578c2028011cdd4ab", // 0038
	"12d5f93e33807730ee1aaca375a4a18929245b7144b806f31f11c86f6248457c", // 0039
	"5a7c1291653510ea25e0ca30bbdfa7e98ebe4e64094dac392687c2d21bbb65c2", // 0040
	"3e96e63647e38839b611ace32b892f7645dc10e6a5b6d082aa46076ac2e9bc94", // 0041
	"624614480f1888fa04bba498b669928abbd9ef75b91beb59cdb7ea114ccdbb80", // 0042
}

func TestLocalMigrationChainKeepsRecordedIdentities(t *testing.T) {
	manifest, err := loadLocalMigrations()
	if err != nil {
		t.Fatal(err)
	}
	if len(manifest.Revisions) < len(recordedLocalMigrationStatements) {
		t.Fatalf("chain has %d revisions, %d are recorded", len(manifest.Revisions), len(recordedLocalMigrationStatements))
	}
	for i, expected := range recordedLocalMigrationStatements {
		revision := manifest.Revisions[i]
		if got := sha256Hex([]byte(strings.Join(revision.Statements, "\x00"))); got != expected {
			t.Errorf("revision %s executes different SQL: %s", revision.ID, got)
		}
		special := ""
		switch revision.ID {
		case "0004":
			special = "phantom-chunks"
			if revision.RepairSHA256 != "d32fd55f0845830f759f9e6654901a343bdbb6625952b433b4b81c44f143b5c9" || revision.Chunk != 1000 || revision.MaxIterations != 500 {
				t.Errorf("revision 0004 repair changed: %+v", revision)
			}
		case "0027":
			special = "location-name-index"
			if revision.IndexName != "idx_location_name_lower_lookup" {
				t.Errorf("revision 0027 index changed: %q", revision.IndexName)
			}
		}
		if revision.Special != special {
			t.Errorf("revision %s special %q, recorded %q", revision.ID, revision.Special, special)
		}
	}
}

// TestLocalMigrationChainKeepsBaseRevisions compares the chain with a copy of
// the base branch's local-migrations directory. CI sets the variable on pull
// requests, so a deployed revision cannot be edited, removed or renumbered.
func TestLocalMigrationChainKeepsBaseRevisions(t *testing.T) {
	dir := os.Getenv("JOBSEEK_BASE_LOCAL_MIGRATIONS")
	if dir == "" {
		t.Skip("JOBSEEK_BASE_LOCAL_MIGRATIONS is not set")
	}
	body, err := os.ReadFile(filepath.Join(dir, "manifest.json"))
	if err != nil {
		t.Fatal(err)
	}
	var schema struct{ Schema string }
	if err := json.Unmarshal(body, &schema); err != nil {
		t.Fatal(err)
	}
	// Only the pull request that introduced the v2 format has a v1 base;
	// recordedLocalMigrationStatements covers it. Remove this skip once v2
	// is on main.
	if schema.Schema == "jobseek.local-schema-migrations/v1" {
		t.Skip("base manifest is v1; recordedLocalMigrationStatements covers the format change")
	}
	base, err := loadLocalMigrationsFrom(os.DirFS(dir), ".")
	if err != nil {
		t.Fatal("base chain", err)
	}
	current, err := loadLocalMigrations()
	if err != nil {
		t.Fatal(err)
	}
	if err := compareLocalMigrationChains(base, current); err != nil {
		t.Fatal(err)
	}
}

// compareLocalMigrationChains returns an error unless every revision of base
// is present, unchanged and in the same position in current.
func compareLocalMigrationChains(base, current localMigrationManifest) error {
	if base.Schema != current.Schema {
		return fmt.Errorf("manifest schema %q differs from base %q", current.Schema, base.Schema)
	}
	if len(current.Revisions) < len(base.Revisions) {
		return fmt.Errorf("chain has %d revisions, base has %d", len(current.Revisions), len(base.Revisions))
	}
	for i, revision := range base.Revisions {
		if !reflect.DeepEqual(revision, current.Revisions[i]) {
			return fmt.Errorf("revision %s differs from the base branch", revision.ID)
		}
	}
	return nil
}

func TestCompareLocalMigrationChains(t *testing.T) {
	base, err := loadLocalMigrationsFrom(localMigrationTestFS(t), "m")
	if err != nil {
		t.Fatal(err)
	}
	cases := map[string]struct {
		want  string
		alter func(t *testing.T, files fstest.MapFS)
	}{
		"unchanged": {"", func(t *testing.T, files fstest.MapFS) {}},
		"byte flipped": {"revision 0012 differs", func(t *testing.T, files fstest.MapFS) {
			data := files["m/0012.sql"].Data
			data[0] ^= 0x20
			rehash(t, files, "0012.sql")
		}},
		"last revision dropped": {"chain has 41 revisions, base has 42", func(t *testing.T, files fstest.MapFS) {
			editManifest(t, files, func(manifest map[string]any) {
				revisions := manifest["revisions"].([]any)
				manifest["revisions"] = revisions[:len(revisions)-1]
				manifest["head"] = "0041"
			})
			delete(files, "m/0042.sql")
		}},
		"revisions swapped and renumbered": {"revision 0002 differs", func(t *testing.T, files fstest.MapFS) {
			two, three := files["m/0002.sql"].Data, files["m/0003.sql"].Data
			files["m/0002.sql"].Data = bytes.Replace(bytes.Replace(three, []byte("'0003'"), []byte("'0002'"), 1), []byte("'0002';"), []byte("'0001';"), 1)
			files["m/0003.sql"].Data = bytes.Replace(bytes.Replace(two, []byte("'0002'"), []byte("'0003'"), 1), []byte("'0001';"), []byte("'0002';"), 1)
			rehash(t, files, "0002.sql")
			rehash(t, files, "0003.sql")
		}},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			files := localMigrationTestFS(t)
			c.alter(t, files)
			current, err := loadLocalMigrationsFrom(files, "m")
			if err != nil {
				t.Fatal("altered copy must still be a valid chain", err)
			}
			err = compareLocalMigrationChains(base, current)
			if c.want == "" && err != nil || c.want != "" && (err == nil || !strings.Contains(err.Error(), c.want)) {
				t.Fatalf("got %v, want %q", err, c.want)
			}
		})
	}
	bumped := base
	bumped.Schema = "jobseek.local-schema-migrations/v3"
	if err := compareLocalMigrationChains(base, bumped); err == nil || !strings.Contains(err.Error(), "manifest schema") {
		t.Fatalf("schema bump: got %v", err)
	}
}

func localMigrationTestFS(t *testing.T) fstest.MapFS {
	t.Helper()
	entries, err := localMigrationFiles.ReadDir("local-migrations")
	if err != nil {
		t.Fatal(err)
	}
	files := fstest.MapFS{}
	for _, entry := range entries {
		body, err := localMigrationFiles.ReadFile("local-migrations/" + entry.Name())
		if err != nil {
			t.Fatal(err)
		}
		files["m/"+entry.Name()] = &fstest.MapFile{Data: body}
	}
	return files
}

// editManifest rewrites the copied manifest.json through edit.
func editManifest(t *testing.T, files fstest.MapFS, edit func(manifest map[string]any)) {
	t.Helper()
	var manifest map[string]any
	if err := json.Unmarshal(files["m/manifest.json"].Data, &manifest); err != nil {
		t.Fatal(err)
	}
	edit(manifest)
	body, err := json.Marshal(manifest)
	if err != nil {
		t.Fatal(err)
	}
	files["m/manifest.json"] = &fstest.MapFile{Data: body}
}

// rehash records the current digest of file in the manifest, so a test can
// reach the checks that run after the digest comparison.
func rehash(t *testing.T, files fstest.MapFS, file string) {
	t.Helper()
	editManifest(t, files, func(manifest map[string]any) {
		for _, revision := range manifest["revisions"].([]any) {
			entry := revision.(map[string]any)
			if entry["file"] == file {
				entry["sha256"] = sha256Hex(files["m/"+file].Data)
			}
		}
	})
}

func TestLocalMigrationChainRejectsAlteredFiles(t *testing.T) {
	if _, err := loadLocalMigrationsFrom(localMigrationTestFS(t), "m"); err != nil {
		t.Fatal("unaltered copy rejected", err)
	}
	cases := map[string]struct {
		want  string
		alter func(t *testing.T, files fstest.MapFS)
	}{
		"edited statement": {"0002 SQL identity invalid", func(t *testing.T, files fstest.MapFS) {
			files["m/0002.sql"].Data = bytes.Replace(files["m/0002.sql"].Data, []byte("slug TEXT"), []byte("slug VARCHAR"), 1)
		}},
		"edited repair query": {"repair statement identity invalid", func(t *testing.T, files fstest.MapFS) {
			files["m/phantom-chunks.sql"].Data = append(files["m/phantom-chunks.sql"].Data, ' ')
		}},
		"swapped revisions": {"0002 does not end with its ledger stamp", func(t *testing.T, files fstest.MapFS) {
			files["m/0002.sql"], files["m/0003.sql"] = files["m/0003.sql"], files["m/0002.sql"]
			rehash(t, files, "0002.sql")
			rehash(t, files, "0003.sql")
		}},
		"missing ledger stamp": {"0003 does not end with its ledger stamp", func(t *testing.T, files fstest.MapFS) {
			body := string(files["m/0003.sql"].Data)
			files["m/0003.sql"].Data = []byte(body[:strings.LastIndex(body, "\n\n-- split-statement")] + "\n")
			rehash(t, files, "0003.sql")
		}},
		"unclosed autocommit scope": {"0005 leaves an autocommit scope open", func(t *testing.T, files fstest.MapFS) {
			files["m/0005.sql"].Data = bytes.Replace(files["m/0005.sql"].Data, []byte("BEGIN;"), []byte("SELECT 1;"), 1)
			rehash(t, files, "0005.sql")
		}},
		"empty statement": {"0002 has an empty statement", func(t *testing.T, files fstest.MapFS) {
			files["m/0002.sql"].Data = append([]byte("-- split-statement\n"), files["m/0002.sql"].Data...)
			rehash(t, files, "0002.sql")
		}},
		"unlisted file": {"9999.sql is not in the manifest", func(t *testing.T, files fstest.MapFS) {
			files["m/9999.sql"] = &fstest.MapFile{Data: []byte("SELECT 1;\n")}
		}},
		"gap in numbering": {"chain invalid at 0003", func(t *testing.T, files fstest.MapFS) {
			files["m/manifest.json"].Data = bytes.Replace(files["m/manifest.json"].Data, []byte(`"id": "0002"`), []byte(`"id": "0003"`), 1)
		}},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			files := localMigrationTestFS(t)
			c.alter(t, files)
			if _, err := loadLocalMigrationsFrom(files, "m"); err == nil || !strings.Contains(err.Error(), c.want) {
				t.Fatalf("altered chain: got %v, want %q", err, c.want)
			}
		})
	}
}

func migrationFixtureConnection(t *testing.T, ctx context.Context, name string) (*pgx.Conn, string) {
	t.Helper()
	dsn := os.Getenv("JOBSEEK_ORDINARY_QUEUE_TEST_DATABASE_URL")
	if dsn == "" {
		if os.Getenv("JOBSEEK_ORDINARY_QUEUE_REQUIRE_POSTGRES") == "1" {
			t.Fatal("private fixture required")
		}
		t.Skip("requires isolated migrated fixture")
	}
	u, e := url.Parse(dsn)
	if e != nil || u.Hostname() != "127.0.0.1" && u.Hostname() != "localhost" || !strings.HasSuffix(u.Path, "_ordinary_worker_test") {
		t.Fatal("requires private local fixture")
	}
	if name != "jobseek_native1040_migration_go_test" && name != "jobseek_source_coverage_test" {
		t.Fatal("unowned schema fixture name")
	}
	admin, e := pgx.Connect(ctx, dsn)
	if e != nil {
		t.Fatal("fixture administrator unavailable")
	}
	if _, e := admin.Exec(ctx, "CREATE DATABASE "+pgx.Identifier{name}.Sanitize()); e != nil {
		admin.Close(ctx)
		t.Fatal("private migration database already exists or cannot be created")
	}
	t.Cleanup(func() {
		cleanup, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_, e := admin.Exec(cleanup, "DROP DATABASE "+pgx.Identifier{name}.Sanitize()+" WITH (FORCE)")
		if e != nil {
			t.Error("private schema fixture cleanup failed")
		}
		admin.Close(cleanup)
	})
	u.Path = "/" + name
	conn, e := pgx.Connect(ctx, u.String())
	if e != nil {
		t.Fatal("schema fixture unavailable")
	}
	t.Cleanup(func() { conn.Close(context.Background()) })
	return conn, u.String()
}

func schemaMigrationCatalog(ctx context.Context, conn *pgx.Conn) ([]string, error) {
	query := `SELECT entry FROM (
 SELECT 'column:'||c.relname||':'||a.attname||':'||pg_catalog.format_type(a.atttypid,a.atttypmod)||':'||a.attnotnull||':'||COALESCE(pg_get_expr(d.adbin,d.adrelid),'') AS entry FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_attribute a ON a.attrelid=c.oid LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum WHERE n.nspname='public' AND c.relkind='r' AND a.attnum>0 AND NOT a.attisdropped
 UNION ALL SELECT 'index:'||indexname||':'||indexdef FROM pg_indexes WHERE schemaname='public'
 UNION ALL SELECT 'constraint:'||c.relname||':'||s.conname||':'||pg_get_constraintdef(s.oid) FROM pg_constraint s JOIN pg_class c ON c.oid=s.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public'
 UNION ALL SELECT 'function:'||p.proname||':'||pg_get_functiondef(p.oid) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.prokind='f'
 UNION ALL SELECT 'trigger:'||tgname||':'||pg_get_triggerdef(t.oid) FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND NOT t.tgisinternal
 UNION ALL SELECT 'sequence:'||sequencename||':'||start_value||':'||min_value||':'||max_value||':'||increment_by||':'||cycle FROM pg_sequences WHERE schemaname='public'
 ) x ORDER BY entry`
	rows, e := conn.Query(ctx, query)
	if e != nil {
		return nil, e
	}
	defer rows.Close()
	entries := []string{}
	for rows.Next() {
		var entry string
		if e := rows.Scan(&entry); e != nil {
			return nil, e
		}
		entries = append(entries, entry)
	}
	return entries, rows.Err()
}

func TestRealLocalMigrationChunkRepairAndConcurrentIndex(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	conn, _ := migrationFixtureConnection(t, ctx, "jobseek_native1040_migration_go_test")
	if _, e := migrateLocalThrough(ctx, conn, "0003"); e != nil {
		t.Fatal(e)
	}
	if _, e := conn.Exec(ctx, `INSERT INTO job_board(id,company_id,board_slug,board_url,board_status,is_enabled) VALUES ('00000000-0000-0000-0000-000000000001','00000000-0000-0000-0000-000000000099','dead','https://dead.invalid','disabled',false),('00000000-0000-0000-0000-000000000002','00000000-0000-0000-0000-000000000099','paused','https://paused.invalid','active',false); INSERT INTO job_posting(company_id,board_id,source_url,next_scrape_at) SELECT '00000000-0000-0000-0000-000000000099','00000000-0000-0000-0000-000000000001','https://dead.invalid/job/'||n,now() FROM generate_series(1,1001) n;INSERT INTO job_posting(company_id,board_id,source_url,next_scrape_at) VALUES('00000000-0000-0000-0000-000000000099','00000000-0000-0000-0000-000000000002','https://paused.invalid/job/1',now())`); e != nil {
		t.Fatal("source data fixture", e)
	}
	if _, e := migrateLocalThrough(ctx, conn, "0004"); e != nil {
		t.Fatal(e)
	}
	var dead, paused int
	if e := conn.QueryRow(ctx, `SELECT count(*) FILTER(WHERE board_id='00000000-0000-0000-0000-000000000001' AND NOT is_active AND next_scrape_at IS NULL),count(*) FILTER(WHERE board_id='00000000-0000-0000-0000-000000000002' AND is_active AND next_scrape_at IS NOT NULL) FROM job_posting`).Scan(&dead, &paused); e != nil || dead != 1001 || paused != 1 {
		t.Fatal("chunked data predicate/conservation", e, dead, paused)
	}
	if _, e := migrateLocalThrough(ctx, conn, "0026"); e != nil {
		t.Fatal(e)
	}
	if _, e := conn.Exec(ctx, "CREATE TABLE location_name(name text);CREATE INDEX idx_location_name_lower_lookup ON location_name(name)"); e != nil {
		t.Fatal(e)
	}
	if _, e := migrateLocalThrough(ctx, conn, "0027"); e == nil {
		t.Fatal("invalid concurrent index migration succeeded")
	}
	if stamp, e := currentLocalMigration(ctx, conn); e != nil || stamp != "0026" {
		t.Fatal("failed autocommit operation advanced version", e, stamp)
	}
	if _, e := conn.Exec(ctx, "ALTER TABLE location_name ADD COLUMN location_id bigint"); e != nil {
		t.Fatal(e)
	}
	if _, e := migrateLocalThrough(ctx, conn, "0027"); e != nil {
		t.Fatal(e)
	}
	var valid bool
	var definition string
	if e := conn.QueryRow(ctx, "SELECT indisvalid,pg_get_indexdef(indexrelid) FROM pg_index WHERE indexrelid='idx_location_name_lower_lookup'::regclass").Scan(&valid, &definition); e != nil || !valid || !strings.Contains(definition, "lower(name)") || !strings.Contains(definition, "INCLUDE (location_id)") {
		t.Fatal("concurrent replacement index", e)
	}
}

func TestRealLocalMigrationFreshSchemaFromCompiledCLI(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	conn, dsn := migrationFixtureConnection(t, ctx, "jobseek_native1040_migration_go_test")
	manifest, e := loadLocalMigrations()
	if e != nil {
		t.Fatal(e)
	}
	binary := filepath.Join(t.TempDir(), "go-typesense-exporter")
	if output, e := exec.CommandContext(ctx, "go", "build", "-o", binary, ".").CombinedOutput(); e != nil {
		t.Fatalf("native migration CLI build failed: %s", output)
	}
	command := exec.CommandContext(ctx, binary, "--migrate-local")
	command.Env = []string{"LOCAL_DATABASE_URL=" + dsn, "CRAWLER_DB_ROLE=fixture-migrate"}
	output, e := command.CombinedOutput()
	var result map[string]string
	if e != nil || json.Unmarshal(output, &result) != nil || result["schema_revision"] != manifest.Head {
		t.Fatalf("compiled native fresh migration failed: %s", output)
	}
	before, e := schemaMigrationCatalog(ctx, conn)
	if e != nil || len(before) < 50 {
		t.Fatal("fresh schema catalog", e, len(before))
	}
	if repeat, e := migrateLocal(ctx, conn); e != nil || repeat != manifest.Head {
		t.Fatal("native migration at current head not idempotent", e)
	}
	after, e := schemaMigrationCatalog(ctx, conn)
	if e != nil || !reflect.DeepEqual(before, after) {
		t.Fatal("migration at current head changed the schema", e)
	}
	var rows int
	if e := conn.QueryRow(ctx, "SELECT count(*) FROM alembic_version WHERE version_num=$1", manifest.Head).Scan(&rows); e != nil || rows != 1 {
		t.Fatal("ledger stamp", e, rows)
	}
}

func TestRealLocalMigrationRejectsUnknownHeadsAndRollsBackTransactionalDDL(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	conn, _ := migrationFixtureConnection(t, ctx, "jobseek_native1040_migration_go_test")
	if _, e := conn.Exec(ctx, "CREATE TABLE alembic_version(version_num varchar(32) PRIMARY KEY);INSERT INTO alembic_version VALUES('future')"); e != nil {
		t.Fatal(e)
	}
	if _, e := migrateLocal(ctx, conn); e == nil {
		t.Fatal("unknown revision accepted")
	}
	if _, e := conn.Exec(ctx, "DELETE FROM alembic_version;INSERT INTO alembic_version VALUES('0001'),('0002')"); e != nil {
		t.Fatal(e)
	}
	if _, e := migrateLocal(ctx, conn); e == nil {
		t.Fatal("multiple heads accepted")
	}
	if _, e := conn.Exec(ctx, "DELETE FROM alembic_version"); e != nil {
		t.Fatal(e)
	}
	if _, e := migrateLocalThrough(ctx, conn, "0001"); e != nil {
		t.Fatal("existing empty version table", e)
	}
	if _, e := conn.Exec(ctx, "ALTER TABLE job_posting DROP COLUMN location_types"); e != nil {
		t.Fatal(e)
	}
	if _, e := migrateLocalThrough(ctx, conn, "0002"); e == nil {
		t.Fatal("broken transactional DDL accepted")
	}
	stamp, e := currentLocalMigration(ctx, conn)
	var created *string
	if e != nil || stamp != "0001" || conn.QueryRow(ctx, "SELECT to_regclass('public.company')::text").Scan(&created) != nil || created != nil {
		t.Fatal("failed transactional revision retained DDL or advanced stamp", e, stamp)
	}
	if _, e := conn.Exec(ctx, "ALTER TABLE job_posting ADD COLUMN location_types text[]"); e != nil {
		t.Fatal(e)
	}
	if head, e := migrateLocalThrough(ctx, conn, "0002"); e != nil || head != "0002" {
		t.Fatal("transactional retry failed", e)
	}
}
