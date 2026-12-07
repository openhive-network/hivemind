-- Remove what small_fixture.sql writes, with whatever the finalization and the tests derived from it,
-- leaving the database's hivemind with no post, vote or notification, as an install leaves it.
TRUNCATE TABLE hivemind_app.hive_votes, hivemind_app.hive_feed_cache, hivemind_app.hive_notification_cache,
  hivemind_app.hive_reblogs, hivemind_app.hive_post_data, hivemind_app.hive_mentions, hivemind_app.hive_post_tags,
  hivemind_app.muted, hivemind_app._reputation_rescore_pending;
DELETE FROM hivemind_app.hive_posts WHERE id != 0;
DELETE FROM hivemind_app.hive_permlink_data WHERE id != 0;
DELETE FROM reptracker_app.account_reputations WHERE account_id BETWEEN 1000 AND 1079;
DELETE FROM hivemind_app.hive_accounts WHERE id BETWEEN 1000 AND 1079;
-- What the finalization leaves besides rows: hive_votes marked clustered, the recompute's scratch tables.
ALTER TABLE hivemind_app.hive_votes SET WITHOUT CLUSTER;
DROP TABLE IF EXISTS hivemind_app.__post_children;
DROP TABLE IF EXISTS hivemind_app.__muted_descendants;
