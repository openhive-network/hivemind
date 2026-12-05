-- The posts phase in partitions (stage_posts_partitions, resolve_post_keys_partition per share
-- of the batch's author/permlink pairs beside draw_posts_partitions_ids, before or after them,
-- prepare_posts_partitions, apply_posts_partition per
-- partition, finish_posts_partitions) against process_posts_from_staging, on one batch
-- that edits posts of an earlier batch, replies to them, builds a thread three replies
-- deep under a new post, replies to a missing post, re-creates a deleted post under which
-- an older reply is edited, posts into a council community (muted, and muted through the
-- parent), deletes and re-creates a post and its reply, edits a post of an earlier batch three
-- times and posts of the batch twice, and sets the comment_options of a post of the batch, of a
-- reply of an earlier one and of a missing post, twice of a post of an earlier one, and of posts
-- deleted and re-created in the batch, before and after each re-create: each version must carry
-- the comment_options set while it was live, as when the batch's blocks are processed one at a
-- time (which the test also does), and the edited posts their last edit's dates, title and tags
-- and the last comment_options' values (one of them also given comment_options between its
-- edits), fixed values both runs are checked against. Both must leave the same
-- hive_posts rows (ids and every column), hive_replies, permlink and category ids, sequences,
-- staged tags, deleted versions, notifications and result rows. So must a run in four
-- partitions, as with four post workers. So must a replay that finds
-- one partition committed: the batch is staged and its pairs looked up again, in another
-- number of shares, and prepare_posts_partitions runs again on the ids it reserved; the
-- committed partition is not applied again; and finish_posts_partitions refuses to run
-- before every partition has committed. So must a replay that finds partitions committed by
-- another posts_partitions_version(), which left Steps 5c and 6 to the finish: it applies every
-- partition again; with the same version they stay as committed. So must a replay that starts over after the pairs
-- were looked up, in another number of shares, and before its ids were drawn; and a replay
-- that starts over after its ids were drawn, before the batch was prepared. The
-- partitions run as massive sync runs them, hive_posts' foreign keys dropped; with its
-- references to itself enforced, as installed, the batch is prepared as one partition.
-- Seeds its own accounts, community and staged operations in a transaction it rolls back,
-- so it runs on any installed hivemind schema, including an empty chain:
--
--   psql -v ON_ERROR_STOP=1 -d <hivemind url> -f tests/sql/posts_partitions_equal.sql

\set ON_ERROR_STOP 1
BEGIN;

INSERT INTO hivemind_app.hive_accounts (id, name, created_at)
SELECT (SELECT max(id) FROM hivemind_app.hive_accounts) + a.n, a.name, '2016-06-01'
FROM unnest(ARRAY['pp-a', 'pp-b', 'pp-c', 'pp-m', 'pp-n']) WITH ORDINALITY AS a(name, n);

-- a council community, pp-m its member
INSERT INTO hivemind_app.hive_communities (id, type_id, name, title, created_at, block_num)
SELECT COALESCE(max(id), 0) + 1, 3, 'hive-990001', 'pp council', '2016-06-01', 1
FROM hivemind_app.hive_communities;
INSERT INTO hivemind_app.hive_roles (account_id, community_id, created_at, role_id)
SELECT ha.id, hc.id, '2016-06-01', 2
FROM hivemind_app.hive_accounts ha, hivemind_app.hive_communities hc
WHERE ha.name = 'pp-m' AND hc.name = 'hive-990001';

-- C: comment, D: delete_comment, O: comment_options (percent_hbd 0, max_accepted_payout
-- 1000000 HBD and allow_votes unless given); in operation order. A comment's rev, when given,
-- goes into its title, body and json_metadata tag.
CREATE TEMP TABLE pp_ops (
  n INT GENERATED ALWAYS AS IDENTITY, batch INT, block INT, op CHAR,
  author TEXT, permlink TEXT, parent_author TEXT, parent_permlink TEXT, percent_hbd INT DEFAULT 0,
  rev TEXT, max_payout BIGINT DEFAULT 1000000000, allow_votes BOOLEAN DEFAULT TRUE
);
INSERT INTO pp_ops (batch, block, op, author, permlink, parent_author, parent_permlink) VALUES
  (1, 10, 'C', 'pp-a', 'pp-p1', '', 'pp-cat'),
  (1, 10, 'C', 'pp-b', 'pp-c1', 'pp-a', 'pp-p1'),
  (1, 11, 'C', 'pp-a', 'pp-p5', '', 'pp-cat'),
  (1, 11, 'C', 'pp-b', 'pp-c5', 'pp-a', 'pp-p5'),
  (1, 12, 'D', 'pp-a', 'pp-p5', NULL, NULL),
  (1, 12, 'C', 'pp-n', 'pp-k0', '', 'hive-990001'),

  (2, 20, 'C', 'pp-a', 'pp-p1', '', 'pp-cat'),          -- edit of a post of batch 1
  (2, 20, 'C', 'pp-c', 'pp-d1', 'pp-b', 'pp-c1'),       -- reply to a reply of batch 1
  (2, 21, 'C', 'pp-a', 'pp-p4', '', 'pp-cat2'),         -- a new post in a new category ...
  (2, 21, 'C', 'pp-b', 'pp-e1', 'pp-a', 'pp-p4'),       -- ... and a thread three deep under it
  (2, 22, 'C', 'pp-c', 'pp-e2', 'pp-b', 'pp-e1'),
  (2, 22, 'C', 'pp-a', 'pp-e3', 'pp-c', 'pp-e2'),
  (2, 23, 'C', 'pp-b', 'pp-e1', 'pp-a', 'pp-p4'),       -- edit of a reply of the batch
  (2, 23, 'O', 'pp-a', 'pp-p4', NULL, NULL),
  (2, 23, 'O', 'pp-b', 'pp-c1', NULL, NULL),          -- comment_options of a reply of batch 1
  (2, 23, 'O', 'pp-a', 'pp-gone', NULL, NULL),        -- ... and of a post that does not exist
  (2, 23, 'C', 'pp-b', 'pp-o1', 'pp-a', 'pp-gone'),     -- reply to a post that does not exist
  (2, 24, 'C', 'pp-a', 'pp-p5', '', 'pp-cat'),          -- the post deleted in batch 1 re-created,
  (2, 24, 'C', 'pp-b', 'pp-c5', 'pp-a', 'pp-p5'),       -- and its reply, live since, edited under it
  (2, 25, 'C', 'pp-n', 'pp-k1', '', 'hive-990001'),     -- muted: not a member of the council
  (2, 25, 'C', 'pp-m', 'pp-k2', 'pp-n', 'pp-k1'),       -- muted: its parent is
  (2, 25, 'C', 'pp-m', 'pp-k3', '', 'hive-990001'),     -- a member's: not muted
  (2, 25, 'C', 'pp-m', 'pp-k4', 'pp-n', 'pp-k0'),       -- reply to a muted post of batch 1
  (2, 26, 'C', 'pp-a', 'pp-p6', '', 'pp-cat'),          -- deleted and re-created, a reply each time
  (2, 26, 'C', 'pp-c', 'pp-r6', 'pp-a', 'pp-p6'),
  (2, 27, 'D', 'pp-c', 'pp-r6', NULL, NULL),
  (2, 27, 'D', 'pp-a', 'pp-p6', NULL, NULL),
  (2, 28, 'C', 'pp-a', 'pp-p6', '', 'pp-cat'),
  (2, 28, 'C', 'pp-c', 'pp-r6', 'pp-a', 'pp-p6'),
  (2, 29, 'D', 'pp-c', 'pp-d1', NULL, NULL);            -- delete of a reply of the batch
