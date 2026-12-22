# Go Typesense runtime

The posting CDC exporter runs with `--run`. It upserts active rows and deletes
inactive posting IDs before advancing the durable cursor. `--refresh-counts`
refreshes the five taxonomy/company count collections. PostgreSQL owns the posting cursor
and exporter owner. `--owner` is read-only; ownership transfers use the
explicit `--transfer-owner` compare-and-swap under the host mutation lock.

## Full posting backfill

`go-typesense-exporter --backfill` replaces the Python full reindex scan.
`crawler backfill-typesense` execs this command, preserving its exit status
and signal handling. The maintenance workflow invokes Go directly, followed
by the existing full reconciliation and taxonomy verification steps.

- Uses the same PostgreSQL posting/company query and acknowledgement contract
  as Go CDC. It scans both active and inactive rows to acknowledge every
  position, importing active documents and deleting inactive IDs.
- Holds the shared PostgreSQL exporter fence from safe-cutoff capture through
  the final cursor save. It does not change the durable exporter owner.
- Scans `(updated_at, id)` from the beginning below one fixed commit-safe
  cutoff, in batches of 2,000 (`EXPORT_BATCH_LIMIT` may select 1–2,000).
- Refreshes taxonomy maps every ten minutes. Upserts and deletes are idempotent.
  Each write retries transport, protocol, and per-document failures up to five
  times with 2/4/8/16-second waits. Persistent rejection fails the run.
- Saves the cursor only after the complete scan is acknowledged. Cancellation
  or failure leaves the prior cursor available for CDC/retry; a successful
  scan never rewinds it. Empty initial indexes do not create a synthetic cursor.
- Handles SIGTERM/SIGINT and has a four-hour process budget. The scheduled
  maintenance wrapper also bounds the full operation and retains its normal
  host lock, credential scoping, revision check, and non-overlap checks.
- Preserves `cron.start`/`cron.complete` events and optional Pushgateway
  completion gauges when `CRAWLER_PUSHGATEWAY_URL` is configured.

Run the existing `backfill-typesense` maintenance dispatch for production,
using its exact deployed revision guard. Do not run it inside the live
exporter's memory-limited container. A failed backfill can be retried from
the beginning; never manually move the cursor. The previous released image
retains the Python backfill for a cold rollback. Reconciliation is migrated in this release; the taxonomy verifier
below replaces the remaining Python step in the protected proof chain.

`go test -race ./...` covers projection, acknowledgement handling, scan failure,
replay, cancellation, and cursor monotonicity. Set
`GO_TYPESENSE_TEST_DATABASE_URL` to an isolated PostgreSQL instance to include
the real SQL/fence/import/restart fixture; CI always runs that fixture.

## Resumable Typesense reconciliation

`go-typesense-exporter --reconcile` compares a bounded UUID partition slice;
`--repair` applies and verifies repairs, `--full` completes the remaining
cycle, and `--repair --full --fresh-cycle` establishes a new complete proof.
`--max-partitions` defaults to 16; read-only scans also accept
`--start-partition`. Only `--target typesense` is accepted.

- Retains the existing PostgreSQL reconciliation lock, 256-partition state,
  run ledger, exporter cursor fence, and interrupted-run recovery. It never
  advances the posting CDC cursor or changes its owner.
- Compares active canonical postings with all remote postings. This includes
  active state and the existing user-visible payload fields.
  Signed 64-bit candidate-order words remain exact. Positional arrays retain
  their order; locale and occupation ancestor arrays are compared as multisets.
- Streams UTF-8 JSONL with a 1 MiB record bound. Transient or truncated exports
  retry from fresh attempt-local state. No partial export reaches a repair or
  deletion consumer. Unbucketed candidates retain the 50,000-ID/16 MiB limits.
