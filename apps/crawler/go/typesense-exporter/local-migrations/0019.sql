COMMIT;

-- split-statement

DROP INDEX CONCURRENTLY IF EXISTS idx_jp_board_active_last_seen;

-- split-statement

CREATE INDEX CONCURRENTLY idx_jp_board_active_last_seen ON job_posting (board_id, last_seen_at) WHERE is_active;

-- split-statement

BEGIN;

-- split-statement

UPDATE alembic_version SET version_num='0019' WHERE alembic_version.version_num = '0018';
