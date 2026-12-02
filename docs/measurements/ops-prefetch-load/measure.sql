-- One prefetch_ops_staging(:first, :last) as massive sync runs it (role hivemind, work_mem
-- raised transaction-locally to 256MB), after a warm-up load of 1..1000, then a first
-- read of the batch after commit. Prints its pg_stat_statements counters (nested
-- statements included), pg_stat_io's relation writes/extends by context, the table's
-- shape and its pages resident in shared_buffers. Needs pg_stat_statements preloaded
-- and the pg_buffercache extension; run as a superuser.
--   psql -X -v first=1001 -v last=2000 -f measure.sql postgresql://haf_admin@<host>/haf_block_log
\set QUIET on
\pset pager off
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
CREATE EXTENSION IF NOT EXISTS pg_buffercache;
SET pg_stat_statements.track = 'all';
SET ROLE hivemind;
BEGIN; SELECT set_config('work_mem', '256MB', true) \g /dev/null
SELECT hivemind_app.prefetch_ops_staging(1, 1000) \g /dev/null
COMMIT;
RESET ROLE;
SELECT pg_stat_statements_reset() \g /dev/null
SELECT pg_stat_force_next_flush() \g /dev/null
CREATE TEMP TABLE io0 AS
SELECT context, sum(coalesce(writes, 0)) w, sum(coalesce(extends, 0)) e FROM pg_stat_io WHERE object = 'relation' GROUP BY context;
SET ROLE hivemind;
BEGIN; SELECT set_config('work_mem', '256MB', true) \g /dev/null
SELECT hivemind_app.prefetch_ops_staging(:first, :last) \g /dev/null
COMMIT;
SELECT count(*) FROM hivemind_app._ops_staging_next \g /dev/null
RESET ROLE;
SELECT pg_stat_force_next_flush() \g /dev/null
SELECT shared_blks_hit hit, shared_blks_read rd, shared_blks_dirtied dirtied, shared_blks_written written,
       temp_blks_written tmpw, round(total_exec_time::numeric, 1) ms, left(regexp_replace(query, '\s+', ' ', 'g'), 60) q
FROM pg_stat_statements
WHERE toplevel AND query ~ 'prefetch_ops_staging|count\(\*\) FROM hivemind_app._ops_staging_next';
SELECT i.context, sum(coalesce(writes, 0)) - max(io0.w) writes, sum(coalesce(extends, 0)) - max(io0.e) extends
FROM pg_stat_io i JOIN io0 USING (context)
WHERE object = 'relation' AND i.context IN ('normal', 'bulkwrite') GROUP BY i.context ORDER BY 1;
SELECT count(*) rows_, pg_relation_size('hivemind_app._ops_staging_next') / 8192 heap_pages,
       (SELECT count(*) FROM (SELECT id, lag(id) OVER (ORDER BY ctid) p FROM hivemind_app._ops_staging_next) s WHERE id < p) out_of_order,
       (SELECT count(*) FROM pg_buffercache b WHERE b.relfilenode = pg_relation_filenode('hivemind_app._ops_staging_next')) heap_resident
FROM hivemind_app._ops_staging_next;
