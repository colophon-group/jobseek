COMMIT;

-- split-statement

DROP INDEX CONCURRENTLY IF EXISTS public.idx_jp_board_id_cursor;

-- split-statement

CREATE INDEX CONCURRENTLY idx_jp_board_id_cursor ON public.job_posting (board_id, id);

-- split-statement

BEGIN;

-- split-statement

UPDATE alembic_version SET version_num='0039' WHERE alembic_version.version_num = '0038';
