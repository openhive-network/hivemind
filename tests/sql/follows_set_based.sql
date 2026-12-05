-- process_follows_for_blocks against the op-by-op loop it replaced (kept below as
-- pg_temp.process_follows_loop, as of hive/hivemind#603): on the same follow ops and the same
-- lists before them, both must leave the same follows, muted, blacklisted,
-- follow_blacklisted and follow_muted rows, follower counters, mute changes
-- (_batch_mute_changes), follow notification events and returned notifications, and again
-- the same on a replay of the batch. Seeds its own accounts, lists, _batch_queue row and
-- _ops_staging rows in a transaction it rolls back, so it runs on any installed hivemind
-- schema, including an empty chain:
--
--   psql -v ON_ERROR_STOP=1 -d <hivemind url> -f tests/sql/follows_set_based.sql
--
-- The ops (blocks 5,999,998 to 6,000,003, so both sides of the legacy non-array form's
-- 6M limit) cover each skip of the loop (auths, JSON that does not parse, a non-array
-- after 6M, a 'reblog', a wrong length, a follower other than the author, a 'following'
-- neither array nor string), the checks a NULL passes (a JSON null first element, a JSON
-- null author), filtered names (empty, the follower, JSON null), true/false/[] whats,
-- unknown actions, every action and every reset with actions of the follower before and
-- after it, a reset by an account that does not exist yet, and an action naming an
-- account created after its block.

\set ON_ERROR_STOP 1
BEGIN;

SELECT hivemind_app.set_stage_b_handoff(FALSE);

-- fs-late is created at the date of block 6,000,000's ops
INSERT INTO hivemind_app.hive_accounts (id, name, created_at)
SELECT (SELECT max(id) FROM hivemind_app.hive_accounts) + a.n, a.name,
       CASE WHEN a.name = 'fs-late' THEN '2016-06-03 00:00:30'::TIMESTAMP ELSE '2016-06-01' END
FROM unnest(ARRAY['fs-a', 'fs-b', 'fs-c', 'fs-d', 'fs-e', 'fs-f', 'fs-late']) WITH ORDINALITY AS a(name, n);

CREATE TEMP VIEW fs_ids AS SELECT ha.id, ha.name FROM hivemind_app.hive_accounts ha WHERE ha.name LIKE 'fs-%';

-- The lists before the batch: follows and mutes some actions update or delete, and rows
-- the resets clear.
INSERT INTO hivemind_app.follows (follower, following, block_num, follower_name)
SELECT fr.id, fo.id, 100, fr.name
FROM (VALUES ('fs-a', 'fs-b'), ('fs-a', 'fs-c'), ('fs-d', 'fs-f'), ('fs-e', 'fs-a'), ('fs-e', 'fs-b')) l (follower, following)
JOIN fs_ids fr ON fr.name = l.follower JOIN fs_ids fo ON fo.name = l.following;
UPDATE hivemind_app.hive_accounts ha
SET following = (SELECT count(*) FROM hivemind_app.follows f WHERE f.follower = ha.id),
    followers = (SELECT count(*) FROM hivemind_app.follows f WHERE f.following = ha.id)
WHERE ha.name LIKE 'fs-%';
INSERT INTO hivemind_app.muted (follower, following, block_num)
SELECT fr.id, fo.id, 100
FROM (VALUES ('fs-a', 'fs-d'), ('fs-d', 'fs-b'), ('fs-d', 'fs-c'), ('fs-e', 'fs-f')) l (follower, following)
JOIN fs_ids fr ON fr.name = l.follower JOIN fs_ids fo ON fo.name = l.following;
INSERT INTO hivemind_app.follow_muted (follower, following, block_num)
SELECT fr.id, fo.id, 100
FROM (VALUES ('fs-c', 'fs-f'), ('fs-e', 'fs-c')) l (follower, following)
JOIN fs_ids fr ON fr.name = l.follower JOIN fs_ids fo ON fo.name = l.following;
INSERT INTO hivemind_app.blacklisted (follower, following, block_num)
SELECT fr.id, fo.id, 100
FROM (VALUES ('fs-c', 'fs-a'), ('fs-e', 'fs-d')) l (follower, following)
JOIN fs_ids fr ON fr.name = l.follower JOIN fs_ids fo ON fo.name = l.following;
INSERT INTO hivemind_app.follow_blacklisted (follower, following, block_num)
SELECT fr.id, fo.id, 100
FROM (VALUES ('fs-c', 'fs-b'), ('fs-e', 'fs-f')) l (follower, following)
JOIN fs_ids fr ON fr.name = l.follower JOIN fs_ids fo ON fo.name = l.following;

DELETE FROM hivemind_app._batch_queue WHERE first_block = 5999998;
INSERT INTO hivemind_app._batch_queue (first_block, last_block) VALUES (5999998, 6000003);

TRUNCATE hivemind_app._ops_staging;
INSERT INTO hivemind_app._ops_staging (id, block_num, block_date, op_type_id, val)
SELECT o.n, o.block_num, '2016-06-03'::TIMESTAMP + (o.block_num - 5999990) * INTERVAL '3 seconds', 18,
       jsonb_build_object('id', COALESCE(o.id, 'follow'), 'required_auths', COALESCE(o.ra, '[]'),
                          'required_posting_auths', COALESCE(o.rpa, jsonb_build_array(o.auth)), 'json', o.json)
FROM (VALUES
    -- legacy non-array: before 6M taken as ['follow', data], after it skipped
    (1, 5999998, 'fs-a', '{"follower":"fs-a","following":"fs-b","what":["blog"]}', NULL::JSONB, NULL::JSONB, NULL),
    (2, 6000001, 'fs-a', '{"follower":"fs-a","following":"fs-e","what":["blog"]}', NULL, NULL, NULL),
    -- names filtered: empty, the follower, JSON null; fs-late does not exist by block 5,999,999
    (3, 5999998, 'fs-a', '["follow",{"follower":"fs-a","following":["fs-e","","fs-a","fs-f",null],"what":["blog"]}]', NULL, NULL, NULL),
    (4, 5999999, 'fs-a', '["follow",{"follower":"fs-a","following":["fs-late","fs-c"],"what":[]}]', NULL, NULL, NULL),
    (5, 5999999, 'fs-a', '["follow",{"follower":"fs-a","following":"fs-d","what":[false]}]', NULL, NULL, NULL),
    (6, 5999999, 'fs-b', '["follow",{"follower":"fs-b","following":"fs-a","what":["ignore"]}]', NULL, NULL, NULL),
    (7, 6000000, 'fs-a', '["follow",{"follower":"fs-a","following":"fs-late","what":["blog"]}]', NULL, NULL, NULL),
    -- skipped: JSON that does not parse, a follower other than the author, a 'reblog', a
    -- wrong length, a numeric 'following', auths, a missing 'what', a non-array 'what',
    -- a missing 'json'
    (8, 5999999, 'fs-b', '["follow",{"follower":', NULL, NULL, NULL),
    (9, 5999999, 'fs-c', '["follow",{"follower":"fs-b","following":"fs-e","what":["blog"]}]', NULL, NULL, NULL),
    (10, 5999999, 'fs-c', '["reblog",{"account":"fs-c","author":"fs-a","permlink":"p"}]', NULL, NULL, NULL),
    (11, 5999999, 'fs-c', '["follow",{"follower":"fs-c","following":"fs-e","what":["blog"]},1]', NULL, NULL, NULL),
    (12, 5999999, 'fs-c', '["follow",{"follower":"fs-c","following":5,"what":["blog"]}]', NULL, NULL, NULL),
    (13, 5999999, 'fs-c', '["follow",{"follower":"fs-c","following":"fs-e","what":["blog"]}]', '["fs-c"]', NULL, NULL),
    (14, 5999999, 'fs-c', '["follow",{"follower":"fs-c","following":"fs-e","what":["blog"]}]', NULL, '["fs-c","fs-b"]', NULL),
    (15, 5999999, 'fs-c', '["follow",{"follower":"fs-c","following":"fs-e"}]', NULL, NULL, NULL),
    (16, 5999999, 'fs-c', '["follow",{"follower":"fs-c","following":"fs-e","what":"blog"}]', NULL, NULL, NULL),
    (17, 5999999, 'fs-c', NULL, NULL, NULL, NULL),
    (18, 5999999, 'fs-c', '["follow",{"follower":"fs-c","following":"fs-e","what":["blog"]}]', NULL, NULL, 'notify'),
    -- a JSON null first element and a JSON null author pass
    (19, 5999999, 'fs-c', '[null,{"follower":"fs-c","following":"fs-a","what":["blog"]}]', NULL, NULL, NULL),
    (20, 5999999, NULL, '["follow",{"follower":"fs-b","following":"fs-f","what":["blog"]}]', NULL, '[null]', NULL),
    -- unknown actions, one LIKE 'reset_%'
    (21, 5999999, 'fs-c', '["follow",{"follower":"fs-c","following":"fs-e","what":["resetXlist"]}]', NULL, NULL, NULL),
    (22, 5999999, 'fs-c', '["follow",{"follower":"fs-c","following":"fs-e","what":[{"x":1}]}]', NULL, NULL, NULL),
    -- every list action
    (23, 5999999, 'fs-c', '["follow",{"follower":"fs-c","following":["fs-d","fs-e"],"what":["blacklist"]}]', NULL, NULL, NULL),
    (24, 6000000, 'fs-c', '["follow",{"follower":"fs-c","following":"fs-a","what":["unblacklist"]}]', NULL, NULL, NULL),
    (25, 5999999, 'fs-c', '["follow",{"follower":"fs-c","following":["fs-d","fs-a"],"what":["follow_blacklist"]}]', NULL, NULL, NULL),
    (26, 6000000, 'fs-c', '["follow",{"follower":"fs-c","following":"fs-b","what":["unfollow_blacklist"]}]', NULL, NULL, NULL),
    (27, 5999999, 'fs-c', '["follow",{"follower":"fs-c","following":["fs-d","fs-a"],"what":["follow_muted"]}]', NULL, NULL, NULL),
    (28, 6000000, 'fs-c', '["follow",{"follower":"fs-c","following":"fs-f","what":["unfollow_muted"]}]', NULL, NULL, NULL),
    (29, 5999999, 'fs-b', '["follow",{"follower":"fs-b","following":"fs-c","what":["follow"]}]', NULL, NULL, NULL),
    (30, 6000000, 'fs-b', '["follow",{"follower":"fs-b","following":"fs-c","what":[true]}]', NULL, NULL, NULL),
    (31, 6000001, 'fs-b', '["follow",{"follower":"fs-b","following":"fs-c","what":["blog"]}]', NULL, NULL, NULL),
    -- resets, with the follower's actions before and after them
    (32, 6000000, 'fs-d', '["follow",{"follower":"fs-d","following":["fs-a","fs-b"],"what":["blog"]}]', NULL, NULL, NULL),
    (33, 6000000, 'fs-d', '["follow",{"follower":"fs-d","following":"fs-e","what":["ignore"]}]', NULL, NULL, NULL),
    (34, 6000001, 'fs-d', '["follow",{"follower":"fs-d","following":"","what":["reset_following_list"]}]', NULL, NULL, NULL),
    (35, 6000001, 'fs-d', '["follow",{"follower":"fs-d","following":"","what":["reset_muted_list"]}]', NULL, NULL, NULL),
    (36, 6000002, 'fs-d', '["follow",{"follower":"fs-d","following":["fs-c","fs-late"],"what":["blog"]}]', NULL, NULL, NULL),
    (37, 6000002, 'fs-d', '["follow",{"follower":"fs-d","following":"fs-a","what":["ignore"]}]', NULL, NULL, NULL),
    (38, 6000001, 'fs-c', '["follow",{"follower":"fs-c","following":"","what":["reset_blacklist"]}]', NULL, NULL, NULL),
    (39, 6000001, 'fs-c', '["follow",{"follower":"fs-c","following":"","what":["reset_follow_blacklist"]}]', NULL, NULL, NULL),
    (40, 6000001, 'fs-c', '["follow",{"follower":"fs-c","following":"","what":["reset_follow_muted_list"]}]', NULL, NULL, NULL),
    (41, 6000002, 'fs-c', '["follow",{"follower":"fs-c","following":"fs-b","what":["follow_muted"]}]', NULL, NULL, NULL),
    (42, 6000002, 'fs-c', '["follow",{"follower":"fs-c","following":"fs-e","what":["blacklist"]}]', NULL, NULL, NULL),
    (43, 6000000, 'fs-e', '["follow",{"follower":"fs-e","following":["fs-c","fs-d"],"what":["blog"]}]', NULL, NULL, NULL),
    (44, 6000000, 'fs-e', '["follow",{"follower":"fs-e","following":"fs-c","what":["follow_muted"]}]', NULL, NULL, NULL),
    (45, 6000002, 'fs-e', '["follow",{"follower":"fs-e","following":"","what":["reset_all_lists"]}]', NULL, NULL, NULL),
    (46, 6000003, 'fs-e', '["follow",{"follower":"fs-e","following":"fs-f","what":["ignore"]}]', NULL, NULL, NULL),
    -- fs-late does not exist by block 5,999,999, but does by 6,000,001
    (47, 5999999, 'fs-late', '["follow",{"follower":"fs-late","following":"","what":["reset_all_lists"]}]', NULL, NULL, NULL),
    (48, 6000001, 'fs-late', '["follow",{"follower":"fs-late","following":"fs-a","what":["blog"]}]', NULL, NULL, NULL),
    (49, 6000003, 'fs-late', '["follow",{"follower":"fs-late","following":"","what":["reset_muted_list"]}]', NULL, NULL, NULL),
    (50, 6000003, 'fs-late', '["follow",{"follower":"fs-late","following":"fs-b","what":["ignore"]}]', NULL, NULL, NULL)
) o (n, block_num, auth, json, ra, rpa, id);

-- The follows phase as of hive/hivemind#603, an op-by-op PL/pgSQL loop.
CREATE FUNCTION pg_temp.process_follows_loop(
    _first_block INT, _last_block INT
) RETURNS SETOF hivemind_app.follow_notification
AS $function$
DECLARE
    rec RECORD;
    _val JSONB;
    _inner_json JSONB;
    _data JSONB;
    _auth_account TEXT;
    _follower_name TEXT;
    _following_raw JSONB;
    _what_action TEXT;
    _follower_id INT;
    _following_name TEXT;
    _following_id INT;
    _following_arr TEXT[];
    _i INT;
    _op_seq BIGINT := 0;
    -- A replay of a batch whose follows phase committed keeps the mute changes it
    -- recorded: the lists now hold the state after them.
    _record_mutes BOOLEAN := NOT EXISTS (SELECT 1 FROM hivemind_app._batch_queue
                                         WHERE first_block = _first_block AND follows_applied);
BEGIN
    -- The events of the last follows phase are read by its notification flush, which runs
    -- before the next follows phase.
    DELETE FROM hivemind_app._follow_notification_events;

    CREATE TEMP TABLE IF NOT EXISTS _follow_notifications (
        follower_name TEXT,
        following_name TEXT,
        block_num INT,
        op_seq BIGINT
    ) ON COMMIT DROP;

    -- Temp table for collecting parsed follow actions (Phase 1 output)
    CREATE TEMP TABLE IF NOT EXISTS _follow_actions (
        follower_name TEXT NOT NULL,
        following_name TEXT NOT NULL,
        action TEXT NOT NULL,  -- 'follow','ignore','','blacklist','unblacklist','follow_blacklist','unfollow_blacklist','follow_muted','unfollow_muted'
        block_num INT NOT NULL,
        op_seq BIGINT NOT NULL,  -- global ordering to deduplicate within batch
        accounts_until TIMESTAMP NOT NULL
    ) ON COMMIT DROP;
    TRUNCATE _follow_actions;

    -- Every action on the muted (list 1) and follow_muted (list 2) lists, in order, for
    -- record_batch_mute_changes; a reset is a row without a following.
    CREATE TEMP TABLE IF NOT EXISTS _mute_actions (
        list SMALLINT NOT NULL,
        follower_name TEXT NOT NULL,
        following_name TEXT,
        following_id INT,
        block_num INT NOT NULL,
        op_seq BIGINT NOT NULL,
        is_set BOOLEAN NOT NULL,
        accounts_until TIMESTAMP NOT NULL
    ) ON COMMIT DROP;
    TRUNCATE _mute_actions;

    -- ========== PHASE 1: Parse JSON and collect actions ==========
    -- The batch's operations as Stage B reads them (_ops_staging_b), not the context's
    -- operations_view, which the next batch's iteration recreates while pipelined massive
    -- sync runs this.
    -- An action sees the accounts that exist at the end of its own block, as live sync does
    -- whatever the batch: the ops of block b, account creations included, carry the date of
    -- block b - 1 (load_ops_staging), which is hive_accounts.created_at of an account created
    -- in b, and blocks are dated strictly in order. Pipelined massive sync runs this after
    -- the next batch's Stage A has registered that batch's accounts.
    FOR rec IN
        SELECT
            s.id AS op_id,
            s.block_num,
            s.block_date AS accounts_until,
            s.val
        FROM hivemind_app._ops_staging_b s
        WHERE s.block_num BETWEEN _first_block AND _last_block
          AND s.op_type_id = 18
          AND s.val->>'id' = 'follow'
        ORDER BY s.id
    LOOP
        _val := rec.val;

        -- Auth validation: required_auths must be empty, required_posting_auths must have exactly 1
        IF jsonb_array_length(COALESCE(_val->'required_auths', '[]'::jsonb)) != 0 THEN
            CONTINUE;
        END IF;
        IF jsonb_array_length(COALESCE(_val->'required_posting_auths', '[]'::jsonb)) != 1 THEN
            CONTINUE;
        END IF;
        _auth_account := _val->'required_posting_auths'->>0;

        -- Parse inner JSON (double-encoded: the 'json' field is a JSON string)
        BEGIN
            _inner_json := (_val->>'json')::jsonb;
        EXCEPTION WHEN OTHERS THEN
            CONTINUE;  -- Invalid JSON, skip
        END;

        -- Legacy compat: if not array and block < 6M, wrap as ['follow', data]
        IF jsonb_typeof(_inner_json) != 'array' THEN
            IF rec.block_num < 6000000 THEN
                _inner_json := jsonb_build_array('follow', _inner_json);
            ELSE
                CONTINUE;
            END IF;
        END IF;

        -- Must be array of length 2
        IF jsonb_array_length(_inner_json) != 2 THEN
            CONTINUE;
        END IF;

        -- First element must be 'follow' (skip 'reblog' — handled by Python)
        IF _inner_json->>0 != 'follow' THEN
            CONTINUE;
        END IF;

        -- Second element must be an object
        _data := _inner_json->1;
        IF jsonb_typeof(_data) != 'object' THEN
            CONTINUE;
        END IF;

        -- Must have 'follower', 'following', 'what' keys; 'what' must be array
        IF NOT (_data ? 'follower' AND _data ? 'following' AND _data ? 'what') THEN
            CONTINUE;
        END IF;
        IF jsonb_typeof(_data->'what') != 'array' THEN
            CONTINUE;
        END IF;

        _what_action := COALESCE(_data->'what'->>0, '');
        -- PostgreSQL ->> converts boolean false/true to text 'false'/'true';
        -- normalize to '' (= unfollow/unmute) to match Python's `False or '' → ''`.
        IF _what_action IN ('false', 'true') THEN
            _what_action := '';
        END IF;
        _follower_name := _data->>'follower';

        -- Follower must match auth account
        IF _follower_name IS NULL OR _follower_name = '' OR _follower_name != _auth_account THEN
            CONTINUE;
        END IF;

        -- Handle reset actions immediately (they're rare and affect all rows for a follower)
        -- These need follower_id resolved upfront; non-reset actions defer to Phase 2 bulk JOIN
        IF _what_action LIKE 'reset_%' THEN
            SELECT id INTO _follower_id FROM hivemind_app.hive_accounts
            WHERE name = _follower_name AND created_at <= rec.accounts_until;
            IF _follower_id IS NULL THEN
                CONTINUE;
            END IF;
        END IF;

        IF _what_action = 'reset_blacklist' THEN
            PERFORM hivemind_app.reset_blacklisted(
                ARRAY[ROW(_follower_id, NULL, rec.block_num)::hivemind_app.blacklist_ids]);
            DELETE FROM _follow_actions WHERE follower_name = _follower_name
                AND action IN ('blacklist', 'unblacklist');
            CONTINUE;
        ELSIF _what_action = 'reset_following_list' THEN
            PERFORM hivemind_app.reset_follows(
                ARRAY[ROW(_follower_id, NULL, rec.block_num)::hivemind_app.follow_ids]);
            DELETE FROM _follow_actions WHERE follower_name = _follower_name
                AND action IN ('blog', 'follow');
            CONTINUE;
        ELSIF _what_action = 'reset_muted_list' THEN
            _op_seq := _op_seq + 1;
            PERFORM hivemind_app.record_mute_reset(1::SMALLINT, _follower_name, _follower_id, rec.block_num, _op_seq, rec.accounts_until);
            PERFORM hivemind_app.reset_muted(
                ARRAY[ROW(_follower_id, NULL, rec.block_num)::hivemind_app.mute_ids]);
            DELETE FROM _follow_actions WHERE follower_name = _follower_name
                AND action = 'ignore';
            CONTINUE;
        ELSIF _what_action = 'reset_follow_blacklist' THEN
            PERFORM hivemind_app.reset_follow_blacklisted(
                ARRAY[ROW(_follower_id, NULL, rec.block_num)::hivemind_app.follow_blacklist_ids]);
            DELETE FROM _follow_actions WHERE follower_name = _follower_name
                AND action IN ('follow_blacklist', 'unfollow_blacklist');
            CONTINUE;
        ELSIF _what_action = 'reset_follow_muted_list' THEN
            _op_seq := _op_seq + 1;
            PERFORM hivemind_app.record_mute_reset(2::SMALLINT, _follower_name, _follower_id, rec.block_num, _op_seq, rec.accounts_until);
            PERFORM hivemind_app.reset_follow_muted(
                ARRAY[ROW(_follower_id, NULL, rec.block_num)::hivemind_app.follow_mute_ids]);
            DELETE FROM _follow_actions WHERE follower_name = _follower_name
                AND action IN ('follow_muted', 'unfollow_muted');
            CONTINUE;
        ELSIF _what_action = 'reset_all_lists' THEN
            _op_seq := _op_seq + 1;
            PERFORM hivemind_app.record_mute_reset(1::SMALLINT, _follower_name, _follower_id, rec.block_num, _op_seq, rec.accounts_until);
            PERFORM hivemind_app.record_mute_reset(2::SMALLINT, _follower_name, _follower_id, rec.block_num, _op_seq, rec.accounts_until);
            PERFORM hivemind_app.reset_follows(
                ARRAY[ROW(_follower_id, NULL, rec.block_num)::hivemind_app.follow_ids]);
            PERFORM hivemind_app.reset_muted(
                ARRAY[ROW(_follower_id, NULL, rec.block_num)::hivemind_app.mute_ids]);
            PERFORM hivemind_app.reset_blacklisted(
                ARRAY[ROW(_follower_id, NULL, rec.block_num)::hivemind_app.blacklist_ids]);
            PERFORM hivemind_app.reset_follow_blacklisted(
                ARRAY[ROW(_follower_id, NULL, rec.block_num)::hivemind_app.follow_blacklist_ids]);
            PERFORM hivemind_app.reset_follow_muted(
                ARRAY[ROW(_follower_id, NULL, rec.block_num)::hivemind_app.follow_mute_ids]);
            DELETE FROM _follow_actions WHERE follower_name = _follower_name;
            CONTINUE;
        END IF;

        -- Normalize 'following' to array of names (required for non-reset actions)
        _following_raw := _data->'following';
        IF jsonb_typeof(_following_raw) = 'array' THEN
            SELECT array_agg(elem) INTO _following_arr
            FROM jsonb_array_elements_text(_following_raw) AS elem
            WHERE elem IS NOT NULL AND elem != '' AND elem != _follower_name;
        ELSIF jsonb_typeof(_following_raw) = 'string' THEN
            _following_name := _following_raw #>> '{}';
            IF _following_name IS NOT NULL AND _following_name != '' AND _following_name != _follower_name THEN
                _following_arr := ARRAY[_following_name];
            ELSE
                _following_arr := '{}';
            END IF;
        ELSE
            CONTINUE;
        END IF;

        -- Collect actions into temp table instead of executing DML per-row
        IF _what_action IN ('blog', 'follow', 'ignore', '', 'blacklist', 'unblacklist',
                            'follow_blacklist', 'unfollow_blacklist', 'follow_muted', 'unfollow_muted') THEN
            FOREACH _following_name IN ARRAY COALESCE(_following_arr, '{}') LOOP
                _op_seq := _op_seq + 1;
                INSERT INTO _follow_actions (follower_name, following_name, action, block_num, op_seq, accounts_until)
                VALUES (_follower_name, _following_name, _what_action, rec.block_num, _op_seq, rec.accounts_until);
                -- ignore mutes; follow, blog and '' unmute (Phase 2 deletes their muted row)
                IF _what_action IN ('ignore', 'blog', 'follow', '', 'follow_muted', 'unfollow_muted') THEN
                    INSERT INTO _mute_actions (list, follower_name, following_name, block_num, op_seq, is_set, accounts_until)
                    VALUES (CASE WHEN _what_action LIKE '%follow_muted' THEN 2 ELSE 1 END,
                            _follower_name, _following_name, rec.block_num, _op_seq,
                            _what_action IN ('ignore', 'follow_muted'), rec.accounts_until);
                END IF;
                -- Collect follow notifications inline (Phase 1) to match old Python path where
                -- every follow/blog op generates a notification before dedup, preserving counter values
                IF _what_action IN ('blog', 'follow') THEN
                    INSERT INTO _follow_notifications (follower_name, following_name, block_num, op_seq)
                    VALUES (_follower_name, _following_name, rec.block_num, _op_seq);
                END IF;
            END LOOP;
        END IF;
        -- Unknown action types are silently ignored (matching Python behavior)
    END LOOP;

    -- Before Phase 2 applies the actions: the lists still hold the state before them,
    -- but for the resets, which record_mute_reset captured.
    IF _record_mutes THEN
        PERFORM hivemind_app.record_batch_mute_changes();
    END IF;
    UPDATE hivemind_app._batch_queue SET follows_applied = TRUE WHERE first_block = _first_block;

    -- ========== PHASE 2: Bulk DML using set-based operations ==========

    -- Exit early if no actions collected
    IF NOT EXISTS (SELECT 1 FROM _follow_actions LIMIT 1) THEN
        -- Persist follow events for notification flush (survives cross-connection Phase 4→6)
        INSERT INTO hivemind_app._follow_notification_events (follower_name, following_name, block_num, op_seq)
        SELECT fn.follower_name, fn.following_name, fn.block_num, fn.op_seq FROM _follow_notifications fn;
        RETURN QUERY SELECT follower_name, following_name, block_num FROM _follow_notifications ORDER BY block_num, op_seq;
        RETURN;
    END IF;

    -- 2a. Resolve all names to IDs in bulk and deduplicate per action group.
    --     Different action groups target different tables and are independent:
    --       - follow group: blog/follow, ignore, '' (mutually exclusive)
    --       - blacklist group: blacklist, unblacklist
    --       - follow_blacklist group: follow_blacklist, unfollow_blacklist
    --       - follow_muted group: follow_muted, unfollow_muted
    --     Within each group, for each (follower, following) pair keep only the LAST action
    --     of those whose accounts exist by the action's block: one of an account that does
    --     not exist yet never takes effect, nor hides an earlier one.
    DROP TABLE IF EXISTS _final_actions;
    CREATE TEMP TABLE _final_actions AS
    WITH action_groups AS (
        SELECT fa.follower_name, fa.following_name, fa.action, fa.block_num, fa.op_seq,
               fr.id AS follower_id, fo.id AS following_id,
               CASE
                   WHEN fa.action IN ('blog', 'follow', 'ignore', '') THEN 'follow_group'
                   WHEN fa.action IN ('blacklist', 'unblacklist') THEN 'blacklist_group'
                   WHEN fa.action IN ('follow_blacklist', 'unfollow_blacklist') THEN 'follow_blacklist_group'
                   WHEN fa.action IN ('follow_muted', 'unfollow_muted') THEN 'follow_muted_group'
               END AS action_group
        FROM _follow_actions fa
        JOIN hivemind_app.hive_accounts fr ON fr.name = fa.follower_name AND fr.created_at <= fa.accounts_until
        JOIN hivemind_app.hive_accounts fo ON fo.name = fa.following_name AND fo.created_at <= fa.accounts_until
    )
    SELECT DISTINCT ON (ag.follower_name, ag.following_name, ag.action_group)
           ag.follower_id, ag.follower_name,
           ag.following_id, ag.following_name,
           ag.action, ag.block_num, ag.op_seq
    FROM action_groups ag
    ORDER BY ag.follower_name, ag.following_name, ag.action_group, ag.op_seq DESC;

    -- Add index for efficient lookups in subsequent operations
    CREATE INDEX ON _final_actions (action);

    -- ---- FOLLOW actions ('blog', 'follow') ----

    -- Insert new follows, update block_num for existing ones
    -- Track which ones are genuinely new (for counter updates)
    CREATE TEMP TABLE _new_follows AS
    WITH ins AS (
        INSERT INTO hivemind_app.follows (follower, following, block_num, follower_name)
        SELECT follower_id, following_id, block_num, follower_name
        FROM _final_actions WHERE action IN ('blog', 'follow')
        ON CONFLICT (follower, following) DO UPDATE SET block_num = EXCLUDED.block_num
        RETURNING follower, following,
                  -- xmax = 0 means it was a fresh insert, not an update of existing row
                  (xmax = 0) AS is_new
    ) SELECT * FROM ins;

    -- Delete from muted for all new follows (regardless of whether follow was new or existing)
    DELETE FROM hivemind_app.muted m
    USING _final_actions fa
    WHERE fa.action IN ('blog', 'follow')
      AND m.follower = fa.follower_id AND m.following = fa.following_id;

    -- Update following counters for genuinely new follows
    -- The locked CTE pre-locks hive_accounts rows in id order to prevent deadlocks
    -- when concurrent transactions (e.g. process_account_updates) lock the same rows.
    -- The UPDATE reads its counts from locked: PostgreSQL never runs an unreferenced SELECT CTE.
    WITH delta AS (
        SELECT follower AS account_id, count(*) AS cnt FROM _new_follows WHERE is_new GROUP BY follower
    ),
    locked AS (
        SELECT ha.id, d.cnt FROM hivemind_app.hive_accounts ha
        JOIN delta d ON ha.id = d.account_id ORDER BY ha.id FOR UPDATE OF ha
    )
    UPDATE hivemind_app.hive_accounts ha
    SET following = following + locked.cnt
    FROM locked WHERE ha.id = locked.id;

    -- Update followers counters for genuinely new follows
    WITH delta AS (
        SELECT following AS account_id, count(*) AS cnt FROM _new_follows WHERE is_new GROUP BY following
    ),
    locked AS (
        SELECT ha.id, d.cnt FROM hivemind_app.hive_accounts ha
        JOIN delta d ON ha.id = d.account_id ORDER BY ha.id FOR UPDATE OF ha
    )
    UPDATE hivemind_app.hive_accounts ha
    SET followers = followers + locked.cnt
    FROM locked WHERE ha.id = locked.id;

    -- Follow notifications were already collected in Phase 1 (inline with _follow_actions)
    -- to match old Python path's per-operation notification generation before dedup.

    DROP TABLE _new_follows;

    -- ---- IGNORE (mute) actions ----

    -- Insert/update muted
    INSERT INTO hivemind_app.muted (follower, following, block_num)
    SELECT follower_id, following_id, block_num
    FROM _final_actions WHERE action = 'ignore'
    ON CONFLICT (follower, following) DO UPDATE SET block_num = EXCLUDED.block_num;

    -- Delete from follows + track which were actually deleted (for counter updates)
    CREATE TEMP TABLE _deleted_follows_ignore AS
    WITH del AS (
        DELETE FROM hivemind_app.follows f
        USING _final_actions fa
        WHERE fa.action = 'ignore'
          AND f.follower = fa.follower_id AND f.following = fa.following_id
        RETURNING f.follower, f.following
    ) SELECT * FROM del;

    -- Decrement following counters (deterministic lock order to prevent deadlocks)
    WITH delta AS (
        SELECT follower AS account_id, count(*) AS cnt FROM _deleted_follows_ignore GROUP BY follower
    ),
    locked AS (
        SELECT ha.id, d.cnt FROM hivemind_app.hive_accounts ha
        JOIN delta d ON ha.id = d.account_id ORDER BY ha.id FOR UPDATE OF ha
    )
    UPDATE hivemind_app.hive_accounts ha
    SET following = following - locked.cnt
    FROM locked WHERE ha.id = locked.id;

    -- Decrement followers counters (deterministic lock order to prevent deadlocks)
    WITH delta AS (
        SELECT following AS account_id, count(*) AS cnt FROM _deleted_follows_ignore GROUP BY following
    ),
    locked AS (
        SELECT ha.id, d.cnt FROM hivemind_app.hive_accounts ha
        JOIN delta d ON ha.id = d.account_id ORDER BY ha.id FOR UPDATE OF ha
    )
    UPDATE hivemind_app.hive_accounts ha
    SET followers = followers - locked.cnt
    FROM locked WHERE ha.id = locked.id;

    DROP TABLE _deleted_follows_ignore;

    -- ---- UNFOLLOW actions (action = '') ----

    -- Delete from follows + track deletions for counter updates
    CREATE TEMP TABLE _deleted_follows_unfollow AS
    WITH del AS (
        DELETE FROM hivemind_app.follows f
        USING _final_actions fa
        WHERE fa.action = ''
          AND f.follower = fa.follower_id AND f.following = fa.following_id
        RETURNING f.follower, f.following
    ) SELECT * FROM del;

    -- Decrement following counters (deterministic lock order to prevent deadlocks)
    WITH delta AS (
        SELECT follower AS account_id, count(*) AS cnt FROM _deleted_follows_unfollow GROUP BY follower
    ),
    locked AS (
        SELECT ha.id, d.cnt FROM hivemind_app.hive_accounts ha
        JOIN delta d ON ha.id = d.account_id ORDER BY ha.id FOR UPDATE OF ha
    )
    UPDATE hivemind_app.hive_accounts ha
    SET following = following - locked.cnt
    FROM locked WHERE ha.id = locked.id;

    -- Decrement followers counters (deterministic lock order to prevent deadlocks)
    WITH delta AS (
        SELECT following AS account_id, count(*) AS cnt FROM _deleted_follows_unfollow GROUP BY following
    ),
    locked AS (
        SELECT ha.id, d.cnt FROM hivemind_app.hive_accounts ha
        JOIN delta d ON ha.id = d.account_id ORDER BY ha.id FOR UPDATE OF ha
    )
    UPDATE hivemind_app.hive_accounts ha
    SET followers = followers - locked.cnt
    FROM locked WHERE ha.id = locked.id;

    DROP TABLE _deleted_follows_unfollow;

    -- Delete from muted for unfollow actions
    DELETE FROM hivemind_app.muted m
    USING _final_actions fa
    WHERE fa.action = ''
      AND m.follower = fa.follower_id AND m.following = fa.following_id;

    -- ---- BLACKLIST actions ----

    INSERT INTO hivemind_app.blacklisted (follower, following, block_num)
    SELECT follower_id, following_id, block_num
    FROM _final_actions WHERE action = 'blacklist'
    ON CONFLICT (follower, following) DO UPDATE SET block_num = EXCLUDED.block_num;

    -- ---- UNBLACKLIST actions ----

    DELETE FROM hivemind_app.blacklisted b
    USING _final_actions fa
    WHERE fa.action = 'unblacklist'
      AND b.follower = fa.follower_id AND b.following = fa.following_id;

    -- ---- FOLLOW_BLACKLIST actions ----

    INSERT INTO hivemind_app.follow_blacklisted (follower, following, block_num)
    SELECT follower_id, following_id, block_num
    FROM _final_actions WHERE action = 'follow_blacklist'
    ON CONFLICT (follower, following) DO UPDATE SET block_num = EXCLUDED.block_num;

    -- ---- UNFOLLOW_BLACKLIST actions ----

    DELETE FROM hivemind_app.follow_blacklisted fb
    USING _final_actions fa
    WHERE fa.action = 'unfollow_blacklist'
      AND fb.follower = fa.follower_id AND fb.following = fa.following_id;

    -- ---- FOLLOW_MUTED actions ----

    INSERT INTO hivemind_app.follow_muted (follower, following, block_num)
    SELECT follower_id, following_id, block_num
    FROM _final_actions WHERE action = 'follow_muted'
    ON CONFLICT (follower, following) DO UPDATE SET block_num = EXCLUDED.block_num;

    -- ---- UNFOLLOW_MUTED actions ----

    DELETE FROM hivemind_app.follow_muted fm
    USING _final_actions fa
    WHERE fa.action = 'unfollow_muted'
      AND fm.follower = fa.follower_id AND fm.following = fa.following_id;

    DROP TABLE _final_actions;
    DROP TABLE _follow_actions;

    -- Persist follow events for notification flush (survives cross-connection Phase 4→6)
    INSERT INTO hivemind_app._follow_notification_events (follower_name, following_name, block_num, op_seq)
    SELECT fn.follower_name, fn.following_name, fn.block_num, fn.op_seq FROM _follow_notifications fn;

    -- Return notification data for Follow actions (ordered by block_num for correct
    -- notification counter generation in Python's UniqueCounter)
    RETURN QUERY SELECT follower_name, following_name, block_num FROM _follow_notifications ORDER BY block_num, op_seq;
END
$function$
    LANGUAGE plpgsql VOLATILE
;


-- What a follows phase leaves, for the batch's accounts.
CREATE FUNCTION pg_temp.fs_state(_returned JSONB) RETURNS JSONB AS $$
    SELECT jsonb_build_object(
        'returned', _returned,
        'lists', (SELECT jsonb_agg(l ORDER BY l.list, l.follower, l.following) FROM (
            SELECT 'follows' AS list, fr.name AS follower, fo.name AS following, f.block_num, f.follower_name
            FROM hivemind_app.follows f JOIN fs_ids fr ON fr.id = f.follower JOIN fs_ids fo ON fo.id = f.following
            UNION ALL
            SELECT 'muted', fr.name, fo.name, m.block_num, NULL
            FROM hivemind_app.muted m JOIN fs_ids fr ON fr.id = m.follower JOIN fs_ids fo ON fo.id = m.following
            UNION ALL
            SELECT 'blacklisted', fr.name, fo.name, b.block_num, NULL
            FROM hivemind_app.blacklisted b JOIN fs_ids fr ON fr.id = b.follower JOIN fs_ids fo ON fo.id = b.following
            UNION ALL
            SELECT 'follow_blacklisted', fr.name, fo.name, b.block_num, NULL
            FROM hivemind_app.follow_blacklisted b JOIN fs_ids fr ON fr.id = b.follower JOIN fs_ids fo ON fo.id = b.following
            UNION ALL
            SELECT 'follow_muted', fr.name, fo.name, m.block_num, NULL
            FROM hivemind_app.follow_muted m JOIN fs_ids fr ON fr.id = m.follower JOIN fs_ids fo ON fo.id = m.following
        ) l),
        'counters', (SELECT jsonb_object_agg(ha.name, jsonb_build_array(ha.following, ha.followers))
                     FROM hivemind_app.hive_accounts ha WHERE ha.name LIKE 'fs-%'),
        'mute_changes', (SELECT jsonb_agg(c ORDER BY c.list, c.follower, c.following, c.block_num, c.op_seq, c.is_set) FROM (
            SELECT mc.list, fr.name AS follower, fo.name AS following, mc.block_num, mc.op_seq, mc.is_set
            FROM hivemind_app._batch_mute_changes mc
            JOIN fs_ids fr ON fr.id = mc.follower JOIN fs_ids fo ON fo.id = mc.following
        ) c),
        'events', (SELECT jsonb_agg(e ORDER BY e.block_num, e.op_seq, e.follower_name, e.following_name)
                   FROM hivemind_app._follow_notification_events e),
        'follows_applied', (SELECT bq.follows_applied FROM hivemind_app._batch_queue bq WHERE bq.first_block = 5999998)
    );
$$ LANGUAGE sql;

-- The batch's follows phase by the loop or by process_follows_for_blocks, then its replay.
CREATE FUNCTION pg_temp.fs_run(_loop BOOLEAN) RETURNS JSONB AS $$
DECLARE
    _returned JSONB;
    _first JSONB;
BEGIN
    IF _loop THEN
        SELECT jsonb_agg(to_jsonb(r)) INTO _returned FROM pg_temp.process_follows_loop(5999998, 6000003) r;
    ELSE
        SELECT jsonb_agg(to_jsonb(r)) INTO _returned FROM hivemind_app.process_follows_for_blocks(5999998, 6000003) r;
    END IF;
    _first := pg_temp.fs_state(_returned);
    IF _loop THEN
        SELECT jsonb_agg(to_jsonb(r)) INTO _returned FROM pg_temp.process_follows_loop(5999998, 6000003) r;
    ELSE
        SELECT jsonb_agg(to_jsonb(r)) INTO _returned FROM hivemind_app.process_follows_for_blocks(5999998, 6000003) r;
    END IF;
    RETURN jsonb_build_object('phase', _first, 'replay', pg_temp.fs_state(_returned));
END
$$ LANGUAGE plpgsql;

SAVEPOINT runs;
SELECT pg_temp.fs_run(TRUE) AS loop_state \gset
ROLLBACK TO SAVEPOINT runs;
SELECT pg_temp.fs_run(FALSE) AS set_state \gset

-- psql does not substitute variables inside the DO body
SELECT set_config('fs.loop_state', :'loop_state', true), set_config('fs.set_state', :'set_state', true) \gset ignored_

DO $$
DECLARE
  _loop JSONB := current_setting('fs.loop_state')::JSONB;
  _set JSONB := current_setting('fs.set_state')::JSONB;
  _key TEXT;
BEGIN
  -- The case is not empty: the loop applied the actions, the resets and the skips it covers.
  IF NOT (_loop->'phase'->'lists') @> '[{"list": "follows", "follower": "fs-a", "following": "fs-f"},
                                       {"list": "follows", "follower": "fs-d", "following": "fs-c"},
                                       {"list": "follows", "follower": "fs-late", "following": "fs-a"},
                                       {"list": "muted", "follower": "fs-e", "following": "fs-f"}]'
     OR (_loop->'phase'->'lists') @> '[{"list": "follows", "follower": "fs-d", "following": "fs-a"}]'
     OR (_loop->'phase'->'lists') @> '[{"list": "follows", "follower": "fs-a", "following": "fs-c"}]'
     OR jsonb_array_length(_loop->'phase'->'mute_changes') = 0
     OR jsonb_array_length(_loop->'phase'->'returned') = 0 THEN
    RAISE EXCEPTION 'setup: the loop did not apply the case as expected: %', _loop->'phase';
  END IF;
  FOR _key IN SELECT jsonb_object_keys(_loop->'phase') LOOP
    IF (_loop->'phase'->_key) IS DISTINCT FROM (_set->'phase'->_key) THEN
      RAISE EXCEPTION E'% differs from the loop''s:\nset-based: %\nloop: %', _key, _set->'phase'->_key, _loop->'phase'->_key;
    END IF;
    IF (_loop->'replay'->_key) IS DISTINCT FROM (_set->'replay'->_key) THEN
      RAISE EXCEPTION E'% after a replay differs from the loop''s:\nset-based: %\nloop: %', _key, _set->'replay'->_key, _loop->'replay'->_key;
    END IF;
  END LOOP;
END
$$;

ROLLBACK;