INSERT INTO pp_ops (batch, block, op, author, permlink, parent_author, parent_permlink, percent_hbd) VALUES
  (1, 12, 'C', 'pp-a', 'pp-p9', '', 'pp-cat', NULL),
  (2, 30, 'C', 'pp-a', 'pp-p7', '', 'pp-cat', NULL),    -- comment_options on each of three versions
  (2, 31, 'O', 'pp-a', 'pp-p7', NULL, NULL, 100),
  (2, 32, 'D', 'pp-a', 'pp-p7', NULL, NULL, NULL),
  (2, 33, 'C', 'pp-a', 'pp-p7', '', 'pp-cat', NULL),
  (2, 34, 'O', 'pp-a', 'pp-p7', NULL, NULL, 200),
  (2, 35, 'D', 'pp-a', 'pp-p7', NULL, NULL, NULL),
  (2, 36, 'C', 'pp-a', 'pp-p7', '', 'pp-cat', NULL),
  (2, 37, 'O', 'pp-a', 'pp-p7', NULL, NULL, 300),
  (2, 38, 'C', 'pp-a', 'pp-p8', '', 'pp-cat', NULL),    -- create, delete, re-create, comment_options
  (2, 39, 'D', 'pp-a', 'pp-p8', NULL, NULL, NULL),
  (2, 40, 'C', 'pp-a', 'pp-p8', '', 'pp-cat', NULL),
  (2, 41, 'O', 'pp-a', 'pp-p8', NULL, NULL, 400),
  (2, 42, 'D', 'pp-a', 'pp-p9', NULL, NULL, NULL),      -- the same, on a post of batch 1
  (2, 43, 'C', 'pp-a', 'pp-p9', '', 'pp-cat', NULL),
  (2, 44, 'O', 'pp-a', 'pp-p9', NULL, NULL, 500);
INSERT INTO pp_ops (batch, block, op, author, permlink, parent_author, parent_permlink, percent_hbd, rev, max_payout, allow_votes) VALUES
  (1, 12, 'C', 'pp-b', 'pp-t1', '', 'pp-cat', NULL, NULL, NULL, NULL),
  (1, 12, 'C', 'pp-a', 'pp-t2', '', 'pp-cat', NULL, NULL, NULL, NULL),
  -- pp-t1, a post of batch 1, edited three times and given comment_options between its edits:
  -- its first edit's row, its last edit's dates and the options' values;
  -- pp-t2, a post of batch 1, given comment_options twice: the last one's values; pp-t3 to
  -- pp-t5, each created and edited twice, so that one falls in another partition than pp-t1
  (2, 45, 'C', 'pp-b', 'pp-t1', '', 'pp-cat', NULL, 'r1', NULL, NULL),
  (2, 45, 'O', 'pp-a', 'pp-t2', NULL, NULL, 1000, NULL, 5000, TRUE),
  (2, 45, 'C', 'pp-c', 'pp-t3', '', 'pp-cat', NULL, 'r0', NULL, NULL),
  (2, 45, 'C', 'pp-c', 'pp-t4', '', 'pp-cat', NULL, 'r0', NULL, NULL),
  (2, 45, 'C', 'pp-c', 'pp-t5', '', 'pp-cat', NULL, 'r0', NULL, NULL),
  (2, 46, 'C', 'pp-b', 'pp-t1', '', 'pp-cat', NULL, 'r2', NULL, NULL),
  (2, 46, 'O', 'pp-b', 'pp-t1', NULL, NULL, 3000, NULL, 9000, TRUE),
  (2, 46, 'C', 'pp-c', 'pp-t3', '', 'pp-cat', NULL, 'r1', NULL, NULL),
  (2, 46, 'C', 'pp-c', 'pp-t4', '', 'pp-cat', NULL, 'r1', NULL, NULL),
  (2, 46, 'C', 'pp-c', 'pp-t5', '', 'pp-cat', NULL, 'r1', NULL, NULL),
  (2, 47, 'C', 'pp-b', 'pp-t1', '', 'pp-cat', NULL, 'r3', NULL, NULL),
  (2, 47, 'O', 'pp-a', 'pp-t2', NULL, NULL, 2000, NULL, 7000, FALSE),
  (2, 47, 'C', 'pp-c', 'pp-t3', '', 'pp-cat', NULL, 'r2', NULL, NULL),
  (2, 47, 'C', 'pp-c', 'pp-t4', '', 'pp-cat', NULL, 'r2', NULL, NULL),
  (2, 47, 'C', 'pp-c', 'pp-t5', '', 'pp-cat', NULL, 'r2', NULL, NULL);

