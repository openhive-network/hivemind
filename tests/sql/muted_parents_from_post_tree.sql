-- propagate_all_muted_parents, marking the descendants prepare_posts_children collected
-- from its post tree, marks the same posts, with the same muted_reasons and the same
-- count, as the former walk of hive_posts_parent_id_id_idx (copied below as
-- pg_temp.mp_walk_propagation), on nested muted threads. Seeds its own accounts and
-- posts in a transaction it rolls back, so it runs on any installed hivemind schema,
-- including an empty chain:
--
--   psql -v ON_ERROR_STOP=1 -d <hivemind url> -f tests/sql/muted_parents_from_post_tree.sql
--
-- muted_reasons: 1 muted by community moderation, 2 muted otherwise, 4 muted parent.
--
-- mp-a    root, muted by the community
--   mp-a1   reply: marked
--     mp-a2   marked
--       mp-a3   deleted: not marked
--         mp-a4   reply of a deleted post: not marked
--     mp-a1m  muted by the community itself: kept as it is
--       mp-a1m1 marked
--   mp-a5   muted otherwise: marked, reasons 2 | 4
--   mp-a6   already marked: not written again
-- mp-b    root, not muted
--   mp-b1   reply muted by the community
--     mp-b2   marked
--       mp-b3   marked
--   mp-b4   not marked
-- mp-c    root muted by the community, deleted: no seed
--   mp-c1   not marked
-- mp-d    root muted otherwise: no seed
--   mp-d1   not marked

\set ON_ERROR_STOP 1
BEGIN;

INSERT INTO hivemind_app.hive_accounts (id, name, created_at)
SELECT (SELECT max(id) FROM hivemind_app.hive_accounts) + 1, 'mp-author', '2016-06-01';
INSERT INTO hivemind_app.hive_category_data (category) VALUES ('mp-cat');

CREATE TEMP TABLE mp_posts (permlink TEXT, id INT, parent TEXT, depth INT, is_muted BOOLEAN, muted_reasons INT, counter_deleted INT);
INSERT INTO mp_posts
SELECT t.permlink, nextval(pg_get_serial_sequence('hivemind_app.hive_posts', 'id')), t.parent, t.depth, t.is_muted, t.muted_reasons, t.counter_deleted
FROM (VALUES
  ('mp-a',    NULL,     0, TRUE,  1, 0),
  ('mp-a1',   'mp-a',   1, FALSE, 0, 0),
  ('mp-a2',   'mp-a1',  2, FALSE, 0, 0),
  ('mp-a3',   'mp-a2',  3, FALSE, 0, 1),
  ('mp-a4',   'mp-a3',  4, FALSE, 0, 0),
  ('mp-a1m',  'mp-a1',  2, TRUE,  1, 0),
  ('mp-a1m1', 'mp-a1m', 3, FALSE, 0, 0),
  ('mp-a5',   'mp-a',   1, TRUE,  2, 0),
  ('mp-a6',   'mp-a',   1, TRUE,  4, 0),
  ('mp-b',    NULL,     0, FALSE, 0, 0),
  ('mp-b1',   'mp-b',   1, TRUE,  1, 0),
  ('mp-b2',   'mp-b1',  2, FALSE, 0, 0),
  ('mp-b3',   'mp-b2',  3, FALSE, 0, 0),
  ('mp-b4',   'mp-b',   1, FALSE, 0, 0),
  ('mp-c',    NULL,     0, TRUE,  1, 1),
  ('mp-c1',   'mp-c',   1, FALSE, 0, 0),
  ('mp-d',    NULL,     0, TRUE,  2, 0),
  ('mp-d1',   'mp-d',   1, FALSE, 0, 0)
) AS t(permlink, parent, depth, is_muted, muted_reasons, counter_deleted)
ORDER BY t.depth, t.permlink;

INSERT INTO hivemind_app.hive_permlink_data (permlink) SELECT permlink FROM mp_posts;

WITH RECURSIVE roots AS (
  SELECT mp.permlink, mp.id AS root_id FROM mp_posts mp WHERE mp.parent IS NULL
  UNION ALL
  SELECT mp.permlink, r.root_id FROM mp_posts mp JOIN roots r ON r.permlink = mp.parent
)
INSERT INTO hivemind_app.hive_posts (id, root_id, parent_id, author_id, permlink_id, category_id, created_at, depth,
                                     block_num, block_num_created, is_muted, muted_reasons, counter_deleted)
SELECT mp.id, r.root_id, COALESCE(parent.id, 0),
  (SELECT id FROM hivemind_app.hive_accounts WHERE name = 'mp-author'),
  hpd.id,
  (SELECT id FROM hivemind_app.hive_category_data WHERE category = 'mp-cat'),
  '2016-06-01', mp.depth, 1, 1, mp.is_muted, mp.muted_reasons, mp.counter_deleted
FROM mp_posts mp
JOIN roots r ON r.permlink = mp.permlink
JOIN hivemind_app.hive_permlink_data hpd ON hpd.permlink = mp.permlink
LEFT JOIN mp_posts parent ON parent.permlink = mp.parent
ORDER BY mp.id;

-- The former propagate_all_muted_parents, which walked hive_posts_parent_id_id_idx.
CREATE FUNCTION pg_temp.mp_walk_propagation() RETURNS INT LANGUAGE plpgsql AS $$
DECLARE
  _level INT[];
  _descendants INT[] := '{}';
  _count INT;
