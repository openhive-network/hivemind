-- A committed fixture range on an empty HAF database with hivemind installed (the full
-- slot's `install` step): blocks 1..2001, all consistent, 89 operations per block, of
-- which 59 are staged by prefetch_ops_staging (40 votes, 5 comments with a ~1 kB body,
-- 8 follow custom_jsons, 6 virtual ops) and 30 are not (20 transfers, 10 custom_jsons of
-- an id hivemind ignores). Commits: use a throwaway database.
--   psql -X -f fixture.sql postgresql://haf_admin@<host>/haf_block_log
\set ON_ERROR_STOP on
SELECT hive.disable_fk_of_irreversible();
INSERT INTO hafd.blocks
SELECT b, decode(lpad(to_hex(b), 40, '0'), 'hex'), '\xCAFE20', '2016-06-22 19:10:25'::timestamp + b * INTERVAL '3 seconds',
       5, '\x4007', E'[]', '\x2157', 'STM65w', 1000, 1000, 1000000, 1000, 1000, 1000, 2000, 2000
FROM generate_series(1, 2001) AS b;
INSERT INTO hafd.operation_types (id, name, is_virtual) VALUES
 (0,'hive::protocol::vote_operation',false),(1,'hive::protocol::comment_operation',false),
 (2,'hive::protocol::transfer_operation',false),(18,'hive::protocol::custom_json_operation',false),
 (51,'hive::protocol::author_reward_operation',true),(53,'hive::protocol::comment_reward_operation',true),
 (72,'hive::protocol::effective_comment_vote_operation',true) ON CONFLICT DO NOTHING;
INSERT INTO hafd.custom_json_types (custom_json_id) VALUES ('follow'),('sm_market') ON CONFLICT DO NOTHING;
-- per block: 40 votes, 5 comments (~1 kB body), 8 follows, 6 vops, 20 transfers and 10 other custom_json (not staged)
INSERT INTO hafd.operations (id, trx_in_block, op_type_id, op_pos, body_value, custom_json_type_id)
SELECT hafd.operation_id(b, k.pos), k.pos, k.t, k.pos,
       CASE k.t
         WHEN 1 THEN jsonb_build_object('author','author'||(b*7+k.pos)%5000,'permlink','post-'||b||'-'||k.pos,'body',repeat(md5((b*k.pos)::text),28),'json_metadata','{"tags":["hive"]}')
         ELSE jsonb_build_object('voter','voter'||(b*13+k.pos)%20000,'author','author'||(b*7+k.pos)%5000,'permlink','post-'||(b-k.pos%50)||'-1','weight',10000,'extra',md5(k.pos::text))
       END,
       CASE WHEN k.t = 18 THEN (SELECT id FROM hafd.custom_json_types WHERE custom_json_id = k.cj) END
FROM generate_series(1, 2001) AS b
CROSS JOIN (
  SELECT pos, CASE WHEN pos < 40 THEN 0 WHEN pos < 45 THEN 1 WHEN pos < 53 THEN 18 WHEN pos < 73 THEN 2 WHEN pos < 83 THEN 18
                   WHEN pos < 85 THEN 51 WHEN pos < 87 THEN 53 ELSE 72 END AS t,
         CASE WHEN pos BETWEEN 45 AND 52 THEN 'follow' WHEN pos BETWEEN 73 AND 82 THEN 'sm_market' END AS cj
  FROM generate_series(0, 88) pos) k;
UPDATE hafd.hive_state SET consistent_block = 2001;
CHECKPOINT;
VACUUM (FREEZE, ANALYZE) hafd.blocks, hafd.operations;
