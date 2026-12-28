COMMIT;

-- split-statement

DROP INDEX CONCURRENTLY IF EXISTS idx_jp_seniority_active_content;

-- split-statement

BEGIN;

-- split-statement

UPDATE alembic_version SET version_num='0009' WHERE alembic_version.version_num = '0008';
