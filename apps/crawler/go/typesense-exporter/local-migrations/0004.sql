-- Running <lambda> 0003 -> 0004

-- split-statement

UPDATE alembic_version SET version_num='0004' WHERE alembic_version.version_num = '0003';
