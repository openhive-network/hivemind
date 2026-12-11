DROP FUNCTION IF EXISTS hivemind_app.update_feed_cache(in _from_block_num INTEGER, in _to_block_num INTEGER);
CREATE OR REPLACE FUNCTION hivemind_app.update_feed_cache(in _from_block_num INTEGER, in _to_block_num INTEGER)
RETURNS void
LANGUAGE 'plpgsql'
VOLATILE
-- A generic plan of either insert, with the block range unknown, walks all of hive_posts
-- (hive_reblogs). The plan cache can settle on it for good on a long-lived connection whose
-- earlier calls ran while hive_posts lacked its block_num index, since it keeps comparing the
-- generic plan with those calls' full-walk costs. Planning every call with its range keeps the
-- block_num index scans.
SET plan_cache_mode = force_custom_plan
AS $BODY$
BEGIN
    INSERT INTO
      hivemind_app.hive_feed_cache (account_id, post_id, created_at, block_num)
    SELECT
      hp.author_id, hp.id, hp.created_at, hp.block_num
    FROM
      hivemind_app.hive_posts hp
    WHERE hp.depth = 0 AND hp.counter_deleted = 0 AND ((_from_block_num IS NULL AND _to_block_num IS NULL) OR (hp.block_num BETWEEN _from_block_num AND _to_block_num))
    ON CONFLICT DO NOTHING;

    INSERT INTO
      hivemind_app.hive_feed_cache (account_id, post_id, created_at, block_num)
    SELECT
      hr.blogger_id, hr.post_id, hr.created_at, hr.block_num
    FROM
      hivemind_app.hive_reblogs hr
    WHERE (_from_block_num IS NULL AND _to_block_num IS NULL) OR (hr.block_num BETWEEN _from_block_num AND _to_block_num)
    ON CONFLICT DO NOTHING;
END
$BODY$;

