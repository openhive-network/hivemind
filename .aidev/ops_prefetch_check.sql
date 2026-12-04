-- On the installed hivemind, checks inside one transaction that is rolled back that the
-- prefetch of a massive batch's operations (hivemind_app.prefetch_ops_staging, run by the
-- hivemind role before HAF hands the range out)
--   - reads no block past HAF's consistent block, even when asked for more;
--   - builds the indexes of _ops_staging_next after loading its rows, as _ops_staging's,
--     and leaves the rows in id order with the statistics of an INSERT and ANALYZE;
--   - loads into _ops_staging, through load_ops_staging_from_prefetch, the rows
--     load_ops_staging loads from the context's views once HAF has handed the range out,
--     for a range shorter than the one prefetched too;
--   - leaves the same rows in _ops_staging, in the same order, through
--     take_prefetched_ops_staging (the handoff tables' rename), with both tables keeping
--     their indexes, and refuses it without the handoff tables;
--   - with HAF's shared operation stage (haf#561, here a stub of
--     hive.app_attach_staged_operations and hive.operation_stage_op_types with their
--     contract), stages the same rows from the stage without reading hafd.operations when
--     the stage covers the range, and reads hafd.operations, as without the stage, when it
--     covers only part of the range or leaves out an operation type hivemind stages. The
--     part before it runs on the test stack's HAF, without the stage (or, on a HAF with
--     haf#561, with no chunk staged);
--   - reports the source it read (prefetch_ops_staging_with_source), and why the stage was
--     not read, as the stage's chunk registry (here a stub of hafd.operation_stage_chunks)
--     shows it: a chunk past HAF's consistent block, a registry row that does not vouch for
--     its chunk, a vouched chunk the attach did not take, or a type the stage leaves out;
--     and a failure of that diagnosis as miss_unknown, the prefetch's rows unchanged.
-- Needs an empty HAF (no blocks), as .aidev/test-stack.compose.yml starts it.
--   psql -X -v ON_ERROR_STOP=1 -f .aidev/ops_prefetch_check.sql
\set QUIET on
BEGIN;
SET LOCAL statement_timeout = '120s';

DO $$
BEGIN
    ASSERT NOT EXISTS ( SELECT 1 FROM hafd.blocks ), 'the check needs a HAF database without blocks';
END
$$;

SELECT hive.disable_fk_of_irreversible();

INSERT INTO hafd.blocks
SELECT b, ( '\xBADD' || lpad( b::TEXT, 2, '0' ) )::bytea, '\xCAFE20', '2016-06-22 19:10:25'::timestamp + b * INTERVAL '3 seconds',
       5, '\x4007', E'[]', '\x2157', 'STM65w', 1000, 1000, 1000000, 1000, 1000, 1000, 2000, 2000
FROM generate_series( 1, 30 ) AS b;

-- a HAF hived has not started on yet has no operation types
INSERT INTO hafd.operation_types ( id, name, is_virtual ) VALUES
    ( 0, 'hive::protocol::vote_operation', FALSE ),
    ( 2, 'hive::protocol::transfer_operation', FALSE ),
    ( 18, 'hive::protocol::custom_json_operation', FALSE ),
    ( 51, 'hive::protocol::author_reward_operation', TRUE )
ON CONFLICT DO NOTHING;

INSERT INTO hafd.custom_json_types ( custom_json_id ) VALUES ( 'follow' ), ( 'prefetch-check' ) ON CONFLICT DO NOTHING;

