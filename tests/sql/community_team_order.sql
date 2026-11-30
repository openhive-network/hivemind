-- A community's team (its mods and up), which flagPost and updateProps notify one member
-- after another, comes in account id order whatever plan reads hive_roles: each member's
-- notification id carries its place in that order as the block's counter. Seeds a
-- community whose role rows lie in the heap in the reverse of account id order and reads
-- them by a sequential scan, which would give that heap order. Seeds its own accounts,
-- community, roles and post in a transaction it rolls back, so it runs on any installed
-- hivemind schema, including an empty chain:
--
--   psql -v ON_ERROR_STOP=1 -d <hivemind url> -f tests/sql/community_team_order.sql

\set ON_ERROR_STOP 1
BEGIN;

INSERT INTO hivemind_app.hive_accounts (id, name, created_at)
SELECT (SELECT max(id) FROM hivemind_app.hive_accounts) + a.n, a.name, '2016-06-01'
FROM unnest(ARRAY['cto-mod1', 'cto-mod2', 'cto-admin', 'cto-author', 'hive-506003']) WITH ORDINALITY AS a(name, n);
INSERT INTO hivemind_app.hive_communities (id, type_id, name, created_at, block_num)
SELECT (SELECT COALESCE(max(id), 0) FROM hivemind_app.hive_communities) + 1, 1, 'hive-506003', '2016-06-01', 1;
-- The owner first, as at the community's creation, then the others from the highest account id down.
INSERT INTO hivemind_app.hive_roles (account_id, community_id, created_at, role_id)
SELECT ha.id, hc.id, '2016-06-01', r.role_id
FROM (VALUES (1, 'hive-506003', 8), (2, 'cto-author', 2), (3, 'cto-admin', 6), (4, 'cto-mod2', 4), (5, 'cto-mod1', 4))
  AS r(n, name, role_id)
JOIN hivemind_app.hive_accounts ha ON ha.name = r.name
CROSS JOIN hivemind_app.hive_communities hc
WHERE hc.name = 'hive-506003'
ORDER BY r.n;

INSERT INTO hivemind_app.hive_permlink_data (permlink) VALUES ('cto-post');
INSERT INTO hivemind_app.hive_category_data (category) VALUES ('hive-506003') ON CONFLICT DO NOTHING;
INSERT INTO hivemind_app.hive_posts (id, root_id, parent_id, author_id, permlink_id, category_id, community_id, created_at, depth, block_num, block_num_created)
SELECT p.id, p.id, 0, (SELECT id FROM hivemind_app.hive_accounts WHERE name = 'cto-author'),
  (SELECT id FROM hivemind_app.hive_permlink_data WHERE permlink = 'cto-post'),
  (SELECT id FROM hivemind_app.hive_category_data WHERE category = 'hive-506003'),
  (SELECT id FROM hivemind_app.hive_communities WHERE name = 'hive-506003'), '2016-06-01', 0, 1, 1
FROM (SELECT nextval(pg_get_serial_sequence('hivemind_app.hive_posts', 'id')) AS id) p;

SET LOCAL enable_indexscan = off;
SET LOCAL enable_indexonlyscan = off;
SET LOCAL enable_bitmapscan = off;

DO $$
DECLARE
  _community_id INT := (SELECT id FROM hivemind_app.hive_communities WHERE name = 'hive-506003');
  _admin INT := (SELECT id FROM hivemind_app.hive_accounts WHERE name = 'cto-admin');
  _author INT := (SELECT id FROM hivemind_app.hive_accounts WHERE name = 'cto-author');
  _heap_order INT[];
  _expected INT[];
  _flag RECORD;
  _props RECORD;
BEGIN
  SELECT array_agg(account_id) INTO _heap_order
  FROM hivemind_app.hive_roles WHERE community_id = _community_id AND role_id >= 4;
  SELECT array_agg(account_id ORDER BY account_id) INTO _expected
  FROM hivemind_app.hive_roles WHERE community_id = _community_id AND role_id >= 4;
  IF _heap_order = _expected THEN
    RAISE EXCEPTION 'the team is read in account id order already (%), so the check measures nothing', _heap_order;
  END IF;

  SELECT * INTO _flag FROM hivemind_app.community_flag_post(_admin, _community_id, _author, 'cto-post', 'hive-506003');
  IF NOT _flag.success THEN
    RAISE EXCEPTION 'community_flag_post failed: %', _flag.error_message;
  END IF;
  IF _flag.team_members IS DISTINCT FROM _expected THEN
    RAISE EXCEPTION 'community_flag_post team: expected %, got %', _expected, _flag.team_members;
  END IF;

  SELECT * INTO _props FROM hivemind_app.update_community_props(_admin, _community_id, '{}'::JSONB);
  IF NOT _props.success THEN
    RAISE EXCEPTION 'update_community_props failed: %', _props.error_message;
  END IF;
  IF _props.team_members IS DISTINCT FROM _expected THEN
    RAISE EXCEPTION 'update_community_props team: expected %, got %', _expected, _props.team_members;
  END IF;
END;
$$;

ROLLBACK;