-- the batch's operations, or only those of its block _block
CREATE FUNCTION pg_temp.pp_load(_batch INT, _block INT DEFAULT NULL) RETURNS VOID AS $$
  DELETE FROM hivemind_app._ops_staging;
  INSERT INTO hivemind_app._ops_staging (id, block_num, block_date, op_type_id, val)
  SELECT o.n, 2000000000 + o.block, '2016-06-03'::TIMESTAMP + o.block * INTERVAL '3 seconds',
    CASE o.op WHEN 'C' THEN 1 WHEN 'D' THEN 17 ELSE 19 END,
    CASE o.op
      WHEN 'C' THEN jsonb_build_object('author', o.author, 'permlink', o.permlink,
        'parent_author', o.parent_author, 'parent_permlink', o.parent_permlink,
        'title', concat_ws(' ', 'title of', o.permlink, o.rev), 'body', concat_ws(' ', 'body of', o.permlink, o.rev),
        'json_metadata', jsonb_build_object('tags', jsonb_build_array(concat_ws('-', 'pp-tag', o.rev)))::TEXT)
      WHEN 'D' THEN jsonb_build_object('author', o.author, 'permlink', o.permlink)
      ELSE jsonb_build_object('author', o.author, 'permlink', o.permlink, 'percent_hbd', o.percent_hbd,
        'allow_votes', o.allow_votes, 'allow_curation_rewards', true, 'extensions', '[]'::jsonb,
        'max_accepted_payout', jsonb_build_object('amount', o.max_payout::TEXT, 'precision', 3, 'nai', '@@000000013'))
    END
  FROM pp_ops o
  WHERE o.batch = _batch AND (_block IS NULL OR o.block = _block);
$$ LANGUAGE sql;

-- The ids the posts phase draws from sequences, which a rollback does not give back
CREATE FUNCTION pg_temp.pp_sequences() RETURNS JSONB AS $$
DECLARE
  _table TEXT;
  _state JSONB := '{}';
  _last BIGINT;
  _called BOOLEAN;
BEGIN
  FOREACH _table IN ARRAY ARRAY['hive_permlink_data', 'hive_category_data', 'hive_posts'] LOOP
    EXECUTE format('SELECT last_value, is_called FROM %s', pg_get_serial_sequence('hivemind_app.' || _table, 'id'))
    INTO _last, _called;
    _state := _state || jsonb_build_object(_table, jsonb_build_object('last', _last, 'called', _called));
  END LOOP;
  RETURN _state;
END
$$ LANGUAGE plpgsql;

CREATE FUNCTION pg_temp.pp_reset_sequences(_state JSONB) RETURNS VOID AS $$
  SELECT setval(pg_get_serial_sequence('hivemind_app.' || t.key, 'id'), (t.value->>'last')::BIGINT, (t.value->>'called')::BOOLEAN)
  FROM jsonb_each(_state) t;
$$ LANGUAGE sql;

CREATE TEMP TABLE pp_results AS SELECT * FROM hivemind_app.process_posts_from_staging(0) WHERE FALSE;

-- Everything the batch's posts phase writes, ids included
CREATE FUNCTION pg_temp.pp_state() RETURNS JSONB AS $$
  SELECT jsonb_build_object(
    'posts', (SELECT jsonb_agg(to_jsonb(hp) ORDER BY hp.id)
              FROM hivemind_app.hive_posts hp
              JOIN hivemind_app.hive_accounts ha ON ha.id = hp.author_id
              WHERE ha.name LIKE 'pp-_'),
    'replies', (SELECT jsonb_agg(jsonb_build_array(r.parent_author_id, r.post_id) ORDER BY r.post_id, r.parent_author_id)
                FROM hivemind_app.hive_replies r
                JOIN hivemind_app.hive_posts hp ON hp.id = r.post_id
                JOIN hivemind_app.hive_accounts ha ON ha.id = hp.author_id
                WHERE ha.name LIKE 'pp-_'),
    'permlinks', (SELECT jsonb_object_agg(hpd.permlink, hpd.id) FROM hivemind_app.hive_permlink_data hpd
                  WHERE hpd.permlink LIKE 'pp-%'),
    'categories', (SELECT jsonb_object_agg(hcd.category, hcd.id) FROM hivemind_app.hive_category_data hcd
                   WHERE hcd.category LIKE 'pp-%'),
    'sequences', pg_temp.pp_sequences(),
    'post_id_slots', (SELECT jsonb_agg(s.last_id) FROM hivemind_app._post_id_slots s),
    'post_tags', (SELECT jsonb_agg(to_jsonb(pt) ORDER BY pt.step, pt.ord) FROM hivemind_app._post_tags pt),
    'deleted', (SELECT jsonb_agg(to_jsonb(dp) ORDER BY dp.post_id) FROM hivemind_app._deleted_posts dp),
    'notifications', (SELECT jsonb_agg(to_jsonb(n) ORDER BY n.id)
                      FROM hivemind_app.hive_notification_cache n
                      JOIN hivemind_app.hive_accounts ha ON ha.id = n.dst
                      WHERE ha.name LIKE 'pp-_'),
    'results', (SELECT jsonb_agg(to_jsonb(r) ORDER BY r.seq_id) FROM pp_results r),
    -- author/permlink#counter_deleted of each post, and of each result's
    'named', (SELECT jsonb_object_agg(ha.name || '/' || hpd.permlink || '#' || hp.counter_deleted,
                jsonb_build_object('depth', hp.depth, 'is_muted', hp.is_muted,
                  'muted_reasons', hp.muted_reasons, 'percent_hbd', hp.percent_hbd))
              FROM hivemind_app.hive_posts hp
              JOIN hivemind_app.hive_accounts ha ON ha.id = hp.author_id
              JOIN hivemind_app.hive_permlink_data hpd ON hpd.id = hp.permlink_id
              WHERE ha.name LIKE 'pp-_'),
    'named_results', (SELECT jsonb_agg(jsonb_build_array(ha.name || '/' || hpd.permlink, r.is_new_post) ORDER BY r.seq_id)
                      FROM pp_results r
                      JOIN hivemind_app.hive_accounts ha ON ha.id = r.author_id
                      JOIN hivemind_app.hive_permlink_data hpd ON hpd.id = r.permlink_id),
    -- the pp-t posts' values the batch's edits and comment_options set, their results' titles
    -- and their staged tags
    'edited', (SELECT jsonb_object_agg(ha.name || '/' || hpd.permlink || '#' || hp.counter_deleted,
                 jsonb_build_object('created_at', hp.created_at, 'updated_at', hp.updated_at, 'active', hp.active,
                   'block_num', hp.block_num, 'block_num_created', hp.block_num_created,
                   'max_accepted_payout', hp.max_accepted_payout, 'percent_hbd', hp.percent_hbd,
                   'allow_votes', hp.allow_votes,
                   'titles', (SELECT jsonb_agg(r.op_body->>'title' ORDER BY r.seq_id) FROM pp_results r
                              WHERE r.post_id = hp.id),
                   'tags', (SELECT jsonb_agg(jsonb_build_array(pt.step, pt.raw_tag, pt.is_new_post) ORDER BY pt.step, pt.ord)
                            FROM hivemind_app._post_tags pt WHERE pt.post_id = hp.id)))
               FROM hivemind_app.hive_posts hp
               JOIN hivemind_app.hive_accounts ha ON ha.id = hp.author_id
               JOIN hivemind_app.hive_permlink_data hpd ON hpd.id = hp.permlink_id
               WHERE ha.name LIKE 'pp-_' AND hpd.permlink LIKE 'pp-t_')
  );