BEGIN
  _level := ARRAY(
    SELECT hp.id FROM hivemind_app.hive_posts hp
    WHERE hp.is_muted = true AND hp.muted_reasons & 1 = 1 AND hp.counter_deleted = 0
  );
  WHILE cardinality(_level) > 0 LOOP
    _level := ARRAY(
      SELECT child.id FROM hivemind_app.hive_posts child
      WHERE child.parent_id = ANY(_level) AND child.counter_deleted = 0
    );
    _descendants := _descendants || _level;
  END LOOP;

  UPDATE hivemind_app.hive_posts hp
  SET is_muted = true, muted_reasons = hp.muted_reasons | 4
  WHERE hp.id = ANY(_descendants)
    AND hp.muted_reasons & 1 = 0
    AND (hp.is_muted = false OR hp.muted_reasons & 4 = 0);
  GET DIAGNOSTICS _count = ROW_COUNT;
  RETURN _count;
END;
$$;

CREATE TEMP VIEW mp_state AS
SELECT mp.permlink, hp.is_muted, hp.muted_reasons
FROM mp_posts mp JOIN hivemind_app.hive_posts hp ON hp.id = mp.id;

CREATE TEMP TABLE mp_counts (run TEXT, updated INT);

-- The former walk.
INSERT INTO mp_counts SELECT 'walk', pg_temp.mp_walk_propagation();
CREATE TEMP TABLE mp_walk AS SELECT * FROM mp_state;

-- Back to the seeded state, then the post tree's propagation, as finalization runs it.
UPDATE hivemind_app.hive_posts hp SET is_muted = mp.is_muted, muted_reasons = mp.muted_reasons
FROM mp_posts mp WHERE hp.id = mp.id;
DO $$ BEGIN PERFORM hivemind_app.prepare_posts_children(); END $$;
INSERT INTO mp_counts SELECT 'tree', hivemind_app.propagate_all_muted_parents();
CREATE TEMP TABLE mp_tree AS SELECT * FROM mp_state;

DO $$
DECLARE
  _bad TEXT;
BEGIN
  -- The walk's result is the one the fixture describes, so the comparison below compares something.
  SELECT string_agg(format('%s: %s', w.permlink, row(w.is_muted, w.muted_reasons)), '; ' ORDER BY w.permlink)
  INTO _bad
  FROM mp_walk w
  JOIN (VALUES
    ('mp-a', TRUE, 1), ('mp-a1', TRUE, 4), ('mp-a2', TRUE, 4), ('mp-a3', FALSE, 0), ('mp-a4', FALSE, 0),
    ('mp-a1m', TRUE, 1), ('mp-a1m1', TRUE, 4), ('mp-a5', TRUE, 6), ('mp-a6', TRUE, 4),
    ('mp-b', FALSE, 0), ('mp-b1', TRUE, 1), ('mp-b2', TRUE, 4), ('mp-b3', TRUE, 4), ('mp-b4', FALSE, 0),
    ('mp-c', TRUE, 1), ('mp-c1', FALSE, 0), ('mp-d', TRUE, 2), ('mp-d1', FALSE, 0)
  ) AS e(permlink, is_muted, muted_reasons) ON e.permlink = w.permlink
  WHERE (w.is_muted, w.muted_reasons) IS DISTINCT FROM (e.is_muted, e.muted_reasons);
  IF _bad IS NOT NULL THEN
    RAISE EXCEPTION 'the former walk: %', _bad;
  END IF;

  SELECT string_agg(format('%s: walk %s, tree %s', w.permlink, row(w.is_muted, w.muted_reasons), row(t.is_muted, t.muted_reasons)),
                    '; ' ORDER BY w.permlink)
  INTO _bad
  FROM mp_walk w JOIN mp_tree t ON t.permlink = w.permlink
  WHERE (w.is_muted, w.muted_reasons) IS DISTINCT FROM (t.is_muted, t.muted_reasons);
  IF _bad IS NOT NULL THEN
    RAISE EXCEPTION 'the post tree''s propagation differs from the former walk: %', _bad;
  END IF;
  IF (SELECT updated FROM mp_counts WHERE run = 'tree') != (SELECT updated FROM mp_counts WHERE run = 'walk') THEN
    RAISE EXCEPTION 'the post tree''s propagation updated % posts, the former walk %',
      (SELECT updated FROM mp_counts WHERE run = 'tree'), (SELECT updated FROM mp_counts WHERE run = 'walk');
  END IF;
  IF EXISTS (SELECT 1 FROM hivemind_app.__muted_descendants) THEN
    RAISE EXCEPTION 'propagate_all_muted_parents left __muted_descendants filled';
  END IF;
END;
$$;

-- Run again over its own result, as a finalization restarted before its completion marker does: it marks nothing more.
DO $$
DECLARE
  _count INT;
BEGIN
  PERFORM hivemind_app.prepare_posts_children();
  _count := hivemind_app.propagate_all_muted_parents();
  IF _count != 0 THEN
    RAISE EXCEPTION 'a rerun updated % posts', _count;
  END IF;
  IF EXISTS (SELECT 1 FROM mp_state s JOIN mp_tree t USING (permlink)
             WHERE (s.is_muted, s.muted_reasons) IS DISTINCT FROM (t.is_muted, t.muted_reasons)) THEN
    RAISE EXCEPTION 'a rerun changed the marked posts';
  END IF;
END;
$$;

ROLLBACK;
