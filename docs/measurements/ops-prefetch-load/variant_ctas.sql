-- Variant C, measured and not taken: prefetch_ops_staging by CREATE TABLE AS into a fresh
-- table under the name _ops_staging_next (bulk-write ring), then NOT NULLs, indexes and the
-- ANALYZE. Replaces the installed function; reinstall hivemind to undo.
CREATE OR REPLACE FUNCTION hivemind_app.prefetch_ops_staging(_first_block INT, _last_block INT) RETURNS INT AS $function$
DECLARE _loaded_last INT := LEAST(_last_block, hive.app_get_irreversible_block());
BEGIN
    IF _loaded_last < _first_block THEN TRUNCATE hivemind_app._ops_staging_next; RETURN NULL; END IF;
    DROP TABLE hivemind_app._ops_staging_next;
    CREATE UNLOGGED TABLE hivemind_app._ops_staging_next (id, block_num, block_date, op_type_id, val)
        WITH (autovacuum_enabled = false) AS
    WITH block_dates AS (
        SELECT hb.num, hb.created_at,
               COALESCE(lag(hb.created_at) OVER (ORDER BY hb.num), hb.created_at) AS prev_date
        FROM hafd.blocks hb
        WHERE hb.num BETWEEN (_first_block - 1) AND _loaded_last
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
    WHERE hafd.operation_id_to_block_num(ho.id) BETWEEN _first_block AND _loaded_last
      AND ho.op_type_id IN (0,1,9,10,14,17,18,19,23,30,41,43,51,53,61,72,73)
      AND (ho.op_type_id != 18
        OR ho.custom_json_type_id IN (
            SELECT cjt.id FROM hafd.custom_json_types cjt
            WHERE cjt.custom_json_id IN ('follow', 'reblog', 'community', 'notify')
        ))
    ORDER BY ho.id;
    ALTER TABLE hivemind_app._ops_staging_next ALTER id SET NOT NULL, ALTER block_num SET NOT NULL,
        ALTER block_date SET NOT NULL, ALTER op_type_id SET NOT NULL;
    CREATE INDEX _ops_staging_next_op_type_id_idx ON hivemind_app._ops_staging_next (op_type_id);
    CREATE INDEX _ops_staging_next_block_num_id_idx ON hivemind_app._ops_staging_next (block_num, id);
    ANALYZE hivemind_app._ops_staging_next (op_type_id, block_num);
    RETURN _loaded_last;
END $function$ LANGUAGE plpgsql VOLATILE;