$$ LANGUAGE sql;

-- The elements of one state missing from the other, key by key.
CREATE FUNCTION pg_temp.pp_diff(_got JSONB, _want JSONB) RETURNS TEXT AS $$
  SELECT string_agg(k || E':\n  got:  ' || COALESCE(_got->k, 'null')::TEXT || E'\n  want: ' || COALESCE(_want->k, 'null')::TEXT, E'\n')
  FROM jsonb_object_keys(_want) k
  WHERE _got->k IS DISTINCT FROM _want->k;
$$ LANGUAGE sql;

-- Steps 1-3 of the posts phase in partitions for batch 2, its pairs looked up in _key_parts
-- shares, its ids drawn before them (_draw_first) or after them, which the parallel step may
-- do in either order, and share 0 and the draw again, as a retry of that step does; returns
-- prepare_posts_partitions' number of partitions
CREATE FUNCTION pg_temp.pp_prepare(_key_parts INT, _parts INT, _draw_first BOOLEAN DEFAULT FALSE) RETURNS INT AS $$
  SELECT hivemind_app.stage_posts_partitions(2000000020);
  SELECT hivemind_app.draw_posts_partitions_ids(_parts, 2000000020) WHERE _draw_first;
  SELECT hivemind_app.resolve_post_keys_partition(2000000020, p, _key_parts) FROM generate_series(0, _key_parts - 1) p;
  SELECT hivemind_app.draw_posts_partitions_ids(_parts, 2000000020);
  SELECT hivemind_app.resolve_post_keys_partition(2000000020, 0, _key_parts);
  SELECT hivemind_app.draw_posts_partitions_ids(_parts, 2000000020);
  SELECT hivemind_app.prepare_posts_partitions(0, 2000000020);
$$ LANGUAGE sql;

-- Step 5 of the posts phase in partitions, its result rows then read in two shares of seq_id,
-- as Blocks._fetch_post_results reads them after the step has committed
CREATE FUNCTION pg_temp.pp_finish() RETURNS VOID AS $$
DECLARE
  _comment_ops INT := hivemind_app.finish_posts_partitions(0, 2000000020);
BEGIN
  INSERT INTO pp_results SELECT * FROM hivemind_app.post_staging_results(1, _comment_ops / 2);
  INSERT INTO pp_results SELECT * FROM hivemind_app.post_staging_results(_comment_ops / 2 + 1, _comment_ops);
END
$$ LANGUAGE plpgsql;

-- What a partition committed under the version before Steps 5c and 6 moved into the partitions
-- leaves: its rows at their first op's dates and block, and no comment_options applied
CREATE FUNCTION pg_temp.pp_as_older_version() RETURNS VOID AS $$
  UPDATE hivemind_app.hive_posts hp
  SET updated_at = r.date, active = r.date, block_num = r.block_num
  FROM hivemind_app._post_rows r
  WHERE hp.id = r.id;
  UPDATE hivemind_app.hive_posts hp
  SET percent_hbd = 10000, max_accepted_payout = '1000000.000 HBD', allow_votes = TRUE,
      allow_curation_rewards = TRUE, beneficiaries = '[]'
  FROM hivemind_app.hive_accounts ha
  WHERE ha.id = hp.author_id AND ha.name LIKE 'pp-_';
$$ LANGUAGE sql;

-- as massive sync drops them (DbState.ensure_fk_are_disabled); rolled back with the run
CREATE FUNCTION pg_temp.pp_drop_foreign_keys() RETURNS VOID AS $$
DECLARE
  _name TEXT;
BEGIN
  FOR _name IN SELECT c.conname FROM pg_constraint c
               WHERE c.conrelid = 'hivemind_app.hive_posts'::regclass AND c.contype = 'f' LOOP
    EXECUTE format('ALTER TABLE hivemind_app.hive_posts DROP CONSTRAINT %I', _name);
  END LOOP;
END
$$ LANGUAGE plpgsql;

