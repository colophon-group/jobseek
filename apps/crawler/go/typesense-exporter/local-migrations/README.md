# Crawler Postgres migrations

`go-typesense-exporter --migrate-local` applies these files to the crawler
Postgres in order. The deploy runs it on every release. The files are embedded
in the binary; nothing else generates or checks them.

## Layout

- `NNNN.sql`: one revision, numbered from `0001` without gaps.
- `manifest.json`: the ordered revisions, the SHA-256 of each file, and the
  parameters of the two special revisions (`0004` chunked repair, `0027`
  conditional concurrent index).
- `phantom-chunks.sql`: the repair query that revision `0004` runs in chunks.

The ledger is `public.alembic_version`, one row holding the ID of the last
applied revision. A run starts after that revision. The binary refuses to run
when the manifest, a file digest, the numbering, or a ledger stamp is wrong.

## File format

Statements are separated by a line that is exactly `-- split-statement`. Each
statement is sent to Postgres as one `Exec`, so function bodies and `DO`
blocks need no extra quoting. A run opens one transaction and keeps it open
across revisions. It commits at a `COMMIT;` statement, before the
chunked repair of `0004` and the concurrent index of `0027`, and at the end of
the run. SQL that cannot run in a transaction,
such as `CREATE INDEX CONCURRENTLY`, goes between a `COMMIT;` statement and a
`BEGIN;` statement; it runs in autocommit, and the next statement opens a new
transaction. A failure rolls back to the last commit, so the ledger keeps the
last committed revision.

The last statement of each revision stamps the ledger and must read exactly:

```sql
UPDATE alembic_version SET version_num='NNNN' WHERE alembic_version.version_num = 'PPPP';
```

where `NNNN` is the revision and `PPPP` the one before it.

## Adding a revision

1. Write `NNNN.sql` with the next number, ending with the ledger stamp.
2. Append an entry to `manifest.json`: `id`, `file`, `special` as `""`, and
   `sha256` from `shasum -a 256 NNNN.sql`. Set `head` to the new ID.
3. Run `go test -run TestLocalMigration .` in `typesense-exporter`. For the
   Postgres-backed tests (`TestRealLocalMigration`), also set
   `JOBSEEK_ORDINARY_QUEUE_TEST_DATABASE_URL` to an administrator connection on
   host `localhost` or `127.0.0.1` whose database name ends in
   `_ordinary_worker_test`. The tests create and drop their own databases
   beside it.

Never edit, remove or renumber a revision that has been on `main`: databases
record only its ID, so a changed file would not run again. On pull requests,
CI runs `TestLocalMigrationChainKeepsBaseRevisions` against the base branch's
copy of this directory and fails if any of its revisions differ.
`TestLocalMigrationChainKeepsRecordedIdentities` also pins the executed SQL
of revisions `0001` to `0042`.