- Repairs frozen candidates under the exporter fence, rereads local rows,
  verifies index output, and proves source stability. It allows two candidate
  repair attempts and three partition attempts before retaining the failed checkpoint.
  Deletes batch canonical UUIDs in sets of up to 100. Legacy opaque IDs use at
  most 20 concurrent individual requests, which finish before fence release.
- Final legacy bucket cleanup also holds the exporter fence, refuses to delete
  any candidate with an active canonical posting, and requires a second
  complete export before setting the durable bootstrap flag. A fresh full
  repair repeats this verification and records that it used active-only
  authority when the archive migration is available.
- `--candidate-order-benchmark-sha256` retains the readiness receipt format and
  rereads the successful durable ledger before emitting it. SIGTERM/SIGINT
  records an interrupted run and exits nonzero; wrappers retain their existing
  time, resource, credential, and host-lock limits.

The full-backfill maintenance chain invokes Go reconciliation directly.
The protected systemd wrapper in `deploy/reconciliation/run.sh` also invokes
`go-typesense-exporter --reconcile` directly in the exact deployed image, under
the existing host mutation lock. `crawler reconcile` remains a compatibility
entrypoint that execs Go before opening any Python pools. The retained Python
library supports offline parity checks and older cold rollback images.

Integration tests execute the repository's actual reconciliation state
migrations against isolated PostgreSQL schemas. They cover a lost import
acknowledgement, unchanged failed checkpoint, resumed repair, full 256-partition
proof, orphan/bootstrap deletion, durable readiness receipts, competing
owners, cancellation, and rejected concurrent partition advancement.

## Exact taxonomy verification

`go-typesense-exporter --verify-taxonomies` replaces the Python readiness
runtime; `crawler verify-typesense-taxonomies` execs it before opening Python
pools. Protected maintenance invokes Go directly. It is read-only and does
not acquire or move posting cursors.

- Reads location, occupation, seniority, technology, and company industry
  contracts from one PostgreSQL repeatable-read, read-only snapshot.
- Preserves localized display names, wildcard aliases, macro memberships,
  geographic ancestry, optional-field presence, and Python evidence hashes.
- Checks six live collection schemas and every authoritative document using
  searches of at most 250 documents. Dynamic posting counts stay excluded.
- Retains remote IDs and SHA-256 hashes, with at most 20 redacted mismatch
  details. Count drift, incomplete/repeating pagination, invalid UTF-8/JSON,
  oversized responses, duplicate authority, and unsafe IDs fail closed.
- Emits one JSON evidence record and returns nonzero for any mismatch or
  unverifiable state. SIGTERM/SIGINT cancels database/HTTP work and exits 130.