-- batch 1, before either run of batch 2
SELECT pg_temp.pp_load(1);
SELECT count(*) AS batch1_results FROM hivemind_app.process_posts_from_staging(0) \gset
SELECT pg_temp.pp_sequences() AS sequences \gset

SAVEPOINT batch2;

-- one transaction
SELECT pg_temp.pp_load(2);
INSERT INTO pp_results SELECT * FROM hivemind_app.process_posts_from_staging(0);
SELECT pg_temp.pp_state() AS single \gset

ROLLBACK TO SAVEPOINT batch2;
SELECT pg_temp.pp_reset_sequences(:'sequences');

-- block by block
DO $$
DECLARE
  _block INT;
BEGIN
  FOR _block IN SELECT DISTINCT o.block FROM pp_ops o WHERE o.batch = 2 ORDER BY o.block LOOP
    PERFORM pg_temp.pp_load(2, _block);
    PERFORM hivemind_app.process_posts_from_staging(0);
  END LOOP;
END
$$;
SELECT pg_temp.pp_state()->'named' AS one_by_one \gset

ROLLBACK TO SAVEPOINT batch2;
SELECT pg_temp.pp_reset_sequences(:'sequences');

-- in partitions, hive_posts' foreign keys as installed
SELECT pg_temp.pp_load(2);
INSERT INTO hivemind_app._batch_queue (first_block, last_block) VALUES (2000000020, 2000000047);
SELECT pg_temp.pp_prepare(3, 3) AS installed_parts,
  EXISTS (SELECT 1 FROM pg_constraint c
          WHERE c.conrelid = 'hivemind_app.hive_posts'::regclass AND c.confrelid = c.conrelid AND c.contype = 'f')
  AS self_references \gset
SELECT hivemind_app.apply_posts_partition(2000000020, p)
FROM generate_series(0, :installed_parts - 1) p;
SELECT pg_temp.pp_finish();
SELECT pg_temp.pp_state() AS installed \gset

ROLLBACK TO SAVEPOINT batch2;
SELECT pg_temp.pp_reset_sequences(:'sequences');

-- in partitions, hive_posts' foreign keys dropped as massive sync drops them
SELECT pg_temp.pp_drop_foreign_keys();
SELECT pg_temp.pp_load(2);
INSERT INTO hivemind_app._batch_queue (first_block, last_block) VALUES (2000000020, 2000000047);
SELECT pg_temp.pp_prepare(3, 3, TRUE) AS parts \gset
SELECT count(DISTINCT r.part) AS parts_used FROM hivemind_app._post_rows r \gset
SELECT jsonb_object_agg(cs.author || '/' || cs.permlink, r.part) AS edited_parts
FROM hivemind_app._post_rows r
JOIN hivemind_app._comment_staging cs ON cs.seq_id = r.seq_id
WHERE cs.permlink LIKE 'pp-t_' \gset
SELECT array_agg(hivemind_app.apply_posts_partition(2000000020, p) ORDER BY p) AS applied
FROM generate_series(0, 2) p \gset
SELECT pg_temp.pp_finish();
SELECT pg_temp.pp_state() AS partitioned \gset

ROLLBACK TO SAVEPOINT batch2;
SELECT pg_temp.pp_reset_sequences(:'sequences');

-- in four partitions, as with four post workers
SELECT pg_temp.pp_drop_foreign_keys();
SELECT pg_temp.pp_load(2);
INSERT INTO hivemind_app._batch_queue (first_block, last_block) VALUES (2000000020, 2000000047);
SELECT pg_temp.pp_prepare(4, 4) AS four_parts \gset
SELECT hivemind_app.apply_posts_partition(2000000020, p) FROM generate_series(0, 3) p;
SELECT pg_temp.pp_finish();
SELECT pg_temp.pp_state() AS four \gset

ROLLBACK TO SAVEPOINT batch2;
SELECT pg_temp.pp_reset_sequences(:'sequences');

-- in partitions, replayed after partition 1 committed
SELECT pg_temp.pp_drop_foreign_keys();
SELECT pg_temp.pp_load(2);
INSERT INTO hivemind_app._batch_queue (first_block, last_block) VALUES (2000000020, 2000000047);
SELECT pg_temp.pp_prepare(3, 3);
SELECT hivemind_app.apply_posts_partition(2000000020, 1) AS first_applied \gset
DO $$
BEGIN
  PERFORM hivemind_app.finish_posts_partitions(0, 2000000020);
  RAISE EXCEPTION 'finish_posts_partitions ran with partitions 0 and 2 not applied';
EXCEPTION WHEN raise_exception THEN
  IF SQLERRM NOT LIKE '%has not applied all its 3 partitions%' THEN
    RAISE;
  END IF;
END
$$;
SELECT pg_temp.pp_load(2);  -- the replay reloads the batch's operations
SELECT pg_temp.pp_prepare(2, 2) AS replay_parts \gset
SELECT array_agg(hivemind_app.apply_posts_partition(2000000020, p) ORDER BY p) AS replay_applied
FROM generate_series(0, 2) p \gset
SELECT pg_temp.pp_finish();
SELECT pg_temp.pp_state() AS replayed \gset

ROLLBACK TO SAVEPOINT batch2;
SELECT pg_temp.pp_reset_sequences(:'sequences');

-- in partitions, replayed after partitions 0 and 1 committed under an older version
SELECT pg_temp.pp_drop_foreign_keys();
SELECT pg_temp.pp_load(2);
INSERT INTO hivemind_app._batch_queue (first_block, last_block) VALUES (2000000020, 2000000047);
SELECT pg_temp.pp_prepare(3, 3);
SELECT hivemind_app.apply_posts_partition(2000000020, p) FROM generate_series(0, 1) p;
SELECT pg_temp.pp_as_older_version();
UPDATE hivemind_app._batch_queue SET post_parts_version = 1 WHERE first_block = 2000000020;
SELECT pg_temp.pp_load(2);
SELECT pg_temp.pp_prepare(2, 2) AS stale_parts \gset
SELECT array_agg(hivemind_app.apply_posts_partition(2000000020, p) ORDER BY p) AS stale_applied
FROM generate_series(0, 2) p \gset
SELECT pg_temp.pp_finish();
SELECT pg_temp.pp_state() AS stale \gset
SELECT bq.post_parts_version = hivemind_app.posts_partitions_version() AS stale_restamped
FROM hivemind_app._batch_queue bq WHERE bq.first_block = 2000000020 \gset

