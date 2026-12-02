-- Variant D, measured and not taken: the batch read out with COPY ... TO STDOUT into a
-- file (standing in for the client's buffer), then, in one transaction, TRUNCATE, the
-- indexes dropped, COPY ... FROM ... (FREEZE), the indexes built and the ANALYZE. Run as a
-- superuser on the database server (COPY FROM a server file), after a warm-up load:
--   psql -X -v first=1001 -v last=2000 -f variant_copy_freeze.sql postgresql://haf_admin@<host>/haf_block_log
\set QUIET on
\pset pager off
SET pg_stat_statements.track = 'all';
SELECT pg_stat_statements_reset() \g /dev/null
BEGIN;
SELECT set_config('work_mem', '256MB', true) \g /dev/null
COPY (
    WITH block_dates AS (
        SELECT hb.num, hb.created_at,
               COALESCE(lag(hb.created_at) OVER (ORDER BY hb.num), hb.created_at) AS prev_date
        FROM hafd.blocks hb
        WHERE hb.num BETWEEN (:first - 1) AND :last
    )
    SELECT ho.id, hafd.operation_id_to_block_num(ho.id),
           CASE WHEN ho.op_type_id >= 50
               THEN bd.created_at
               ELSE bd.prev_date
           END AS block_date,
           ho.op_type_id, ho.body_value
    FROM hafd.operations ho
    JOIN hafd.operation_types ot ON ot.id = ho.op_type_id
    JOIN block_dates bd ON bd.num = hafd.operation_id_to_block_num(ho.id)
    WHERE hafd.operation_id_to_block_num(ho.id) BETWEEN :first AND :last
      AND ho.op_type_id IN (0,1,9,10,14,17,18,19,23,30,41,43,51,53,61,72,73)
      AND (ho.op_type_id != 18
        OR ho.custom_json_type_id IN (
            SELECT cjt.id FROM hafd.custom_json_types cjt
            WHERE cjt.custom_json_id IN ('follow', 'reblog', 'community', 'notify')
        ))
    ORDER BY ho.id
) TO STDOUT \g /tmp/ops.copy
TRUNCATE hivemind_app._ops_staging_next;
DROP INDEX hivemind_app._ops_staging_next_op_type_id_idx;
DROP INDEX hivemind_app._ops_staging_next_block_num_id_idx;
COPY hivemind_app._ops_staging_next FROM '/tmp/ops.copy' WITH (FREEZE);
CREATE INDEX _ops_staging_next_op_type_id_idx ON hivemind_app._ops_staging_next (op_type_id);
CREATE INDEX _ops_staging_next_block_num_id_idx ON hivemind_app._ops_staging_next (block_num, id);
ANALYZE hivemind_app._ops_staging_next (op_type_id, block_num);
COMMIT;
SELECT count(*) FROM hivemind_app._ops_staging_next \g /dev/null
SELECT pg_stat_force_next_flush() \g /dev/null
SELECT sum(shared_blks_hit) hit, sum(shared_blks_read) rd, sum(shared_blks_dirtied) dirtied, sum(shared_blks_written) written,
       sum(temp_blks_written) tmpw, round(sum(total_exec_time)::numeric, 1) ms
FROM pg_stat_statements WHERE toplevel AND query ~ '^(COPY|TRUNCATE|DROP INDEX|CREATE INDEX|ANALYZE)';
SELECT shared_blks_hit hit, shared_blks_read rd, shared_blks_dirtied dirtied FROM pg_stat_statements
WHERE toplevel AND query ~ 'count\(\*\) FROM hivemind_app._ops_staging_next';