-- per block: a vote, a transfer (not staged), a follow custom_json, a custom_json of an id
-- hivemind ignores (not staged) and a virtual op (staged with its own block's date)
INSERT INTO hafd.operations ( id, trx_in_block, op_type_id, op_pos, body_value, custom_json_type_id )
SELECT hafd.operation_id( b, o.pos ), o.trx, o.op_type_id, o.pos,
       jsonb_build_object( 'block', b, 'pos', o.pos ),
       ( SELECT id FROM hafd.custom_json_types WHERE custom_json_id = o.custom_json_id )
FROM generate_series( 1, 30 ) AS b
CROSS JOIN ( VALUES ( 0, 0, 0, NULL ), ( 1, 0, 2, NULL ), ( 2, 0, 18, 'follow' ), ( 3, 0, 18, 'prefetch-check' ), ( 4, -1, 51, NULL ) )
    AS o ( pos, trx, op_type_id, custom_json_id );

-- HAF has dumped blocks 1..30, 25 of them consistent; hivemind_app was handed 11..20
UPDATE hafd.hive_state SET consistent_block = 25;
UPDATE hafd.contexts SET current_block_num = 20, irreversible_block = 25 WHERE name = 'hivemind_app';

SET LOCAL ROLE hivemind;

SELECT hivemind_app.load_ops_staging( 11, 20 );
CREATE TEMP TABLE loaded AS SELECT * FROM hivemind_app._ops_staging;

DO $$
DECLARE
    __loaded_last INT;
    __range INT[];
    __indexes OID[];
BEGIN
    ASSERT ( SELECT count(*) FROM loaded ) = 30,
        format( 'load_ops_staging(11, 20) staged %s operations, expected 30', ( SELECT count(*) FROM loaded ) );
    ASSERT ( SELECT block_date FROM loaded WHERE block_num = 11 AND op_type_id = 0 ) = '2016-06-22 19:10:25'::timestamp + 10 * INTERVAL '3 seconds',
        'load_ops_staging did not date a block''s vote with the previous block''s time';

    __indexes := ARRAY( SELECT i.indexrelid FROM pg_index i WHERE i.indrelid = 'hivemind_app._ops_staging_next'::regclass );
    __loaded_last := hivemind_app.prefetch_ops_staging( 11, 40 );
    ASSERT __loaded_last = 25, format( 'prefetch_ops_staging(11, 40) loaded up to block %s, expected the consistent block 25', __loaded_last );
    ASSERT ( SELECT max( block_num ) FROM hivemind_app._ops_staging_next ) = 25,
        format( 'the prefetch staged block %s, past the consistent block 25', ( SELECT max( block_num ) FROM hivemind_app._ops_staging_next ) );

    -- the prefetch builds _ops_staging_next's indexes after its rows, as _ops_staging's,
    -- and leaves the order and statistics of the rows inserted in id order and analyzed
    ASSERT NOT EXISTS ( SELECT 1 FROM pg_index i WHERE i.indrelid = 'hivemind_app._ops_staging_next'::regclass
                        AND i.indexrelid IN ( SELECT unnest( __indexes ) ) ),
        'the prefetch loaded _ops_staging_next with its indexes in place';
    ASSERT ( SELECT array_agg( replace( pg_get_indexdef( i.indexrelid ), '_ops_staging_next', '_ops_staging' ) ORDER BY 1 )
             FROM pg_index i WHERE i.indrelid = 'hivemind_app._ops_staging_next'::regclass )
         = ( SELECT array_agg( pg_get_indexdef( i.indexrelid ) ORDER BY 1 )
             FROM pg_index i WHERE i.indrelid = 'hivemind_app._ops_staging'::regclass ),
        format( 'the prefetch left _ops_staging_next with the indexes %s',
                ( SELECT array_agg( pg_get_indexdef( i.indexrelid ) ) FROM pg_index i WHERE i.indrelid = 'hivemind_app._ops_staging_next'::regclass ) );
    ASSERT ( SELECT array_agg( id ORDER BY ctid ) = array_agg( id ORDER BY id ) FROM hivemind_app._ops_staging_next ),
        'the prefetch did not stage the operations in id order';
    CREATE TEMP TABLE inserted ( LIKE hivemind_app._ops_staging );
    INSERT INTO inserted SELECT * FROM hivemind_app._ops_staging_next ORDER BY id;
    ANALYZE inserted ( op_type_id, block_num );
    ASSERT ( SELECT reltuples FROM pg_class WHERE oid = 'hivemind_app._ops_staging_next'::regclass )
         = ( SELECT reltuples FROM pg_class WHERE oid = 'inserted'::regclass )
       AND ( SELECT array_agg( ( s.attname, s.null_frac, s.n_distinct, s.most_common_vals::TEXT, s.most_common_freqs, s.histogram_bounds::TEXT, s.correlation )::TEXT ORDER BY s.attname )
             FROM pg_stats s WHERE s.schemaname = 'hivemind_app' AND s.tablename = '_ops_staging_next' )
         = ( SELECT array_agg( ( s.attname, s.null_frac, s.n_distinct, s.most_common_vals::TEXT, s.most_common_freqs, s.histogram_bounds::TEXT, s.correlation )::TEXT ORDER BY s.attname )
             FROM pg_stats s WHERE s.schemaname = pg_my_temp_schema()::regnamespace::TEXT AND s.tablename = 'inserted' ),
        'the prefetch left _ops_staging_next with other statistics than its rows inserted in id order and analyzed';

    PERFORM hivemind_app.load_ops_staging_from_prefetch( 11, 20 );
    ASSERT NOT EXISTS ( SELECT * FROM hivemind_app._ops_staging EXCEPT ALL SELECT * FROM loaded )
       AND NOT EXISTS ( SELECT * FROM loaded EXCEPT ALL SELECT * FROM hivemind_app._ops_staging ),
        'the prefetched operations of 11..20 differ from what load_ops_staging(11, 20) stages';

    -- HAF hands out a shorter range than the one prefetched, as at a stage change
    PERFORM hivemind_app.load_ops_staging( 11, 15 );
    CREATE TEMP TABLE loaded_short AS SELECT * FROM hivemind_app._ops_staging;
    PERFORM hivemind_app.load_ops_staging_from_prefetch( 11, 15 );
    ASSERT ( SELECT count(*) FROM loaded_short ) = 15
       AND NOT EXISTS ( SELECT * FROM hivemind_app._ops_staging EXCEPT ALL SELECT * FROM loaded_short )
       AND NOT EXISTS ( SELECT * FROM loaded_short EXCEPT ALL SELECT * FROM hivemind_app._ops_staging ),
        'the prefetched operations of 11..15 differ from what load_ops_staging(11, 15) stages';

    -- the rename, with the handoff tables of pipelined massive sync
    BEGIN
        PERFORM hivemind_app.take_prefetched_ops_staging( 11, 20 );
        ASSERT FALSE, 'take_prefetched_ops_staging ran without the handoff tables';
    EXCEPTION WHEN raise_exception THEN
        NULL;
    END;
    PERFORM hivemind_app.set_stage_b_handoff( TRUE );
    FOREACH __range SLICE 1 IN ARRAY ARRAY[ [ 11, 20 ], [ 11, 15 ] ] LOOP
        PERFORM hivemind_app.load_ops_staging( __range[1], __range[2] );
        DROP TABLE IF EXISTS loaded_range;
        CREATE TEMP TABLE loaded_range AS SELECT * FROM hivemind_app._ops_staging;
        PERFORM hivemind_app.prefetch_ops_staging( 11, 40 );
        PERFORM hivemind_app.take_prefetched_ops_staging( __range[1], __range[2] );
        ASSERT ( SELECT array_agg( id ORDER BY ctid ) FROM hivemind_app._ops_staging )
             = ( SELECT array_agg( id ORDER BY id ) FROM loaded_range )
           AND NOT EXISTS ( SELECT * FROM hivemind_app._ops_staging EXCEPT ALL SELECT * FROM loaded_range )
           AND NOT EXISTS ( SELECT * FROM loaded_range EXCEPT ALL SELECT * FROM hivemind_app._ops_staging ),
            format( 'the operations take_prefetched_ops_staging(%s, %s) took differ from what load_ops_staging stages', __range[1], __range[2] );
        ASSERT ( SELECT count(*) FROM pg_index i WHERE i.indrelid = 'hivemind_app._ops_staging'::regclass ) = 2
           AND ( SELECT count(*) FROM pg_index i WHERE i.indrelid = 'hivemind_app._ops_staging_next'::regclass ) = 2
           AND to_regclass( 'hivemind_app._ops_staging_op_type_id_idx' ) IN
               ( SELECT i.indexrelid FROM pg_index i WHERE i.indrelid = 'hivemind_app._ops_staging'::regclass )
           AND to_regclass( 'hivemind_app._ops_staging_next_block_num_id_idx' ) IN
               ( SELECT i.indexrelid FROM pg_index i WHERE i.indrelid = 'hivemind_app._ops_staging_next'::regclass ),
            'take_prefetched_ops_staging left an index behind or under the other table''s name';
    END LOOP;

    __loaded_last := hivemind_app.prefetch_ops_staging( 26, 30 );
    ASSERT __loaded_last IS NULL, format( 'prefetch_ops_staging(26, 30) loaded up to block %s past the consistent block 25', __loaded_last );
    ASSERT NOT EXISTS ( SELECT 1 FROM hivemind_app._ops_staging_next ), 'a prefetch past the consistent block left rows staged';
END
$$;

CREATE TEMP TABLE prefetched_from_haf AS SELECT * FROM hivemind_app._ops_staging_next WHERE FALSE;
DO $$
DECLARE
    __prefetch RECORD;
BEGIN
    SELECT * INTO __prefetch FROM hivemind_app.prefetch_ops_staging_with_source( 11, 40 );
    ASSERT __prefetch.loaded_last = 25 AND __prefetch.source = 'operations' AND __prefetch.reason IS NOT NULL
       AND __prefetch.rows_loaded = ( SELECT count(*) FROM hivemind_app._ops_staging_next ),
        format( 'the prefetch of 11..40 without a staged chunk reported %s', __prefetch );
    INSERT INTO prefetched_from_haf SELECT * FROM hivemind_app._ops_staging_next;
    -- (FALSE without haf#561; on a HAF with it, the context joins its stage)
    PERFORM hivemind_app.join_operation_stage( 11 );
END
$$;

RESET ROLE;

-- The stage, as haf#561 stages it: the operations of the staged types, with their block's
-- number and time, of blocks 11..20 only
CREATE TABLE hafd.ops_check_stage AS
SELECT o.id, b.num AS block_num, o.trx_in_block, o.op_pos, o.op_type_id, o.custom_json_type_id, o.body_value, b.created_at
FROM hafd.blocks b
JOIN hafd.operations o ON hafd.operation_id_to_block_num( o.id ) = b.num
WHERE b.num BETWEEN 11 AND 20
ORDER BY o.id;
-- the types haf#561 stages: all but rare virtual ones
CREATE TABLE hafd.ops_check_stage_types AS SELECT generate_series( 0, 100 )::SMALLINT AS id;
CREATE TABLE hafd.ops_check_attach_calls ( context TEXT, first_block INT, last_block INT );
GRANT SELECT ON hafd.ops_check_stage, hafd.ops_check_stage_types TO hivemind;
GRANT SELECT, INSERT, DELETE ON hafd.ops_check_attach_calls TO hivemind;
GRANT DELETE ON hafd.ops_check_stage_types TO hivemind;

CREATE OR REPLACE FUNCTION hive.operation_stage_op_types()
    RETURNS SMALLINT[]
    LANGUAGE sql
    STABLE
AS $BODY$
    SELECT COALESCE( array_agg( t.id ORDER BY t.id ), '{}' ) FROM hafd.ops_check_stage_types t
$BODY$;

-- haf#561's contract: a temporary view over the staged operations of the range, or NULL
-- when a chunk of it is not staged
CREATE OR REPLACE FUNCTION hive.app_attach_staged_operations( _context hafd.context_name, _first_block INTEGER, _last_block INTEGER )
    RETURNS REGCLASS
    LANGUAGE plpgsql
    VOLATILE
AS $BODY$
DECLARE
    __view TEXT := 'staged_operations_' || _context;
BEGIN
    INSERT INTO hafd.ops_check_attach_calls VALUES ( _context, _first_block, _last_block );
    IF _first_block < 11 OR _last_block > 20 THEN
        RETURN NULL;
    END IF;
    EXECUTE format( 'CREATE OR REPLACE TEMPORARY VIEW %I AS SELECT * FROM hafd.ops_check_stage WHERE block_num BETWEEN %s AND %s',
                    __view, _first_block, _last_block );
    RETURN format( 'pg_temp.%I', __view )::REGCLASS;
END;
$BODY$;
GRANT EXECUTE ON FUNCTION hive.operation_stage_op_types(), hive.app_attach_staged_operations( hafd.context_name, INTEGER, INTEGER ) TO hivemind;

-- haf#561's registry of staged chunks, of 10,000 blocks each; empty
CREATE UNLOGGED TABLE IF NOT EXISTS hafd.operation_stage_chunks (
    first_block INTEGER NOT NULL PRIMARY KEY,
    last_block INTEGER NOT NULL,
    chunk_table TEXT NOT NULL,
    row_count BIGINT NOT NULL,
    bytes BIGINT NOT NULL,
    filenode OID NOT NULL,
    loaded_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now()
);
GRANT SELECT, INSERT, UPDATE ON hafd.operation_stage_chunks TO hivemind;
CREATE OR REPLACE FUNCTION hive.operation_stage_chunk_of( _block_num INTEGER )
    RETURNS INTEGER
    LANGUAGE sql
    IMMUTABLE
AS $BODY$
    SELECT ( GREATEST( _block_num - 1, 0 ) / 10000 ) * 10000 + 1
$BODY$;
GRANT EXECUTE ON FUNCTION hive.operation_stage_chunk_of( INTEGER ) TO hivemind;

SET LOCAL ROLE hivemind;

CREATE FUNCTION pg_temp.operations_scans() RETURNS BIGINT LANGUAGE sql VOLATILE AS $BODY$
    SELECT COALESCE( sum( seq_scan + COALESCE( idx_scan, 0 ) ), 0 )::BIGINT
    FROM pg_stat_xact_user_tables WHERE relid = 'hafd.operations'::regclass
$BODY$;

DO $$
DECLARE
    __scans BIGINT;
    __loaded_last INT;
    __prefetch RECORD;
    __start TIMESTAMPTZ;
BEGIN
    ASSERT hivemind_app.join_operation_stage( 11 ), 'join_operation_stage did not find the stage';
    ASSERT ( SELECT array_agg( format( '%s %s..%s', context, first_block, last_block ) ) FROM hafd.ops_check_attach_calls )
         = ARRAY[ 'hivemind_app 11..11' ],
        'join_operation_stage did not attach the context''s next block';
    ASSERT to_regclass( 'pg_temp.staged_operations_hivemind_app' ) IS NULL, 'join_operation_stage left the stage''s view behind';

    -- the stage covers the range
    DELETE FROM hafd.ops_check_attach_calls;
    __scans := pg_temp.operations_scans();
    __loaded_last := hivemind_app.prefetch_ops_staging( 11, 20 );
    ASSERT __loaded_last = 20, format( 'prefetch_ops_staging(11, 20) from the stage loaded up to block %s', __loaded_last );
    ASSERT pg_temp.operations_scans() = __scans, 'the prefetch read hafd.operations though the stage covers 11..20';
    ASSERT ( SELECT array_agg( format( '%s %s..%s', context, first_block, last_block ) ) FROM hafd.ops_check_attach_calls )
         = ARRAY[ 'hivemind_app 11..20' ],
        'the prefetch did not attach the stage for 11..20';
    ASSERT ( SELECT array_agg( id ORDER BY ctid ) FROM hivemind_app._ops_staging_next )
         = ( SELECT array_agg( id ORDER BY id ) FROM loaded )
       AND NOT EXISTS ( SELECT * FROM hivemind_app._ops_staging_next EXCEPT ALL SELECT * FROM loaded )
       AND NOT EXISTS ( SELECT * FROM loaded EXCEPT ALL SELECT * FROM hivemind_app._ops_staging_next ),
        'the operations prefetched from the stage differ from what load_ops_staging(11, 20) stages';
    ASSERT ( SELECT count(*) FROM pg_index i WHERE i.indrelid = 'hivemind_app._ops_staging_next'::regclass
             AND i.indexrelid IN ( to_regclass( 'hivemind_app._ops_staging_next_op_type_id_idx' ),
                                   to_regclass( 'hivemind_app._ops_staging_next_block_num_id_idx' ) ) ) = 2,
        'the prefetch from the stage left _ops_staging_next without its indexes';
    PERFORM hivemind_app.take_prefetched_ops_staging( 11, 20 );
    ASSERT NOT EXISTS ( SELECT * FROM hivemind_app._ops_staging EXCEPT ALL SELECT * FROM loaded )
       AND NOT EXISTS ( SELECT * FROM loaded EXCEPT ALL SELECT * FROM hivemind_app._ops_staging ),
        'take_prefetched_ops_staging took other operations than load_ops_staging(11, 20) stages from the stage''s prefetch';

    -- the stage covers part of the range only: all of it is read from hafd.operations
    __loaded_last := hivemind_app.prefetch_ops_staging( 11, 40 );
    ASSERT __loaded_last = 25, format( 'prefetch_ops_staging(11, 40) loaded up to block %s, expected the consistent block 25', __loaded_last );
    ASSERT pg_temp.operations_scans() > __scans, 'the prefetch did not read hafd.operations for a range the stage covers in part';
    ASSERT NOT EXISTS ( SELECT * FROM hivemind_app._ops_staging_next EXCEPT ALL SELECT * FROM prefetched_from_haf )
       AND NOT EXISTS ( SELECT * FROM prefetched_from_haf EXCEPT ALL SELECT * FROM hivemind_app._ops_staging_next ),
        'the prefetch of a range the stage covers in part differs from the one without the stage';

    -- the source each prefetch reports, and why it did not read the stage
    SELECT * INTO __prefetch FROM hivemind_app.prefetch_ops_staging_with_source( 11, 20 );
    ASSERT __prefetch.loaded_last = 20 AND __prefetch.source = 'stage' AND __prefetch.reason IS NULL
       AND __prefetch.rows_loaded = ( SELECT count(*) FROM loaded ) AND __prefetch.insert_seconds >= 0,
        format( 'the prefetch of 11..20 from the stage reported %s', __prefetch );
    SELECT * INTO __prefetch FROM hivemind_app.prefetch_ops_staging_with_source( 11, 40 );
    ASSERT __prefetch.loaded_last = 25 AND __prefetch.source = 'operations' AND __prefetch.reason = 'past_head'
       AND __prefetch.rows_loaded = ( SELECT count(*) FROM prefetched_from_haf ),
        format( 'the prefetch of 11..40, in a chunk ending past the consistent block, reported %s', __prefetch );
    INSERT INTO hafd.operation_stage_chunks ( first_block, last_block, chunk_table, row_count, bytes, filenode )
    VALUES ( 1, 10000, 'hafd.ops_check_stage', ( SELECT count(*) FROM hafd.ops_check_stage ),
             pg_table_size( 'hafd.ops_check_stage' ), 0 );
    SELECT * INTO __prefetch FROM hivemind_app.prefetch_ops_staging_with_source( 11, 40 );
    ASSERT __prefetch.source = 'operations' AND __prefetch.reason = 'chunk_mismatch'
       AND __prefetch.detail = 'chunk 1..10000; staged 1..10000 in 1 chunks, consistent block 25',
        format( 'the prefetch past a chunk of another filenode reported %s', __prefetch );
    UPDATE hafd.operation_stage_chunks SET filenode = pg_relation_filenode( 'hafd.ops_check_stage' );
    SELECT * INTO __prefetch FROM hivemind_app.prefetch_ops_staging_with_source( 11, 40 );
    ASSERT __prefetch.source = 'operations' AND __prefetch.reason = 'chunk_locked',
        format( 'the prefetch past a vouched chunk the attach did not take reported %s', __prefetch );
    -- its per-call cost on the longest path (every check passes: chunk_locked), for the log
    __start := clock_timestamp();
    FOR __i IN 1..200 LOOP
        PERFORM hivemind_app.operation_stage_miss( 11, 25, '{0,1,9,10,14,17,18,19,23,30,41,43,51,53,61,72,73}' );
    END LOOP;
    RAISE NOTICE 'operation_stage_miss: % ms per call (chunk_locked, 1 staged chunk)',
        round( 1000 * EXTRACT( EPOCH FROM clock_timestamp() - __start ) / 200, 3 );
    -- a registry row operation_stage_miss fails on (to_regclass raises on too many dotted names)
    UPDATE hafd.operation_stage_chunks SET chunk_table = 'a.b.c.d';
    SELECT * INTO __prefetch FROM hivemind_app.prefetch_ops_staging_with_source( 11, 40 );
    ASSERT __prefetch.loaded_last = 25 AND __prefetch.source = 'operations' AND __prefetch.reason = 'miss_unknown'
       AND __prefetch.detail LIKE 'operation_stage_miss failed: %'
       AND __prefetch.rows_loaded = ( SELECT count(*) FROM prefetched_from_haf )
       AND NOT EXISTS ( SELECT * FROM prefetched_from_haf EXCEPT ALL SELECT * FROM hivemind_app._ops_staging_next ),
        format( 'the prefetch whose miss diagnosis failed reported %s', __prefetch );
    UPDATE hafd.operation_stage_chunks SET chunk_table = 'hafd.ops_check_stage';
    SELECT * INTO __prefetch FROM hivemind_app.prefetch_ops_staging_with_source( 11, 20 );
    ASSERT __prefetch.source = 'stage'
       AND __prefetch.detail = format( 'chunks 1..10000, %s rows', ( SELECT count(*) FROM hafd.ops_check_stage ) ),
        format( 'the prefetch from the stage reported %s', __prefetch );

    -- the stage leaves out a type hivemind stages
    DELETE FROM hafd.ops_check_stage_types WHERE id = 51;
    __scans := pg_temp.operations_scans();
    PERFORM hivemind_app.prefetch_ops_staging( 11, 20 );
    ASSERT pg_temp.operations_scans() > __scans, 'the prefetch read a stage that leaves out author_reward_operation';
    ASSERT NOT EXISTS ( SELECT * FROM hivemind_app._ops_staging_next EXCEPT ALL SELECT * FROM loaded )
       AND NOT EXISTS ( SELECT * FROM loaded EXCEPT ALL SELECT * FROM hivemind_app._ops_staging_next ),
        'the prefetch past a stage that leaves out a type differs from what load_ops_staging(11, 20) stages';
    SELECT * INTO __prefetch FROM hivemind_app.prefetch_ops_staging_with_source( 11, 20 );
    ASSERT __prefetch.source = 'operations' AND __prefetch.reason = 'op_types' AND __prefetch.detail = 'types {51} not staged',
        format( 'the prefetch past a stage that leaves out author_reward_operation reported %s', __prefetch );
END
$$;

ROLLBACK;
\echo ops prefetch: the next batch is staged as load_ops_staging stages it, up to the consistent block of HAF, copied or renamed, from HAF's operation stage where it covers the batch
