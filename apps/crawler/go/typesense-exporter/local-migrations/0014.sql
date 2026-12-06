COMMIT;

-- split-statement

DROP INDEX CONCURRENTLY IF EXISTS idx_jp_active_first_seen;

-- split-statement

CREATE INDEX CONCURRENTLY idx_jp_active_first_seen ON job_posting (first_seen_at DESC, id) WHERE is_active;

-- split-statement

BEGIN;

-- split-statement

UPDATE alembic_version SET version_num='0014' WHERE alembic_version.version_num = '0013';