ROLLBACK TO SAVEPOINT batch2;
SELECT pg_temp.pp_reset_sequences(:'sequences');

-- in partitions, every partition committed, replayed by the same version: none applied again,
-- so what they committed stays, here as an older version would have left it
SELECT pg_temp.pp_drop_foreign_keys();
SELECT pg_temp.pp_load(2);
INSERT INTO hivemind_app._batch_queue (first_block, last_block) VALUES (2000000020, 2000000047);
SELECT pg_temp.pp_prepare(3, 3);
SELECT hivemind_app.apply_posts_partition(2000000020, p) FROM generate_series(0, 2) p;
SELECT pg_temp.pp_as_older_version();
SELECT pg_temp.pp_load(2);
SELECT pg_temp.pp_prepare(2, 2);
SELECT array_agg(hivemind_app.apply_posts_partition(2000000020, p) ORDER BY p) AS kept_applied
FROM generate_series(0, 2) p \gset
SELECT pg_temp.pp_finish();
SELECT pg_temp.pp_state() AS kept \gset

ROLLBACK TO SAVEPOINT batch2;
SELECT pg_temp.pp_reset_sequences(:'sequences');

-- in partitions, replayed after its pairs were looked up and before it was prepared
SELECT pg_temp.pp_drop_foreign_keys();
SELECT pg_temp.pp_load(2);
INSERT INTO hivemind_app._batch_queue (first_block, last_block) VALUES (2000000020, 2000000047);
SELECT hivemind_app.stage_posts_partitions(2000000020);
SELECT hivemind_app.resolve_post_keys_partition(2000000020, p, 3) FROM generate_series(0, 2) p;
SELECT pg_temp.pp_load(2);
SELECT pg_temp.pp_prepare(2, 2) AS restarted_parts \gset
SELECT hivemind_app.apply_posts_partition(2000000020, p) FROM generate_series(0, :restarted_parts - 1) p;
SELECT pg_temp.pp_finish();
SELECT pg_temp.pp_state() AS restarted \gset

ROLLBACK TO SAVEPOINT batch2;
SELECT pg_temp.pp_reset_sequences(:'sequences');

-- in partitions, replayed after its ids were drawn and its pairs looked up, before it was prepared
SELECT pg_temp.pp_drop_foreign_keys();
SELECT pg_temp.pp_load(2);
INSERT INTO hivemind_app._batch_queue (first_block, last_block) VALUES (2000000020, 2000000047);
SELECT hivemind_app.stage_posts_partitions(2000000020);
SELECT hivemind_app.draw_posts_partitions_ids(3, 2000000020);
SELECT hivemind_app.resolve_post_keys_partition(2000000020, p, 3) FROM generate_series(0, 2) p;
SELECT pg_temp.pp_load(2);
SELECT pg_temp.pp_prepare(2, 2) AS drawn_parts \gset
SELECT hivemind_app.apply_posts_partition(2000000020, p) FROM generate_series(0, :drawn_parts - 1) p;
SELECT pg_temp.pp_finish();
SELECT pg_temp.pp_state() AS drawn \gset

ROLLBACK TO SAVEPOINT batch2;

-- psql does not substitute variables inside the DO body
SELECT set_config('pp.single', :'single', true), set_config('pp.partitioned', :'partitioned', true),
  set_config('pp.installed', :'installed', true), set_config('pp.installed_parts', :'installed_parts', true),
  set_config('pp.self_references', :'self_references', true),
  set_config('pp.replayed', :'replayed', true), set_config('pp.parts', :'parts', true),
  set_config('pp.parts_used', :'parts_used', true), set_config('pp.edited_parts', :'edited_parts', true), set_config('pp.applied', :'applied', true),
  set_config('pp.first_applied', :'first_applied', true), set_config('pp.replay_parts', :'replay_parts', true),
  set_config('pp.replay_applied', :'replay_applied', true),
  set_config('pp.restarted', :'restarted', true), set_config('pp.restarted_parts', :'restarted_parts', true),
  set_config('pp.drawn', :'drawn', true), set_config('pp.drawn_parts', :'drawn_parts', true),
  set_config('pp.stale', :'stale', true), set_config('pp.stale_parts', :'stale_parts', true),
  set_config('pp.stale_applied', :'stale_applied', true), set_config('pp.stale_restamped', :'stale_restamped', true),
  set_config('pp.kept', :'kept', true), set_config('pp.kept_applied', :'kept_applied', true),
  set_config('pp.one_by_one', :'one_by_one', true),
  set_config('pp.four', :'four', true), set_config('pp.four_parts', :'four_parts', true) \gset ignored_

DO $$
DECLARE
  _single JSONB := current_setting('pp.single')::JSONB;
  _partitioned JSONB := current_setting('pp.partitioned')::JSONB;
  _replayed JSONB := current_setting('pp.replayed')::JSONB;
  _installed JSONB := current_setting('pp.installed')::JSONB;
  _restarted JSONB := current_setting('pp.restarted')::JSONB;
  _drawn JSONB := current_setting('pp.drawn')::JSONB;
  _applied INT[] := current_setting('pp.applied')::INT[];
  _replay_applied INT[] := current_setting('pp.replay_applied')::INT[];
  _stale JSONB := current_setting('pp.stale')::JSONB;
  _stale_applied INT[] := current_setting('pp.stale_applied')::INT[];
  _kept JSONB := current_setting('pp.kept')::JSONB;
  _one_by_one JSONB := current_setting('pp.one_by_one')::JSONB;
  _four JSONB := current_setting('pp.four')::JSONB;
  _edited_parts JSONB := current_setting('pp.edited_parts')::JSONB;
  _run TEXT;
  _edited JSONB;
  _posts JSONB;
  _key TEXT;
