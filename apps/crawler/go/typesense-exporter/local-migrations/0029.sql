COMMIT;

-- split-statement

DROP INDEX CONCURRENTLY IF EXISTS idx_desc_r2_claim_reaper;

-- split-statement

CREATE INDEX CONCURRENTLY idx_desc_r2_claim_reaper ON descriptions (updated_at, posting_id, locale) WHERE r2_uploaded IS NULL;

-- split-statement

BEGIN;

-- split-statement

UPDATE alembic_version SET version_num='0029' WHERE alembic_version.version_num = '0028';
