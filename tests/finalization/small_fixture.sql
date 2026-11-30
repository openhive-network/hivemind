-- A small synced hivemind for tests/finalization/test_finalization_equality.py, on a database with
-- hivemind installed and nothing synced (the test stack's HAF testnet after .aidev/run-checks.sh's
-- install), as the hivemind role. small_fixture_drop.sql removes its rows.
--
-- 3,000 posts (one in five top-level, the rest replies to one of the 400 posts before them, every
-- 97th deleted, every third of the oldest thousand paid out) by 80 accounts, about 6,000 votes,
-- the replies' reputation-scored notifications, reblogs, mutes and reputations, all derived from
-- the post id by hashint4, so every run builds the same rows. What the test guards, it covers:
-- - post ids 1 .. 3000 with no gap, so every recompute range starts and ends on a post, most of them
--   voted and with replies, which make them stale in the pre-finalization state;
-- - replies whose parent lies in another recompute range;
-- - votes inserted in an order unrelated to (post_id, voter_id), positive, negative and zero,
--   effective or not, some on deleted posts, the first of each post large enough for a vote
--   notification;
-- - top-level posts among the newest and the oldest ids, with post data, for the last batch's new
--   and replaced bodies;
-- - reply notifications from sources with no reputation, a high one and one low enough to be cut,
--   all scored stale, and mutes that clear some notifications and vote notifications.

DO $$
DECLARE
  -- The block of post i is 10 * i: hivemind's head lies just past the newest post.
  __head CONSTANT INT := 30100;
  __posts CONSTANT INT := 3000;
  __first_account CONSTANT INT := 1000;
  __accounts CONSTANT INT := 80;
  __start CONSTANT TIMESTAMP := '2026-06-01 00:00:00';
  __parent INT;
  __depth SMALLINT;
  __root INT;