BEGIN
  ASSERT current_setting('pp.parts')::INT = 3, format('prepare_posts_partitions returned %s', current_setting('pp.parts'));
  ASSERT current_setting('pp.installed_parts')::INT
         = CASE WHEN current_setting('pp.self_references')::BOOLEAN THEN 1 ELSE 3 END,
    format('with hive_posts'' references to itself %s, prepare_posts_partitions returned %s',
      CASE WHEN current_setting('pp.self_references')::BOOLEAN THEN 'enforced' ELSE 'dropped' END,
      current_setting('pp.installed_parts'));
  ASSERT current_setting('pp.parts_used')::INT >= 2,
    'the batch''s posts fell into one partition: no reply is applied by another partition than its parent';
  ASSERT current_setting('pp.replay_parts')::INT = 3,
    format('a replay keeps the partitions the batch was prepared with, got %s', current_setting('pp.replay_parts'));

  -- the batch's own posts, as process_posts_from_staging leaves them
  _posts := _single->'named';
  ASSERT _posts->'pp-a/pp-e3#0' = '{"depth": 3, "is_muted": false, "muted_reasons": 0, "percent_hbd": 10000}',
    format('pp-e3: %s', _posts->'pp-a/pp-e3#0');
  ASSERT _posts->'pp-a/pp-p4#0' = '{"depth": 0, "is_muted": false, "muted_reasons": 0, "percent_hbd": 0}',
    format('pp-p4: %s', _posts->'pp-a/pp-p4#0');
  ASSERT _posts->'pp-b/pp-c1#0'->>'percent_hbd' = '0', format('pp-c1: %s', _posts->'pp-b/pp-c1#0');
  ASSERT _posts->'pp-n/pp-k1#0' = jsonb_build_object('depth', 0, 'is_muted', true,
           'muted_reasons', hivemind_app.encode_bitwise_mask(ARRAY[1]), 'percent_hbd', 10000),
    format('pp-k1: %s', _posts->'pp-n/pp-k1#0');
  ASSERT _posts->'pp-m/pp-k2#0' = jsonb_build_object('depth', 1, 'is_muted', true,
           'muted_reasons', hivemind_app.encode_bitwise_mask(ARRAY[2]), 'percent_hbd', 10000),
    format('pp-k2: %s', _posts->'pp-m/pp-k2#0');
  ASSERT _posts->'pp-m/pp-k3#0' = '{"depth": 0, "is_muted": false, "muted_reasons": 0, "percent_hbd": 10000}',
    format('pp-k3: %s', _posts->'pp-m/pp-k3#0');
  ASSERT _posts->'pp-m/pp-k4#0' = jsonb_build_object('depth', 1, 'is_muted', true,
           'muted_reasons', hivemind_app.encode_bitwise_mask(ARRAY[2]), 'percent_hbd', 10000),
    format('pp-k4: %s', _posts->'pp-m/pp-k4#0');
  ASSERT _posts ? 'pp-c/pp-r6#1' AND _posts ? 'pp-c/pp-r6#0' AND _posts ? 'pp-a/pp-p6#1' AND _posts ? 'pp-a/pp-p6#0',
    format('pp-p6 and pp-r6, deleted and re-created: %s', _posts);
  ASSERT NOT _posts ? 'pp-b/pp-o1#0', 'a reply to a missing post was inserted';
  ASSERT _posts ? 'pp-c/pp-d1#1' AND NOT _posts ? 'pp-c/pp-d1#0', format('pp-d1, deleted: %s', _posts);
  ASSERT _single->'named_results' @> '[["pp-b/pp-c5", false]]' AND NOT _single->'named_results' @> '[["pp-b/pp-c5", true]]',
    format('pp-c5, live before the batch, is edited, not inserted: %s', _single->'named_results');

  -- each version of a post deleted and re-created in the batch carries the comment_options set
  -- while it was live, as processing the batch block by block leaves them
  FOREACH _key IN ARRAY ARRAY['pp-a/pp-p7#1', 'pp-a/pp-p7#2', 'pp-a/pp-p7#0', 'pp-a/pp-p8#1', 'pp-a/pp-p8#0',
                              'pp-a/pp-p9#1', 'pp-a/pp-p9#0'] LOOP
    ASSERT _posts->_key->'percent_hbd' = _one_by_one->_key->'percent_hbd',
      format('%s: %s, block by block: %s', _key, _posts->_key, _one_by_one->_key);
  END LOOP;
  ASSERT jsonb_build_array(_posts->'pp-a/pp-p7#1'->'percent_hbd', _posts->'pp-a/pp-p7#2'->'percent_hbd',
           _posts->'pp-a/pp-p7#0'->'percent_hbd', _posts->'pp-a/pp-p8#1'->'percent_hbd',
           _posts->'pp-a/pp-p8#0'->'percent_hbd', _posts->'pp-a/pp-p9#1'->'percent_hbd',
           _posts->'pp-a/pp-p9#0'->'percent_hbd')
         = '[100, 200, 300, 10000, 400, 10000, 500]',
    format('pp-p7, pp-p8 and pp-p9 versions: %s', _posts);

  -- the last of a post's edits sets its dates and its staged tags, whichever partition applies
  -- it, and the last of its comment_options ops its payout options
  ASSERT EXISTS (SELECT 1 FROM unnest(ARRAY['pp-c/pp-t3', 'pp-c/pp-t4', 'pp-c/pp-t5']) k
                 WHERE _edited_parts->k IS DISTINCT FROM _edited_parts->'pp-b/pp-t1'),
    format('pp-t3 to pp-t5 all fell in pp-t1''s partition: %s', _edited_parts);
  FOREACH _run IN ARRAY ARRAY['single', 'partitioned', 'four'] LOOP
    _edited := CASE _run WHEN 'single' THEN _single WHEN 'four' THEN _four ELSE _partitioned END->'edited';
    ASSERT _edited->'pp-b/pp-t1#0' = '{"created_at": "2016-06-03T00:00:36", "updated_at": "2016-06-03T00:02:21",
             "active": "2016-06-03T00:02:21", "block_num": 2000000047, "block_num_created": 2000000012,
             "max_accepted_payout": "9.000 HBD", "percent_hbd": 3000, "allow_votes": true,
             "titles": ["title of pp-t1 r1", "title of pp-t1 r2", "title of pp-t1 r3"],
             "tags": [[1, "pp-tag-r1", false], [1, "pp-cat", false], [2, "pp-tag-r3", false], [2, "pp-cat", false]]}',
      format('%s, pp-t1, edited three times and given comment_options: %s', _run, _edited->'pp-b/pp-t1#0');
    ASSERT _edited->'pp-a/pp-t2#0' = '{"created_at": "2016-06-03T00:00:36", "updated_at": "2016-06-03T00:00:36",
             "active": "2016-06-03T00:00:36", "block_num": 2000000012, "block_num_created": 2000000012,
             "max_accepted_payout": "7.000 HBD", "percent_hbd": 2000, "allow_votes": false,
             "titles": null, "tags": null}',
      format('%s, pp-t2, given comment_options twice: %s', _run, _edited->'pp-a/pp-t2#0');
    FOREACH _key IN ARRAY ARRAY['pp-t3', 'pp-t4', 'pp-t5'] LOOP
      ASSERT _edited->('pp-c/' || _key || '#0') = jsonb_build_object('created_at', '2016-06-03T00:02:15',
               'updated_at', '2016-06-03T00:02:21', 'active', '2016-06-03T00:02:21', 'block_num', 2000000047,
               'block_num_created', 2000000045, 'max_accepted_payout', '1000000.000 HBD', 'percent_hbd', 10000,
               'allow_votes', true,
               'titles', jsonb_build_array('title of ' || _key || ' r0', 'title of ' || _key || ' r1',
                 'title of ' || _key || ' r2'),
               'tags', '[[1, "pp-tag-r0", true], [1, "pp-cat", true], [2, "pp-tag-r2", false], [2, "pp-cat", false]]'::JSONB),
        format('%s, %s, created and edited twice: %s', _run, _key, _edited->('pp-c/' || _key || '#0'));
    END LOOP;
  END LOOP;

  IF _installed IS DISTINCT FROM _single THEN
    RAISE EXCEPTION E'the posts phase in partitions, foreign keys as installed, differs from process_posts_from_staging:\n%', pg_temp.pp_diff(_installed, _single);
  END IF;
  IF _partitioned IS DISTINCT FROM _single THEN
    RAISE EXCEPTION E'the posts phase in partitions differs from process_posts_from_staging:\n%', pg_temp.pp_diff(_partitioned, _single);
  END IF;
  ASSERT current_setting('pp.four_parts')::INT = 4, format('prepare_posts_partitions returned %s', current_setting('pp.four_parts'));
  IF _four IS DISTINCT FROM _single THEN
    RAISE EXCEPTION E'the posts phase in four partitions differs from process_posts_from_staging:\n%', pg_temp.pp_diff(_four, _single);
  END IF;

  -- each partition's posts inserted once: the replay skips partition 1 and inserts the others'
  ASSERT _replay_applied[2] = 0
         AND current_setting('pp.first_applied')::INT + _replay_applied[1] + _replay_applied[3]
             = (SELECT sum(a) FROM unnest(_applied) a),
    format('the replay applied %s after partition 1 had applied %s', _replay_applied, current_setting('pp.first_applied'));
  IF _replayed IS DISTINCT FROM _single THEN
    RAISE EXCEPTION E'the replayed posts phase in partitions differs from process_posts_from_staging:\n%', pg_temp.pp_diff(_replayed, _single);
  END IF;

  -- partitions committed under an older version applied again, every post inserted once more
  ASSERT current_setting('pp.stale_parts')::INT = 3,
    format('a replay by another version keeps the partitions the batch was prepared with, got %s', current_setting('pp.stale_parts'));
  ASSERT (SELECT sum(a) FROM unnest(_stale_applied) a) = (SELECT sum(a) FROM unnest(_applied) a),
    format('the replay by another version applied %s, a first run %s', _stale_applied, _applied);
  ASSERT current_setting('pp.stale_restamped')::BOOLEAN, 'the replay by another version left the batch''s version';
  IF _stale IS DISTINCT FROM _single THEN
    RAISE EXCEPTION E'the posts phase in partitions, replayed after partitions committed under an older version, differs from process_posts_from_staging:\n%', pg_temp.pp_diff(_stale, _single);
  END IF;

  -- with the same version the committed partitions are not applied again: what they left stays
  ASSERT current_setting('pp.kept_applied')::INT[] = ARRAY[0, 0, 0],
    format('the replay by the same version applied %s after every partition had committed', current_setting('pp.kept_applied'));
  ASSERT _kept->'posts' IS DISTINCT FROM _single->'posts',
    'the replay by the same version applied committed partitions again';

  ASSERT current_setting('pp.restarted_parts')::INT = 2,
    format('a batch whose ids were not drawn yet takes the partitions of the replay, got %s', current_setting('pp.restarted_parts'));
  IF _restarted IS DISTINCT FROM _single THEN
    RAISE EXCEPTION E'the posts phase in partitions, started over after its pairs were looked up, differs from process_posts_from_staging:\n%', pg_temp.pp_diff(_restarted, _single);
  END IF;

  ASSERT current_setting('pp.drawn_parts')::INT = 3,
    format('a replay keeps the partitions the batch''s ids were drawn with, got %s', current_setting('pp.drawn_parts'));
  IF _drawn IS DISTINCT FROM _single THEN
    RAISE EXCEPTION E'the posts phase in partitions, started over after its ids were drawn, differs from process_posts_from_staging:\n%', pg_temp.pp_diff(_drawn, _single);
  END IF;
END
$$;

ROLLBACK;