`testdata/generate_taxonomy_fixture.py --check` compares the embedded SQL/schema
contract and Go evidence fixtures to the retained Python implementation. It
runs only in tests. The Go PostgreSQL test executes all nine SQL queries and
proves snapshot isolation across a concurrent committed taxonomy change.
Deploy after Go reconciliation (#10072), then use the exact-revision
`verify-typesense-taxonomies` maintenance dispatch for production evidence.
Taxonomy publication and schema setup are included in this combined Go release;
CSV/local transaction sync remains Python.

## Collection schema setup

`go-typesense-exporter --setup-schemas` owns idempotent collection and alias
setup. Deployment invokes Go directly in the same credential-scoped,
provenance-labelled maintenance container while writers remain quiesced.
`crawler setup-typesense` and the developer wrapper exec the same binary.
Only Typesense credentials are required; setup opens no database connections.

The embedded seven-collection schema contract is checked against the retained
Python definitions in CI, including token separators and indexed symbols.
Existing alias targets are preserved. Missing fields are added; index drift
is repaired one existing field per PATCH. Type drift is reported without an
automatic type rebuild. Implicit `id` is never patched.

Synchronous schema requests retain the one-hour HTTP timeout. Each collection
repair has a two-hour deadline. Busy/ambiguous timeout responses trigger
schema-change observation (or bounded backoff when that endpoint is absent),
then a fresh schema read before any retry. Signals cancel requests and waits.
Optional allocator metrics retain before/after/delta evidence.

`--force` retains the existing explicit destructive operator operation: drop
the alias and its conventional `_v1` collection, then recreate. Deployment does
not pass it. Production proof is the ordinary successful setup phase of the
reviewed crawler deployment, followed by exact taxonomy verification. The
previous image/deployment script remains the cold rollback route.

## Post-commit taxonomy and company publication

`go-typesense-exporter --sync-taxonomies` owns the Typesense stage after the
Python CSV/local transaction commits. The parent waits for Go and propagates
failure; shutdown terminates and reaps the child. There is no Python runtime
fallback. CSV parsing/local writes and Redis board effects remain to migrate;
dead-letter lifecycle reporting and recovery use the Go commands below.

Go reads one static authority snapshot for all five collections, including
full localized company details. It preserves producer strings and unordered
alias semantics. Active counts use the existing Typesense facet filters.
The legacy company year field is set to zero for schema compatibility.
Local taxonomy count queries remain bootstrap fallbacks. This also
avoids the initial seniority/technology PostgreSQL posting scans during normal
operation: the final published values match the existing count-refresh stage.
A final Go count refresh and typeahead invalidation preserve freshness.

Imports have at most 1,000 documents. Company publication requires every
acknowledgement before an exact 250-document-page census. No company may be
pruned unless every authoritative ID is present; deletion is limited to both
50 documents and 1% of the remote set, followed by an exact second census.
Other collection import failures remain logged as in the existing producer;
authority/count-read failures and company convergence failures stop the stage.

Tests compare complete producer documents with the retained Python oracle,
exercise prune failures/budgets and pagination invariants, and run the Go
orchestrator against real PostgreSQL plus an HTTP Typesense fixture. That
fixture intentionally has no posting table, proving the normal count path
uses Typesense. Actual production output/resources remain to measure after
release through the supported crawler deployment procedure.

The pre-transaction name snapshot now runs with `--snapshot-taxonomy-names`.
Python passes it over stdin to `--sync-taxonomies --rename-input`; the JSON
handoff is bounded to 8 MiB and accepts only the three name-map kinds. Go
re-reads current names under the shared exporter cursor fence and streams
affected posting IDs in 1,000-row UUID keyset batches. Technology arrays retain
order and duplicates while omitting unknown/null/empty names. Posting updates
remain partial `update` operations: no CDC cursor or ownership is changed.
Existing per-document rejection semantics remain best-effort; ambiguous import
acknowledgements stop the rename stage and are reported without posting values.
The ordinary full sync then publishes the taxonomies and companies. A real
PostgreSQL fixture covers 1,001 affected postings, a retained unaffected row,
null technology IDs, fence ownership, and ambiguous-acknowledgement release.

## Dead-letter lifecycle inspection and recovery

`go-typesense-exporter --inspect-deadletters` reads both Redis dead-letter
lanes, joins monitor IDs to a read-only repeatable-read PostgreSQL snapshot,
and checks the current Redis board hashes. It emits the same complete JSON
report as `crawler deadletters inspect`, which now execs this command before
opening Python pools. Configuration uses `LOCAL_DATABASE_URL` and `REDIS_URL`;
no Typesense credential or exporter ownership flag is required.

The shared Python classifier adapter invokes the same Go process for worker
lifecycle gauges, post-commit config sync, and retry/prune preflight. It has a
50-second timeout and drains/reaps the child on cancellation. The Go operation
has a 45-second deadline and batches database/config reads at 1,000 IDs.
Descriptors are read with one ZRANGE per lane to avoid pagination skips during
concurrent reaping. The join is observational, not a cross-store transaction.

`go-typesense-exporter --deadletters inspect|retry|prune [--entry REF] [--apply]`
also owns explicit recovery. The operator CLI execs Go for all three actions.
No mutation occurs without an exact selector and `--apply`. Inspection remains
read-only and failures have no Python fallback. Legacy Python recovery code
is retained solely as an offline test oracle.

Applied recovery rechecks PostgreSQL authority under a shared row lock, then
performs one guarded Redis script: verify the exact descriptor score/config,
ensure a single current schedule, remove an eligible obsolete route, and
remove the selected parked descriptor. Existing first-time, recurring and
inflight deadlines remain unchanged. An obsolete inflight route or changed
config/authority fails before the transition. New schedules use Redis time
and the existing domain throttle policy. The embedded canonical enqueue Lua
and ATS domain policy are checked against their retained source in CI.

Redis transport retries are disabled: after a lost acknowledgement, inspect
again before selecting another operation. Noncanonical UUID descriptors are
reported with historical inspection semantics but rejected for recovery;
the legacy raw-ID lookup is insufficient retirement evidence for mutation.
`testdata/deadletter_fixture.json` is the retained Python oracle; regenerate
from `apps/crawler` with `PYTHONPATH=. python
go/typesense-exporter/testdata/generate_deadletter_fixture.py`.

## Registry board-disable check

`go-typesense-exporter --sync-registry` disables every enabled board whose URL
is absent from `boards.csv`; a board whose slug is realigned to a new CSV URL
stays enabled. Before a sync, both publication paths run
`go-typesense-exporter --sync-registry --check-board-disables` with the CSVs
the sync will apply:

- `sync-data` (`scripts/crawler-csv-sync-host.sh`) runs it with the active
  crawler image and the candidate CSVs mounted read-only, under the mutation
  lock, before it writes the publication journal.
- The crawler deploy (`apps/crawler/deploy.sh`) pulls the new image, extracts
  and verifies its CSV tree as the forward data snapshot, and runs the image
  with that snapshot mounted read-only at `/app/data`, before it arms rollback,
  recovers or bootstraps CSV data, opens the maintenance window, stops writers
  or migrates. A refused or failed check removes the snapshot on exit.

The container of the `sync-data` check gets the database URL and its role, and
no other setting of the release.

The check opens a read-only session (`default_transaction_read_only=on`) and
counts, in one read-only repeatable-read transaction, the enabled boards the
sync would disable. It runs no DDL and writes nothing. It logs
`sync.registry.board_disable_check` with `enabled_boards`, `board_disables`,
`limit`, `allowance` and `refused`, and exits with status 65 when the count is
above the limit: max(25, 1% of enabled boards), or the operator allowance if
that is higher.

Flags, accepted only with `--check-board-disables`:
`--allow-board-disables N` raises the limit to N for this run;
`--refusal-dispatch COMMAND` names the command that reruns the publication.
A binary without the check rejects the flag with a usage error, so a caller
fails closed. The sync's `sync.registry.local_committed` event reports the
rows the disable statement changed as `boards_disabled`.

### When a sync is refused

A refusal means the publication stopped before any registry, Redis or
Typesense write: `sync-data` wrote no journal and discarded its candidate
generation; the deploy armed, stopped and migrated nothing. The error names
the count, the limit, up to ten affected board URLs and the exact dispatch
that applies the change anyway. Check the listed boards first; if the removal
is intended, run the named dispatch.

For a CSV-only push (the `sync-data` publication):

```bash
gh workflow run sync-data.yml -R colophon-group/jobseek -f revision=<sha> -f allow_board_disables=<count>
```

For a push that changes the crawler runtime, the deploy applies the CSVs:

```bash
gh workflow run deploy-crawler-browser.yml -R colophon-group/jobseek --ref main -f allow_board_disables=<count>
```

A refused deploy also holds later CSV syncs. `sync-data` publishes only when the
committed release has the crawler runtime contract of the revision it syncs. If
the refused push changed that contract, every later `sync-data` run waits up to
50 minutes and fails with `compatible crawler deployment did not commit before
timeout`. Nothing retries those runs; a completed deploy of current `main`
applies the CSVs they carried.

The allowance is a ceiling for that run: the sync proceeds when it would
disable at most that many boards. Deploy rollbacks and publication recovery
re-apply an earlier generation and do not run the check.

## Expired-lease recovery loop

`go-typesense-exporter --reap-leases` is the worker's supervised Go recovery
process. Go owns the interval, both simple/browser sweeps, depth reads, and
dead-letter lifecycle join. Python's worker host only forwards config, exports
the existing metrics from Go's NDJSON events, and terminates/reaps the process
on shutdown. An unexpected child exit fails the existing pipeline supervisor;
there is no Python recovery fallback.

The loop waits `REAPER_INTERVAL_SECONDS` (default 30, minimum 1) before each
tick, retaining the existing one-loop-per-worker, both-lanes-per-tick behavior.
`REAPER_BATCH_SIZE` defaults to 200 and `REAPER_MAX_STRIKES` to 5. Each sweep
uses Redis time and the canonical `reap_expired.lua`, checked byte-for-byte
against its retained source. Publisher throttle/ready tiers, existing scores,
repair deadlines, strike limits, missing-config behavior and B0 ownership
quarantine are preserved. Failed lane sweeps and failed lifecycle observation
are reported independently; a database outage cannot prevent later recovery
ticks. Redis mutations are not automatically replayed on transport errors.

Credentials are the existing worker `REDIS_URL` and `LOCAL_DATABASE_URL`.
No Typesense access or additional service port is required. Read-only lifecycle
work uses one database connection; per-operation deadlines and signal handling
bound shutdown. This is a scheduler-stage port, not the final Go worker runtime
or a claim of whole-lane resource improvement.

### Committed board queue publication

`go-typesense-exporter --sync-board-queues` reads a bounded JSON document from
stdin containing `schedules` and `orphans`. The CSV sync invokes it only after
the authoritative local PostgreSQL transaction commits. Go publishes board
hashes, delay keys and queue entries with the canonical enqueue/removal Lua
scripts, using the existing ordered nontransactional pipelines of at most
1,000 boards. The input is fully decoded before Redis writes. A failed or
ambiguous batch aborts the sync without automatic transport retries; a later
operator/deployment sync can reconcile from local authority again.

The command needs `REDIS_URL` and the existing throttle-delay settings, not
Typesense or database credentials. It has a five-minute process budget and
honors SIGTERM. Python currently transports the committed effects and reaps
its child on shutdown; CSV parsing and the local transaction remain Python.
The retained Python queue publisher is an offline oracle, not a fallback.

### Deployment provider identity repairs

`go-typesense-exporter --repair-nw-provider-cutover` reapplies the exact
revision-0021 idempotent SQL after registry sync. The forward deploy also uses
`--repair-umantis-identity-cutover`: it validates the revision-0022 durable
receipts before repairing existing Redis scrape hashes in atomic 500-row
batches, then verifies every batch again. `--park-monitors` additionally parks
the exact historical Umantis monitors while preserving canonical scrape work.
The caller keeps every crawler writer quiesced throughout these commands.

The installed executable embeds the original SQL, queries and Lua; offline
tests compare every asset with the retained Python source. One PostgreSQL
connection preserves the existing role attribution, 30-second statement and
60-second idle-transaction guards. Errors expose fixed categories; Redis
transport failures are not automatically retried. Later batch failure leaves
earlier validated batches complete, and an exact retry safely resumes.

These commands use the existing `LOCAL_DATABASE_URL`, `CRAWLER_DB_ROLE` and,
for Umantis, `REDIS_URL`. They require no Typesense or upstream credentials.
Forward deployment calls Go directly. Historical rollback generations keep
their original Python `--park-monitors` invocation until those prior-image
rollback targets expire; that remaining boundary still prevents final Python
runtime retirement.