BEGIN
  INSERT INTO hivemind_app.hive_accounts (id, name, created_at)
  SELECT a, 'fe-account-' || a, __start - INTERVAL '1 day'
  FROM generate_series(__first_account, __first_account + __accounts - 1) a;

  INSERT INTO hivemind_app.hive_permlink_data (id, permlink)
  SELECT i, 'fe-post-' || i FROM generate_series(1, __posts) i;

  FOR __i IN 1 .. __posts LOOP
    IF __i <= 40 OR __i % 5 = 0 THEN
      __parent := 0;
      __depth := 0;
      __root := __i;
    ELSE
      __parent := __i - 1 - abs(hashint4(__i * 7)::BIGINT) % LEAST(__i - 1, 400);
      SELECT hp.depth + 1, hp.root_id INTO __depth, __root FROM hivemind_app.hive_posts hp WHERE hp.id = __parent;
    END IF;
    INSERT INTO hivemind_app.hive_posts (
      id, root_id, parent_id, author_id, permlink_id, category_id, created_at, depth, counter_deleted,
      is_paidout, payout, pending_payout, block_num, block_num_created
    )
    VALUES (
      __i, __root, __parent, __first_account + abs(hashint4(__i * 3)::BIGINT) % __accounts, __i, 0,
      __start + __i * INTERVAL '30 seconds', __depth, CASE WHEN __i % 97 = 0 THEN 1 ELSE 0 END,
      __i < 1000 AND __i % 3 = 0,
      CASE WHEN __i < 1000 AND __i % 3 = 0 THEN 1 + abs(hashint4(__i * 11)::BIGINT) % 50000 / 1000.0 ELSE 0 END,
      CASE WHEN __i < 1000 AND __i % 3 = 0 THEN 0 ELSE 1 + abs(hashint4(__i * 11)::BIGINT) % 50000 / 1000.0 END,
      10 * __i, 10 * __i
    );
  END LOOP;
  PERFORM setval(pg_get_serial_sequence('hivemind_app.hive_posts', 'id'), __posts);
  PERFORM setval(pg_get_serial_sequence('hivemind_app.hive_permlink_data', 'id'), __posts);

  INSERT INTO hivemind_app.hive_post_data (id, title, body, json)
  SELECT hp.id,
         CASE WHEN hp.depth = 0 THEN 'Finalization fixture post ' || hp.id ELSE '' END,
         'fixture body ' || hp.id || ' about topic' || hp.id % 50 || ' and theme' || hp.id % 7,
         '{}'
  FROM hivemind_app.hive_posts hp
  WHERE hp.id != 0;

  -- Up to 4 votes a post, from distinct voters, in an order unrelated to (post_id, voter_id).
  INSERT INTO hivemind_app.hive_votes (
    post_id, voter_id, author_id, permlink_id, weight, rshares, vote_percent, last_update, block_num, is_effective
  )
  SELECT v.post_id, v.voter_id, v.author_id, v.permlink_id, abs(v.rshares) / 1000, v.rshares,
         CASE WHEN v.rshares < 0 THEN -10000 ELSE 10000 END, v.last_update, v.block_num, v.slot != 3
  FROM (
    SELECT hp.id AS post_id,
           __first_account + (abs(hashint4(hp.id * 17)::BIGINT) + 7 * s.slot) % __accounts AS voter_id,
           hp.author_id, hp.permlink_id, s.slot,
           CASE s.slot
             WHEN 0 THEN 100000000000 + abs(hashint4(hp.id * 19)::BIGINT) % 900000000000::BIGINT
             WHEN 1 THEN -(abs(hashint4(hp.id * 23)::BIGINT) % 50000000000::BIGINT)
             WHEN 2 THEN 0
             ELSE abs(hashint4(hp.id * 29)::BIGINT) % 20000000000::BIGINT
           END AS rshares,
           hp.created_at + (s.slot + 1) * INTERVAL '3 seconds' AS last_update,
           hp.block_num + s.slot + 1 AS block_num
    FROM hivemind_app.hive_posts hp
    CROSS JOIN generate_series(0, 3) s(slot)
    WHERE hp.id != 0 AND s.slot < abs(hashint4(hp.id * 13)::BIGINT) % 5
  ) v
  ORDER BY hashint4(v.post_id * 31 + v.slot);

  INSERT INTO hivemind_app.hive_reblogs (blogger_id, post_id, created_at, block_num)
  SELECT __first_account + abs(hashint4(hp.id * 37)::BIGINT) % __accounts, hp.id, hp.created_at + INTERVAL '1 hour',
         hp.block_num + 1200
  FROM hivemind_app.hive_posts hp
  WHERE hp.depth = 0 AND hp.id != 0 AND hp.counter_deleted = 0 AND hp.id % 4 = 0 AND hp.block_num + 1200 <= __head;

  -- Reputations: none for one account in eight, a score of 70 or one cut (-5) for the rest.
  INSERT INTO reptracker_app.account_reputations (account_id, reputation, is_implicit)
  SELECT a, CASE WHEN a % 5 = 0 THEN -10000000000000 ELSE 1000000000000000 END, FALSE
  FROM generate_series(__first_account, __first_account + __accounts - 1) a
  WHERE a % 8 != 0;

  -- The replies' notifications, with scores their sources' reputations do not give.
  INSERT INTO hivemind_app.hive_notification_cache (
    id, block_num, type_id, dst, src, dst_post_id, post_id, created_at, score, community_title, community, payload
  )
  SELECT hivemind_app.notification_id(hp.created_at, CASE WHEN parent.depth = 0 THEN 12 ELSE 13 END, 0),
         hp.block_num, CASE WHEN parent.depth = 0 THEN 12 ELSE 13 END, parent.author_id, hp.author_id,
         parent.id, hp.id, hp.created_at, abs(hashint4(hp.id * 41)::BIGINT) % 60 - 10, '', '', ''
  FROM hivemind_app.hive_posts hp
  JOIN hivemind_app.hive_posts parent ON parent.id = hp.parent_id
  WHERE hp.depth > 0 AND hp.counter_deleted = 0 AND hp.author_id != parent.author_id;

  -- Authors muting a replier and a voter of theirs.
  INSERT INTO hivemind_app.muted (follower, following, block_num)
  SELECT DISTINCT n.dst, n.src, 1
  FROM hivemind_app.hive_notification_cache n
  WHERE n.post_id % 101 = 0
  UNION
  SELECT DISTINCT hv.author_id, hv.voter_id, 1
  FROM hivemind_app.hive_votes hv
  WHERE hv.post_id % 103 = 0 AND hv.rshares >= 100000000000 AND hv.author_id != hv.voter_id;

  UPDATE hafd.contexts SET current_block_num = __head WHERE name = 'hivemind_app';
  UPDATE hivemind_app.hive_state SET last_completed_block_num = __head;
END
$$;

ANALYZE hivemind_app.hive_posts, hivemind_app.hive_votes, hivemind_app.hive_post_data, hivemind_app.hive_notification_cache,
  hivemind_app.hive_reblogs, hivemind_app.muted, reptracker_app.account_reputations;
