COMMIT;

-- split-statement

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_jp_company_active ON job_posting (company_id) WHERE is_active;

-- split-statement

BEGIN;

-- split-statement

UPDATE alembic_version SET version_num='0005' WHERE alembic_version.version_num = '0004';
