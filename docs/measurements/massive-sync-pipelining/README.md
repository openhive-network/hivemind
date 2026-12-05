# Can massive sync pipeline its batches? (#498)

Massive sync runs each batch's phases one after another (`Blocks.process_multi_sql`, `hive/indexer/blocks.py`).
The question is whether Stage A of batch N+1 (load, accounts/communities, posts, community post ops) can run
while Stage B of batch N (votes, rshares, Phase 4, account updates, flush, notifications, vacuum) runs, and
what that would save.

**Answer.** Yes, but not as the phases are written today. Votes and payouts are already insensitive to the
next batch's posts phase. Six other places are not: reblogs, the post-delete cascade, `post_count`, the body
merge, the follows' and notifications' reads of the HAF context views, and the one-row `_batch_queue`. Each
has a bounded fix, listed below. Only two staging tables are read by both stages, so only those need a second
set, not every staging table.

On the 2026-11-20 rebuild's own per-batch times, a perfect two-stage pipeline would take the massive sync
from 19.03 h to 11.06 h (−42 %, after removing #495's stalls) and 10–30 M from 6.90 h to 3.95 h. The 25 %
target holds only while running both stages at once slows each by no more than about 1.27–1.32×. That
slowdown is not measured, and the prototype, the 10–30 M timing and the result comparison were not run here
(see the last section).

## Estimate from the 2026-11-20 rebuild

`data/phase_summary_20261120.csv` holds every `[PHASE-SUMMARY]` line (11,194 batches, blocks 1–111,840,322)
of `haf-hivemind-block-processing-1` on steem-20, read from its container log on 2026-11-20. Its phase shares
are the issue's (posts 35.9 %, votes 26.3 %, parallel 18.6 %, load 8.1 %, …; sum 69,614 s). `simulate.py`
replays them as a two-stage flow shop with two handoff sets:
- batch i's Stage A starts when batch i−1's Stage A has ended and batch i−2's Stage B has freed its set;
- batch i's Stage B starts when its own Stage A and batch i−1's Stage B have ended.

A uniform slowdown factor stands in for contention. Stage A = load + accounts_community + posts +
community_post. Stage B = everything else, including cache_merge, which the design moves to Stage B.
`--no-stalls` cuts #495's votes stalls (1,110 s; the issue quotes 1,104 s).

| range (stalls removed) | sequential | A / B sums | perfect overlap | slow 1.15 | slow 1.30 | slow 1.50 |
|---|---|---|---|---|---|---|
| all | 19.03 h, 1,633 blocks/s | 8.75 / 10.28 h | 11.06 h (−41.9 %) | 12.72 h (−33.1 %) | 14.38 h (−24.4 %) | 16.59 h (−12.8 %) |
| 10–30 M | 6.90 h, 805 blocks/s | 3.52 / 3.38 h | 3.95 h (−42.8 %) | 4.54 h (−34.2 %) | 5.13 h (−25.6 %) | 5.92 h (−14.2 %) |
| 30 M+ | 11.72 h | 5.04 / 6.68 h | 6.88 h (−41.3 %) | 7.91 h (−32.5 %) | 8.95 h (−23.7 %) | 10.32 h (−11.9 %) |

With the stalls left in, the whole sync goes from 19.34 h to 11.37 h (−41.2 %). The two stages are close to
balanced in every range: Stage A is the heavier one in 788 of the 2,001 batches of 10–30 M and in 545 of the
8,191 after 30 M. That balance is why perfect overlap gets near the 50 % ceiling, and also why any slowdown
costs it directly. A batch's time becomes max(A, B), so a 1.3× slowdown of both stages gives back two thirds
of the gain.

What sets the slowdown, to be measured:
- Both stages read and write `hive_posts` heavily (Stage A inserts and updates; Stage B's version lookups of
  votes and payouts, and the payout update).
- Stage B already runs 4 upsert connections in votes and 3 in Phase 4.
- The CPU was 50–60 % idle and IO wait 2–5 %, so there is headroom, but buffer and lock contention on
  `hive_posts` and its unique index are the unknown.

## 1. Independence of the two stages

### Votes of N against posts of N+1

`prepare_votes_from_staging` (massive_sync.sql:570) resolves each vote's post in Step 2 with a single
statement (`pair_version` … `INSERT INTO _vote_upsert`, :652–718). Under READ COMMITTED a single statement sees
one snapshot, so it either sees all of N+1's committed posts phase or none of it. Both give the same result:
- **Delete in N+1.** The delete sets `counter_deleted > 0` and `block_num` to the delete block (:1737), so
  `deleted_block > vb.block_num` (:681) keeps the vote on that version.
- **Re-create in N+1.** The new row has `block_num_created` > every vote of N and is excluded.
- **Edit in N+1.** An edit sets `block_num` only on a live row (:1571), whose `deleted_block` is NULL.
- **Other reads.** The `account_ids` and `hive_permlink_data` joins are by name and text. N+1 only adds rows
  that no vote of N names.

`upsert_votes_partition` reads only `_vote_upsert` and `hive_votes`. Stage A never writes `hive_votes`.
**Votes need no change and no REPEATABLE READ.**

### Payouts of N against posts of N+1

`process_payouts_from_staging` (:1076) resolves versions the same way, in one statement (:1163). Its UPDATE
of `hive_posts` can meet a row that N+1's posts phase updated and committed. READ COMMITTED then rechecks
`hp.id = m.post_id` on the newest row version and recomputes SET from it. The two stages' columns are disjoint:
- **Posts phase:** `updated_at`, `active`, `block_num`, `counter_deleted`, `max_accepted_payout`,
  `percent_hbd`, `allow_*`, `beneficiaries`, `is_muted`, `muted_reasons`, `is_pinned`.
- **Payouts:** `total_payout_value`, `curator_payout_value`, `last_payout_block`, `author_rewards*`,
  `payout`, `pending_payout`, `payout_at`, `last_payout_at`, `cashout_time`, `is_paidout`,
  `total_vote_weight`.
- **Posts-phase reads:** the posts phase reads none of the payout columns (no `cashout`, `is_paidout` or
  `rshares` between :1336 and :2035).

So the result does not depend on commit order. **Payouts need no change.** They can deadlock with the posts
phase on rows both lock (see the write conflicts below).

**REPEATABLE READ would not help and would hurt.** N+1's Stage A may commit before N's Stage B transaction
starts, so a transaction-start snapshot does not exclude it. And an RR payout updating a row that N+1 edited
fails with 40001 (concurrent update). The fix is to make each Stage B reader resolve rows as of its own
block, or as of the end of batch N, as votes and payouts already do.

### The Stage B readers that do see N+1

| reader (Stage B of N) | what N+1's Stage A changes under it | effect | fix |
|---|---|---|---|
| `process_reblogs_from_staging`: the "op before the live version" delete (:879–884) and `validated` (:927) take the version with `counter_deleted = 0` now | a delete, or a delete and re-create, in N+1 | N's reblog of the old version is dropped instead of inserted (today: inserted, then removed by N+1's delete). One fewer `hive_reblogs` id is drawn, so every later reblog id shifts. In the 90-day window N's reblog notification is lost | resolve the version live at the end of N: `block_num_created <= _last_block AND (deleted_block IS NULL OR deleted_block > _last_block)`; the same in `delete_reblog_feed_cache`'s `find_comment_id` |
| posts phase's delete cascade, `del_reblogs` / `del_feed_cache` (:1749–1758, Stage A of N+1) | removes `hive_reblogs` rows N's Stage B has not inserted yet, or that N's reblog notifications still read (:3256) | stale reblog rows survive, and N's reblog notifications are missing | record the batch's deleted post ids in the handoff and run the cascade in N+1's Stage B, before its reblogs (the order today) |
| `flush_reblog_notifications_for_blocks` (:3231) | the cascade above | covered by moving the cascade | — |
| `flush_post_notifications_for_blocks` (:3125) reads `_post_results` | N+1's posts phase refills it (:1356) | N's notifications come from N+1's posts | handoff copy (below) |
| every Stage B function reading `_ops_staging` (votes, payouts, reblogs, account updates, lastread) | N+1's load refills it | wrong batch | handoff copy (below) |
| `process_follows_for_blocks` fills `_follow_notification_events` | `load_ops_staging` (:340, :433) clears it in Stage A | N's follow notifications lost | clear it at the start of the follows phase, in Stage B |
| `_process_post_results_for_cache` → `Posts._merge_post_body` → `PostDataCache.get_post_body` | an edit in N+1 of a post created or edited in N reads the body from `hive_post_data` before N's flush has written it | N+1's patch applies to a stale body | keep cache_merge (1.5 %) in Stage B, after N's flush; `PostDataCache` stays Stage B's alone |
| `process_follows_for_blocks` reads `hivemind_app.operations_view` (hafapp_api.sql:186); notifications and mentions read `blocks_view` | `hive.app_next_iteration` for N+1 recreates the context's views (sync.py:258), and today runs only after the whole batch (sync.py:224) | AccessExclusive waits on the views, or N's reads see the next range | read N's ops from the handoff `_ops_staging`, and block dates from `hafd` tables as `prefetch_ops_staging` does |
| `process_hive_post_mentions` (hive_post_operations.sql:840) | an account created or a post deleted in N+1 | none: it checks `ha.created_at <= op_block.created_at` and `counter_deleted = 0 OR hp.block_num > sn.block_num` | — |
| `process_follows_for_blocks`, `record_batch_mute_changes` and `flush_follow_notifications_for_blocks` look up `hive_accounts` by the names a follow op gives (#520) | N+1's `process_accounts_from_staging` registers the accounts it creates | N keeps a follow, mute, blacklist or follow notification of an account created in N+1 that the sequential sync drops: 5 extra `follows` rows over 1–30 M | resolve each action's names to the accounts that exist at the end of its own block (#521): `created_at <=` the date the action's op carries |

Stage A of N+1 reads nothing Stage B of N writes:
- The posts phase reads `hive_accounts` ids, `hive_permlink_data`, `hive_posts`' own columns and the
  community tables.
- `process_accounts_from_staging` only inserts (`ON CONFLICT (name) DO NOTHING`, :498).
- The community phases write and read community tables, `hive_posts.is_muted`/`is_pinned` and notifications
  with deterministic ids.

## 2. Write conflicts: tables both stages write

| table | Stage A writes | Stage B writes | conflict | handling |
|---|---|---|---|---|
| `hive_posts` | insert; edit, delete, comment_options, mute and pin columns | payout columns; rshares (`MASSIVE_WITH_INDEXES` only, 3.6) | disjoint columns, same rows: row-lock waits, and deadlocks, since the posts phase holds locks from several statements in one transaction while the payout UPDATE locks in its own order | keep 40P01 retry on both sides. The posts phase is one transaction and its id reservation (`_post_id_slots`, :1301) rolls back with it, so a retry is safe. Count deadlocks in the prototype |
| `hive_accounts` | Phase 2 inserts; posts phase `post_count` (:1961, Step 7g) | follows `following`/`followers`; 4b `posting_json_metadata`/`json_metadata`, `lastread_at` | `post_count` and the follow counters lock overlapping rows in different orders: a new cross-stage deadlock source | move Step 7g to Stage B 4b (its delta comes from the handoff `_post_results` plus the deleted ids). Stage A then only inserts, and inserts lock no existing row |
| `hive_reblogs`, `hive_feed_cache` | posts delete cascade | reblogs insert and delete | ordering (section 1) | cascade moves to Stage B |
| `hive_notification_cache` | posts error notifications (type 10), community notifications | post, follow and reblog notifications | none: ids are `notification_id(block date, type, counter)`, `ON CONFLICT DO NOTHING` | — |
| `hive_post_data`, `hive_mentions` | — (once cache_merge is in Stage B) | flush | — | boundary vacuum (Phase 7) no longer runs "with no statement in flight". Stage A does not read `hive_post_data`, so the toast race it avoids (#493) is with Stage B's own flush only, which stays serial |
| staging tables | `_ops_staging`, `_comment_staging`, `_replay_pairs`, `_post_results`, `_post_batch` | `_vote_batch`, `_vote_upsert`, `_reblog_*`, `_follow_notification_events`, `_batch_mute_changes` | `reset_staging_tables` (:275) truncates all of them in one statement and would wait on, or block, the other stage | split the reset per stage, each run between that stage's batches |

Side finding: the follows' "pre-lock in id order" CTEs (`locked AS (SELECT … ORDER BY ha.id FOR UPDATE)`,
six of them, hafapp_api.sql:442–539) are never referenced by their UPDATE. PostgreSQL does not run an
unreferenced non-modifying CTE, so they lock nothing. Planning the first one on the production shape
(`aidev db shape plan`) shows no `locked` CTE and no LockRows node: the plan is just the `delta` CTE and a
primary-key index scan under the ModifyTable. The Phase 4 deadlocks the comment in blocks.py describes
are avoided only by running 4b after Phase 4, not by these CTEs. A pipeline that relies on id-ordered locking
has to reference them, for example `WHERE ha.id IN (SELECT id FROM locked)`.

## 3. Ordering that must hold

- **Votes before payouts within a batch.** Both are in Stage B, and Stage B keeps its order (3.5 before 4).
- **`hive_posts` ids.** They are drawn only in Stage A, through `_post_id_slots`, in batch order, with
  Stage A serial.
- **`hive_votes` ids.** They are drawn only in Stage B (`nextval` at :711, in `ord`), with Stage B serial.
- **Ids that follow them.** `hive_reblogs` ids are drawn in Stage B only, and in today's order once reblogs
  resolve as of the end of N. `hive_permlink_data`, `hive_category_data`, `community_op_counter` and
  `hive_moderation_log` are Stage A only. Notification ids are deterministic.
- **The rule this rests on.** Every sequence keeps a single writer, and it stays in one stage. A change that
  draws a sequence in the other stage breaks the "same ids as today" property.

## 4. Restart and resume

Today the main loop commits the context advance together with a `_batch_queue` row (sync.py:276–281). The
one in-flight batch is replayed from it (`_replay_crashed_batch`, sync.py:381; `LIMIT 1`), and the row is
deleted after the whole batch (sync.py:593). With two batches in flight:
- **`_batch_queue` holds a row per in-flight batch.** The context advances for N+1 once N's Stage A has
  committed, with N+1's row in the same transaction. Each row gets a `stage_a_applied` marker, set in the
  transaction of N's last Stage A phase (3a).
- **The markers are read per batch.** `posts_applied`, `post_data_applied` and `follows_applied`, and
  `_batch_post_results`, are read with `WHERE first_block = …` instead of from the only row (blocks.py:409,
  hafapp_api.sql:148, :367). A row is deleted when its Stage B commits.
- **Resume rule.** Replay the rows in block order, one at a time, without pipelining:
  - for a row with `stage_a_applied`, Stage B only, with its handoff rebuilt from `_batch_post_results`
    (`restore_batch_post_results`) and `load_ops_staging`;
  - for a row without it, the whole batch with today's guards.
- **Why Stage A must not rerun.** Stage A of N must not rerun once N+1's Stage A has committed. Today a replay
  reruns Phase 2 and 3a, which is harmless only because nothing after N has run. With N+1 applied, N's
  setRole, updateProps or mutePost would overwrite N+1's.
- **Stage B guards after N+1's Stage A.**
  - votes: block-resolved, and `num_changes`/`block_num` guard;
  - payouts: block-resolved, and `last_payout_block` guard;
  - reblogs: `ON CONFLICT DO NOTHING` once they resolve as of the end of N;
  - follows: `follows_applied`, and `_batch_mute_changes`, which only Stage B writes and so stays one-batch;
  - account updates and lastread: SET values; N+1's Stage B has not run;
  - flush: `post_data_applied`;
  - notifications: `ON CONFLICT DO NOTHING`, and the mute tables have not moved past N.
- **Context position.** The HAF context is already one batch ahead of the completed data today. Under the
  pipeline it is up to two ahead, and `_batch_queue` stays the record of what is unfinished.
  `_recover_skipped_live_blocks` already returns when `_batch_queue` has rows (sync.py:430).

## 5. Staging double-buffering

Each stage is serial, so a table only one stage uses needs one set. Two tables are written by Stage A and read
by Stage B, and need one set per in-flight batch:
- `_ops_staging`: Stage B's votes, payouts, reblogs, account updates, lastread and the follows rewrite read it;
- `_post_results`: notifications, cache_merge and Step 7g read it.

The deleted-post ids for the cascade join them. Two ways:
- **Stage B reads `_ops_staging_b` and `_post_results_b`.** It is filled at the handoff by `INSERT … SELECT`,
  or the pair's names are swapped while neither stage is in a statement.
  - The copy costs up to one more load of 10,000 blocks of ops per batch (load is 8.1 %).
  - The rename swap costs nothing, but needs both stages at a barrier and relies on plan invalidation.
  - The Stage B functions (`prepare_votes_from_staging`, `process_payouts_from_staging`,
    `process_reblogs_from_staging`, `process_account_updates_from_staging`, `process_lastread_from_staging`,
    the three notification flushes, `restore_batch_post_results`) change their table names: about 10
    functions, plus `process_follows_for_blocks` moving from `operations_view` to the staging table.
- **A slot column on `_ops_staging` and `_post_results`, with every reader filtering on it.** This needs the
  same reloptions (autovacuum off since #495/#478), and the per-load ANALYZE then describes both slots.

The duplicate needs `autovacuum_enabled = false`, as `_ops_staging` has since #495, and its own entry in a
per-stage `reset_staging_tables`. Otherwise it brings back the plan stalls those issues fixed. Python side:
- a `PostDataCache` per batch, or Stage B as its only user;
- `OpsPrefetch` starting N+2's prefetch when N+1's load commits;
- a Stage B thread with its own connections, separate from today's 3 Phase 4 and 4 vote connections;
- the main loop calling `app_next_iteration` after Stage A instead of after the whole batch.

Estimated size: about 15 SQL functions changed, one schema change (`_batch_queue` key and marker, two handoff
tables), and blocks.py/sync.py restructured around two threads. That is several hundred lines, closer to a
feature than a flag.

## What this does not answer, and how to measure it

**Not run here: the prototype, the 5 M correctness run and the 10–30 M timing.**
- **The prototype.** A crude prototype that only overlaps the stages and duplicates the staging tables
  diverges by construction in reblogs, reblog ids, reblog and follow notifications and edit bodies
  (section 1). Comparing it with the current code would measure those known bugs, not pipelining.
- **What a meaningful prototype needs.** It needs the fixes in sections 1 and 2 (reblogs as of the end of the
  batch, the cascade and Step 7g in Stage B, cache_merge in Stage B, the handoff pair, Stage B off the context
  views). That is most of the implementation.
- **The data.** No HAF copy at 30 M or beyond is available to this workflow (the session stack has the 5 M
  fixture only, and steem-20 is production).
- **Status.** The 25 % threshold is therefore not measured. The estimate above is the replay of measured
  per-batch times with an assumed contention factor.

To measure it, on a non-production HAF copy at or past 30 M, set up like `../massive-sync-batch-size/` (ZFS
clones of one installed snapshot, steem-20's `50-perf.conf`):
1. **Base run.** Hivemind at the base commit, `hive sync --test-max-block=30000000` (since #523,
   `--massive-sync-pipelined=false` for a sequential base) from a snapshot taken
   after syncing to 10,000,000. Keep every `[PHASE-SUMMARY]` line with a timestamp (`fidelity_run.sh` does
   this). Once a second, `activity_sampler.py` records host CPU (busy, user, system) and IO wait from
   `/proc/stat`, and `pg_stat_activity` rows counted by application, state and wait event, one JSON line per
   sample (`activity_sampler.py --summary` prints each run's mean CPU and IO wait and its top wait events);
   `sampler.py` records the peak `RssAnon`/`VmRSS` of the postgres and hive processes. `fidelity_run.sh` and
   `run.sh` start both. Count `deadlock detected` lines in PostgreSQL's log.
2. **Pipelined run.** The same with the prototype. Log each stage's start and end per batch, so the measured
   overlap and the slowdown of each stage against its sequential time can be read off and put into
   `simulate.py`.
3. **Compare the results.**
   - `../massive-sync-batch-size/fidelity_dump.sql` plus `fidelity_compare.py` on both runs.
   - Add dumps of `hive_accounts` (counters, metadata, `lastread_at`, `post_count`), `follows`, `muted`,
     `blacklisted`, `follow_muted` and `follow_blacklisted` on natural keys, and of `hive_reblogs` with ids.
   - Then the #477/#482 one-block checks (`fidelity_one_block.sh`) over a window that holds deletes and
     re-creates of reblogged posts.
4. **Kill tests.** Kill the pipelined run with Stage A of N+1 committed and Stage B of N not, and again with
   N's flush committed. Restart and compare with the uninterrupted run.

Proceed to the implementation if the pipelined run is at least 25 % faster over 10–30 M (base about 805
blocks/s here, stalls removed) and every dump is identical.

## Pipelined massive sync: `--massive-sync-pipelined` (#512, default since #523)

The design above is implemented behind a sync option (#512). It was off by default until #500 measured it on
steem-19 over blocks 10–30 M: 27 % faster than sequential, no deadlocks with #517, and every natural-key dump
identical to sequential with #520. Since #523 it is on by default.

### Switching it off

`hive sync --massive-sync-pipelined=false` (or `MASSIVE_SYNC_PIPELINED=false`) runs each batch sequentially, as
before #512. The option applies to the two massive stages only. A crash replay runs its batches one after the
other, and live sync is unchanged: at the first live iteration the handoff tables are dropped
(`set_stage_b_handoff(FALSE)`).

With the option off, a batch runs its phases in the pre-#512 order and on the same connections, with the order-neutral
fixes below. Stage B then reads views of Stage A's tables, so its statements plan as they did on those tables.

### What runs where

- **Stage A:** load, accounts and communities, posts, community post ops. It runs on the massive sync thread and
  its connection (`hivemind_massive_instance`). Its last transaction sets `_batch_queue.stage_a_applied`.
- **Stage B:** votes, rshares (`MASSIVE_WITH_INDEXES`), Phase 4 and 4b, flush, notifications, boundary vacuum. It
  runs on its own thread (`Blocks._stage_b_task`) and connection (`hivemind_stage_b_instance`), with the votes,
  Phase 4, flush and notification connections it already had. When Stage B ends, it deletes its batch's
  `_batch_queue` row.
- **The order of a batch.** Stage A of batch N ends, then waits for Stage B of N−1. The handoff
  (`hand_off_to_stage_b`) runs while neither stage is in a statement, and Stage B of N starts. The main loop then
  calls `hive.app_next_iteration` for N+1, which therefore follows Stage A of N, not the whole batch. Stage A of N+1
  runs beside Stage B of N. This is the two-handoff-set flow shop that `simulate.py` replays.

### The fixes, as implemented

- **Reblogs.** `process_reblogs_from_staging(_last_block)` resolves the post version live at the end of the batch
  (`block_num_created <= _last_block AND (counter_deleted = 0 OR block_num > _last_block)`). It does so in the
  "op before the live version" delete, in `validated`, and in `delete_reblog_feed_cache(…, _last_block)`.
- **Post-delete cascade.** The posts phase records every version it deletes in `_deleted_posts`, both the
  set-based deletes and the replayed ones; `delete_hive_post` no longer cascades. The first statements of
  `process_reblogs_from_staging` remove the reblogs and feed cache rows of those versions, before the batch's
  reblogs.
- **`post_count`.** Step 7g is `process_post_counts_from_staging(_first_block)`, run in 4b. It reads the handoff's
  `_post_results_b` and `_deleted_posts_b`, and applies once per batch (`_batch_queue.post_counts_applied`), since
  it adds deltas.
- **Body merge.** cache_merge stays in Stage B (Phase 3b, beside Phase 4). Only Stage B uses `PostDataCache`.
- **Follow notifications.** `process_follows_for_blocks` clears `_follow_notification_events` before it collects
  them; the loads no longer clear it.
- **Context views.** `process_follows_for_blocks` reads the batch's follow ops from `_ops_staging_b`
  (`op_type_id = 18 AND val->>'id' = 'follow'`). On the 5 M fixture that selects exactly the ops HAF types as
  `follow` custom_json: all 477,697 follow-typed ops carry `id` `follow`, and every reblog-typed op carries
  `reblog`. The post and follow notification flushes and `process_hive_post_mentions` take block dates from
  `hafd.blocks`.
- **Batch queue.** `_batch_queue` holds a row per in-flight batch. Every marker is read and set by the batch's
  `first_block`. `_batch_post_results` and `_batch_deleted_posts` keep the posts phase's results and deletes per
  batch, keyed by `first_block`.
- **Sequences.** `hive_posts` ids are still drawn in the posts phase (Stage A). `hive_votes` and `hive_reblogs` ids
  are still drawn in Stage B, and the reblogs draw them in today's order, since they resolve as of the end of the
  batch.
- **Deadlocks.** The accounts and communities, posts and community post ops transactions retry on 40P01, as do
  Stage B's rshares update and 4b; Phase 4, the votes partitions and the notification flushes already did. Each
  retry is counted per stage.
- **`hive_posts` lock order (#517).** The retries above were hit: 16 posts-phase/payouts deadlocks over 10–30 M. Each
  stage's transaction that updates existing `hive_posts` rows now locks them in ascending `id` order before it
  updates any:
  - the posts phase, in one `SELECT … ORDER BY hp.id FOR UPDATE` at its start (Step 0), over the live version of
    every post a comment, delete or comment_options op of the batch names. Its later statements, each in its own
    order, then touch only rows it holds or inserts;
  - the community post ops (`process_community_from_staging(…, 2)`), over every version of each post a mute or pin
    op names, before the per-op updates;
  - the payouts and `update_posts_rshares`, in a `FOR NO KEY UPDATE` CTE ordered by id that the UPDATE reads its
    rows from (an unreferenced CTE locks nothing, #501).

  `hive_accounts` needs no ordering across the stages: Stage A only inserts accounts. The 40P01 retries stay as a
  safety net. `.aidev/stage_lock_order_check.py` checks the order and a posts phase beside payouts and rshares on
  the same posts.
- **Accounts as of the action's block (#520, #521).** `process_follows_for_blocks` (the reset actions' follower,
  the bulk resolution of follower and following, before the batch's dedup keeps the last action per pair),
  `record_batch_mute_changes` and `flush_follow_notifications_for_blocks` see only accounts with `created_at <=` the
  date the action's op carries (`_ops_staging.block_date`, the date of the block before it; the notification flush
  reads it from `hafd.blocks`). An account created in the action's own block exists for it; one created later,
  even in the same batch, does not, as in live sync, so the result no longer depends on where batches start
  (#520 bounded by the batch's last block, which kept a follow of an account created later in the same batch).
  The other Stage B readers cannot name an account the next batch creates: a vote's voter, a reblog's account, an
  account update's account and a `setLastRead`'s account sign the op; a vote's author and a reblogged post's author own a post that exists by the batch's end (reblogs bound the post by `_last_block`); the
  payouts, post counts, `update_posts_rshares` and the post and reblog notification flushes go by post or account
  id; and mentions already bound each account by its block. `.aidev/pipelined_follow_accounts_check.sql` runs the
  same blocks in three batch layouts, sequential and pipelined.
- **The shared connection.** In pipelined mode Stage B's boundary vacuum reads its thresholds on Stage B's
  connection, because the shared connection is the main loop's, busy with the next iteration. Payouts take the
  cashout bound `set_end_of_sync_lib` set for their own batch, not the one the next batch's start set.

### The handoff: `_b` tables, not a slot column

Stage B reads `_ops_staging_b`, `_post_results_b` and `_deleted_posts_b`.
- **Why not a slot column.** A slot column would put a predicate into every Stage A and Stage B reader, about 20
  functions, and the per-load `ANALYZE` would describe two batches at once.
- **What the `_b` names cost.** They change only Stage B's readers, and Stage A's statements stay as they are.
- **Default mode.** The three objects are views of Stage A's tables (`set_stage_b_handoff(FALSE)`).
- **Pipelined mode.** They are tables out of autovacuum, and `reset_stage_b_staging_tables` truncates them with
  Stage B's other tables. `reset_stage_a_staging_tables` covers Stage A's, so each stage truncates its own tables
  between two of its batches.
- **How the handoff fills them.** `_ops_staging` trades names with `_ops_staging_b`, indexes included. A copy would
  cost Stage A, on the critical path, another load of the batch's operations, and with the swap Stage B reads the
  statistics the load analyzed. The posts phase's results and deletes are small, so they are copied, without the op
  bodies, which only Python's body merge reads.

### Restart and resume

`_replay_crashed_batch` replays the rows in block order, one at a time:
- **A row with `stage_a_applied`** runs Stage B only (`Blocks.process_stage_b_of_batch`). Its operations are
  reloaded from HAF's tables (`prefetch_ops_staging`), as the context's views may already show the next range, and
  its posts phase's results and deletes come from `restore_batch_post_results(first_block)`.
- **Any other row** runs the whole batch, with the guards as before.

### What #500 reads

With the option on, every batch logs two `[STAGE-TIMING]` lines next to its `[PHASE-SUMMARY]` (none with it off):

```
[STAGE-TIMING] blocks=F-L stage=A start=<epoch s> end=<epoch s> elapsed=<s> deadlocks=<n> lock_wait=<s> wait_for_b=<s> handoff=<s> apply_deferred=<s> deferred_payouts=<n> <A's phases>
[STAGE-TIMING] blocks=F-L stage=B start=<epoch s> end=<epoch s> elapsed=<s> deadlocks=<n> lock_wait=<s> lock_wait_votes_payouts=<s> lock_wait_reblogs=<s> lock_wait_follows=<s> lock_wait_tags=<s> lock_wait_flush=<s> lock_wait_notify=<s> <B's phases> <Stage B's lanes>
```

- **Overlap.** Stage A of N+1 overlaps Stage B of N from `max(start)` to `min(end)` of the two lines.
- **Waiting.** `wait_for_b` is how long Stage A of N waited for Stage B of N−1 before its handoff.
- **Slowdown.** Each stage's `elapsed`, set against the base run's sum of that stage's `[PHASE-SUMMARY]` phases,
  gives the slowdown factor for `simulate.py`.
- **`[PHASE-SUMMARY]`** is written when the batch's Stage B ends. It holds both stages' phases and `handoff`.
- **Deadlocks.** `deadlocks` counts the 40P01 retries per stage. PostgreSQL's log has the matching `deadlock
  detected` lines.
- **Lock waits** (#534). `lock_wait` is how long the stage's connections waited on a lock (pg_stat_activity
  `wait_event_type = 'Lock'`, sampled every 0.1 s by `hive/indexer/lock_waits.py`) between the stage's start and
  end: Stage A's own connection, and all of Stage B's, then those of each of its lanes (since #603 the flush and
  the notifications too).
- **Deferred payouts** (#534). `deferred_payouts` is how many posts' payouts Stage B of N−1 left in
  `_deferred_payouts` because Stage A of N held them, and `apply_deferred` how long Stage A of N took to apply
  them once Stage B of N−1 had ended, before its handoff.

### Kill tests

`--test-pipeline-kill=POINT:F` exits the process at once, as a crash would, in the batch starting at block F:
- **`stage_a_committed`** holds Stage B of F before its first statement, and exits when the next batch's Stage A
  has committed (pipelined only).
- **`payouts_committed`** exits in Stage B's votes lane right after the batch's payout partitions have committed
  (#526). Its reblogs and follows lanes may or may not have committed by then, and 4b has not run.
- **`flush_committed`** exits right after the batch's post data flush has committed. Since #603 the flush runs
  beside the lanes, so the point waits for them and 4b too: every lane, the notifications included, has committed,
  and the boundary vacuum has not run.

`../massive-sync-batch-size/fidelity_run.sh` runs one with `PIPELINE_KILL=POINT:F`, restarts, and dumps. The
runs below passed `SYNC_ARGS=--massive-sync-pipelined=true`, from before #523 made it the default; a sequential
arm now passes `SYNC_ARGS=--massive-sync-pipelined=false`. `fidelity_dump.sql` now also dumps `hive_accounts`
(every column), the follow, mute and blacklist lists on natural keys, `hive_reblogs` with their ids, and the feed
cache. `fidelity_compare.py` diffs them too.

### Results on the 5 M fixture

Setup: HAF 5 M fixture on steem-4 in `/scratch/hm512`, set up like `../massive-sync-batch-size/fidelity.md`. Every run
is a ZFS clone of one install made at the base commit (5d1b7a5a8), with reptracker synced to 4,990,000, and syncs
in 10,000-block batches to 4,990,000. Each run is compared with the base commit's run by `fidelity_compare.py`,
over posts, votes, notifications and their ids, mentions, post data, post ids, accounts, the five follow and mute
lists, reblogs with ids and the feed cache.

| run | result |
|---|---|
| option off | 15 of 15 dumps identical |
| option on | 15 of 15 identical |
| on, killed at `stage_a_committed:4500001`, restarted | 15 of 15 identical. At the kill, `_batch_queue` held 4,500,001 (`stage_a_applied`, no flush) and 4,510,001 (`stage_a_applied`) |
| on, killed at `flush_committed:4730001`, restarted | 15 of 15 identical. At the kill, 4,730,001 had `post_data_applied`, and 4,740,001 its Stage A |
| on, killed by `docker kill` once the context reached 4,500,000, then one block at a time to 4,510,000 (`fidelity_one_block.sh`), against base's 10,000-block run | 15 of 15 identical. At the kill, `_batch_queue` held 4,480,001 and 4,490,001 |

**No crafted test needed for most cases; one is.** The fixture holds 12 reblog ops (blocks 4.59–4.97 M), and none
of the reblogged posts is deleted later. `tests/sql/pipelined_stage_order.sql` therefore checks the case of a
reblogged post the next batch deletes and re-creates. It runs two batches in the sequential order, in the
pipelined order and one block at a time, and expects the same posts, reblogs, `hive_reblogs` ids drawn, reblog
notifications and `post_count`.

**Two bugs the first runs found.**
- **Stage A's reset.** It ran after Stage A's own load, and with 10,000-block batches it is due every batch, so
  it truncated each batch before its handoff. Stage B saw no votes or follows. The reset now runs before the
  load.
- **Phase 4's retry.** It reran all three tasks, so a reblogs task that had committed would draw `hive_reblogs`
  ids again. The fixture's reblogs did not show it. Now only the rolled-back tasks run again.

**Indicative timing, not #500's measurement.** These runs shared the host with up to five other syncs. The option
on took 477.6 s from the first Stage A to the last Stage B, against 583.4 s for base's first-to-last batch, which
ran beside two other syncs. Summed per batch:
- Stage A elapsed 256.6 s, Stage B elapsed 452.2 s, overlapping for 234.8 s;
- Stage A waited 216.0 s for Stage B, since Stage B dominates at 5 M, where votes are most of a batch.

Deadlocks were all resolved on their first retry: 13 in the posts phase (Stage A against the payouts) and 10 in
Phase 4.

**With the `hive_posts` lock order (#517).** Same fixture, setup and batches, the tree at #517, run as `on517`
(option on) and `off517` (option off), at the same time on steem-4 on 2026-11-24:
- `on517` retried no deadlock: no `deadlock detected` in its log, and all 998 `[STAGE-TIMING]` lines have
  `deadlocks=0` (the run above: 23 retries);
- `on517` and `off517` are each identical to base's `b10k` run in all 15 dumps;
- indicative timing, the two runs sharing the host: `on517` took 428.3 s from the first Stage A to the last Stage B
  (Stage A 245.9 s, Stage B 384.7 s, overlapping for 205.6 s). Summed `[PHASE-SUMMARY]` totals of the option-off
  runs: `off517` 628.9 s (posts 189.4 s), `b10k` 600.7 s (posts 175.4 s), `off10k` 643.0 s (posts 178.1 s).

## Shorter stages: Phase 4 lanes, payout partitions, a renamed load (#526)

On the steem-20 rebuild `20261125-bd170b60` Stage B bounded each batch: votes (`prepare_votes_from_staging` 1.6 s,
then the four upsert partitions 0.7 s), then Phase 4 with `process_payouts_from_staging` (3.1 s) as its long pole
beside reblogs (0.5 s) and follows (1.4 s). Stage A spent 0.8 s of its 6 s copying the prefetched operations
(`load_ops_staging_from_prefetch`). Three changes shorten the two critical paths.

### Stage B: three lanes, payouts in partitions

Phase 4 (`Blocks._run_stage_b`) runs three lanes at once, each on connections of its own, with the body merge
(Phase 3b) on Stage B's thread beside them:
- **votes, then payouts** (`_run_votes_and_payouts`): the votes phase as before, then in `MASSIVE_WITH_INDEXES`
  the rshares update of the voted posts, then the payouts. The rshares update reads the votes and, like the
  payouts, updates the voted posts, so the lane keeps the three in that order;
- **reblogs**;
- **follows**.

The votes no longer wait in front of the reblogs and follows. Neither reads or writes anything the votes write,
and with the foreign keys dropped through massive sync the votes take no lock on the `hive_accounts` rows the
follows lock (an FK check's `FOR KEY SHARE` would conflict with their `FOR UPDATE`). 4b stays after all three
lanes, serialising the `hive_accounts` writers as before.

The payouts run in `--massive-payout-workers` partitions (default 4, `MASSIVE_PAYOUT_WORKERS`), each on a
connection of its own (`Payouts`, like `Votes`' upsert workers). `process_payouts_from_staging(_last_safe_cashout_block,
_part, _parts)` applies the payout ops whose `author/permlink` hashes to `_part`. All versions of a post share
its author and permlink, so the partitions update disjoint `hive_posts` rows, and each partition locks its rows in
id order as #517 requires. A deadlock retry runs every partition again (`_run_parallel_sql`), and so does a
crash replay of Stage B. That is safe: a partition run again after committing changes nothing, as the
`last_payout_block` guard keeps `author_rewards` and every other column is set, not added to.
`.aidev/stage_lock_order_check.py` checks that the partitions together update each post once, and that they
finish beside the posts phase on the same posts without a deadlock.

Stage B's critical path becomes the longest lane rather than the votes plus the longest Phase 4 task: on that
rebuild's means, from about 2.3 + 3.1 = 5.4 s to about 2.3 + 3.1 / 4 = 3.1 s, assuming the partitions scale.
Each one still scans every payout op of the batch to hash it, but it aggregates and updates only its own
share. That is an estimate, not a measurement (see below).

### Stage A: the prefetched operations are renamed, not copied

`prefetch_ops_staging` already loads the next batch's operations on a thread and connection of its own while
Stage A runs. It now also sorts them by id, indexes them and analyzes them (`_ops_staging_next` has the indexes of
`_ops_staging`). With the handoff tables, `take_prefetched_ops_staging` then takes the rows by trading the names
of `_ops_staging_next` and `_ops_staging`, indexes included, as the handoff trades `_ops_staging` with
`_ops_staging_b`. The next prefetch truncates what `_ops_staging` held. That removes the copy and the `ANALYZE`
(about 0.8 s per 10,000 blocks on that rebuild) from Stage A. The batch's rows, their physical order and their
statistics are those the copy left. A prefetch covering more than the batch has the extra blocks deleted (and
the table analyzed again), as at a stage change.

The two other modes still copy (`load_ops_staging_from_prefetch`). With the option off, `_ops_staging_b` is a view
of `_ops_staging`, and a view follows its table by OID, so a rename would leave it reading `_ops_staging_next`. A
crash replay's Stage B reload copies too. `.aidev/ops_prefetch_check.sql` checks that the rename stages the rows
and order the load does, for a shorter range too, keeps both tables' indexes, and is refused without the handoff
tables.

The prefetch does not move to batch N+2. Prefetching N+1 runs beside all of Stage A of N (posts alone take about
4 s, the prefetch about 1.2 s), so only its copy was on the critical path. With no new stage there is no new
staged batch for a crash to leave behind: the prefetched table is unlogged and marker-free, as before, and a
restart reloads every batch from HAF.

### Sub-phase times

`[STAGE-TIMING]` lines now name their phases (format above):
- **The A line** gives Stage A's phases: `staging_reset_a`, `load`, `accounts_community`, `posts`, `community_post`.
- **The B line** gives Stage B's sequential phases (`parallel`, `flush`, `notify`, `vacuum`, `staging_reset`), then
  Phase 4's lanes and sub-phases: `votes_prepare` (with `votes_resolve` inside it since #573, and `votes_draw` since #606), `votes_upsert`,
  `rshares_incr` (`MASSIVE_WITH_INDEXES`),
  `payouts`, `votes_payouts` (the whole lane), `reblogs`, `follows`, `cache_merge` (when it ran) and
  `account_updates` (4b).

The lanes overlap one another and all fall within `parallel`. `[PHASE-SUMMARY]` therefore keeps only phases
that do not overlap, so its `total` is their sum: `votes` and `rshares_incr` are now part of `parallel`, and
`cache_merge`, which `total` used to count twice, is on the B line only.

### Measured on steem-19 over 10–30 M (#527)

**Setup.** steem-19, the snapshot `haf-pool/ab-hm-quiet@hm-10m-rt30m` (`hivemind_app` at 10,000,000,
`reptracker_app` at 30,110,000), one arm at a time on a ZFS clone of its own, from 10 M to 30 M (16 M for the kill
arms), 2,000 batches of 10,000 blocks. Both images were built locally from the repository's Dockerfile:
- base: `hivemind:base-6140f96b`, image id `sha256:49cd6524aeb8747ff5bc18871fc5619c7d78ef31d2c527ae00a3e632f74279bb`
  (6140f96bb, the tip #526 forked from, after #521);
- candidate: `hivemind:cand-848d81ed`, image id `sha256:41c863174688a56f673293109ec803203507ba5c1837a1e731ca9a4ae5c67285`
  (848d81ed7, #526).

The per-arm clones were destroyed after their runs; only the `hm500-results` and `hm527-results` datasets remain.

**Sync times, 10–30 M**, from sync start to exit, with the mean 1-minute load average of the 32-core host during
the run:

| arm | image / flags | sync | load mean |
|---|---|---|---|
| base | 6140f96b, pipelined | 24,734 s | 30.9 |
| candidate | 848d81ed, pipelined | 15,086 s | 11.2 |
| candidate, `--massive-payout-workers=1` | lanes and rename only | 18,015 s | 17.1 |
| sequential | 848d81ed, `--massive-sync-pipelined=false` | 29,891 s | 26.9 |

**The load was not even, so these are not a clean A/B.** steem-19 is a shared aidev worker host, and other fleet
sessions loaded it unevenly: hourly load means ran from 9 to 46, and the base and sequential arms ran overnight at
about three times the candidate's load. The base-against-candidate gap (−39 %) therefore overstates #526's gain,
and the payout partitions' gain (18,015 → 15,086 s, −16 %) is partly load as well. The earlier quiet baseline was
15,595 s. The stage breakdown below comes from each run's own `[STAGE-TIMING]` lines and does not depend on the
load. The live speed-up is #526's own check on steem-20: 25.8 M blocks behind HAF against 32.6 M at 5.43 h.

**Fidelity.** #524's `fidelity_dump.sql` (dump_format 2), 14 of 14 compared files:
- sequential against candidate, against base and against `--massive-payout-workers=1`: all IDENTICAL;
- `deadlock detected` lines in postgresql.log: 0 in every arm.

**Kill and resume**, 10–16 M, each compared with an uninterrupted 16 M candidate run (`ref16`, 2,810 s); in each,
the killed sync exited with rc=1 and the resumed one with rc=0:

| kill point | result |
|---|---|
| `--test-pipeline-kill=payouts_committed:15000001` | IDENTICAL |
| `flush_committed:15100001` | IDENTICAL |
| `stage_a_committed:15200001` | IDENTICAL |

No run logged a deadlock.

**Stage B's critical path, candidate, 10–30 M**, summed over the 2,000 batches:
- Stage A elapsed 9,487 s (posts 9,423 s) and waited 3,091 s for Stage B; Stage B elapsed 12,519 s, so Stage B
  still bounds the pipeline;
- Stage B: `parallel` 9,988 s, of which the `votes_payouts` lane 9,820 s, `follows` 3,966 s, `reblogs` 1,309 s;
  then `flush` 2,372 s, `cache_merge` 581 s, `account_updates` 152 s;
- **the votes lane is the longest lane in 1,973 of 2,000 batches** (the follows in the other 27);
- inside the votes lane: `payouts` 5,714 s (58 %), `votes_prepare` 3,298 s (34 %, a mean of 1.65 s per batch),
  `votes_upsert` 809 s;
- the longest single piece of a batch: `payouts` in 901 batches, `votes_prepare` in 669, `follows` in 430.

Per 5 M range:

| range | payouts / votes_prepare share of the votes lane | Stage B elapsed |
|---|---|---|
| 10–15 M | 63 % / 30 % | 1,387 s |
| 15–20 M | 69 % / 26 % | 4,079 s |
| 20–25 M | 60 % / 32 % | 5,061 s |
| 25–30 M | 28 % / 56 % | 1,993 s |

From 25 M on `votes_prepare` is the longest piece in 384 of 500 batches.

**Payout partitions.** Against `--massive-payout-workers=1`, the default 4 partitions took the payouts from 7,740 to
5,714 s (−26 %) and the votes lane from 12,467 to 9,820 s, with the load caveat above. That is short of the
estimate above, which assumed the four partitions scale.

**Next candidates.** After #526 Stage B's critical path is the votes lane. From 10 to 25 M the payouts are its
largest piece, so partitioning them further comes next there. From 25 M on the serial `prepare_votes_from_staging`
(about 1.65 s per batch) leads, so splitting its resolution step is the next candidate for that range.

### Stage B's payouts wait on the next batch's posts phase (#534)

**What waited.** On the steem-20 perf rebuild of 2026-11-26 (hivemind 848d81ed, #526), PostgreSQL logged every lock
wait of 5 s or more (`log_lock_waits`, `deadlock_timeout` 5 s). Of hivemind's, all 2,485 `still waiting for
ShareLock on transaction` lines came from the four payout partitions (`hivemind_Payouts`, `_1`, `_2`, `_3`, 615 to
628 each). All of them were `while locking tuple ... in relation "hive_posts"` in `process_payouts_from_staging`,
and every holder was `hivemind_massive_instance`, Stage A's connection, running `process_posts_from_staging`. The
2,346 `acquired` lines add up to 19,542 s of waiting, at most 30 s each; shorter waits are not logged. No other
hivemind connection logged a wait, and none waited on the payouts.

So the conflicting pair is not two Stage B lanes. It is Stage B's payouts of batch N (Phase 4, votes lane, every
partition) against Stage A's posts phase of batch N+1. Step 0 of the posts phase locks the posts its edits, deletes
and comment_options name, and holds them to the phase's commit, 10–15 s per batch in replay hours 1–3. The payouts
update every post voted in the batch (`effective_comment_vote` carries `pending_payout`), so an active post that is
voted in N and edited in N+1 kept all four partitions waiting for most of the posts phase. The rebuild's
`[STAGE-TIMING]` lines agree: in hour 1 `payouts` averaged 10.98 s per batch, against 4.2 s of votes before it and
14.94 s of `posts` beside it.

**What changed.** The two write different `hive_posts` columns and neither reads the other's, so the payouts may
come after the posts phase:
- Beside a Stage A, Stage B's payout partitions lock their rows `SKIP LOCKED`
  (`process_payouts_from_staging(..., _defer_locked => TRUE)`). They update the rows they got and put the folded
  payouts of the rest into `_deferred_payouts` (logged, one row per post), in the same transaction.
- Stage A of N+1 applies them (`apply_deferred_payouts`) once Stage B of N has ended and before its handoff. Nothing
  else writes `hive_posts` then, so each post's payouts are applied in batch order, before the next batch's rshares
  update reads `is_paidout`.
- A Stage B that runs alone (sequential massive sync, the crash replays) applies them first, and finalization
  applies any left before its recompute. `process_payouts_from_staging` itself applies its partition's leftovers
  before the batch's, so a payout is never applied after a later one.
- `[STAGE-TIMING]` logs the lock waits (`lock_wait`, per lane on the B line) and the deferred payouts (format above).

**Measured on the 5 M fixture** (steem-4, a ZFS clone per arm of one install of the base tree c98ad4c1, 499
pipelined batches of 10,000 blocks to 4,990,000, base and candidate side by side; `activity_sampler.py` samples
`pg_stat_activity` once a second):

| | base c98ad4c1 | candidate |
|---|---|---|
| sync wall time | 505 s | 462 s |
| Stage B elapsed / Stage A's `wait_for_b` | 304.7 / 136.9 s | 256.9 / 94.0 s |
| `payouts` (votes lane) | 96.2 s | 48.3 s |
| payout partitions' samples: CPU / `Lock:transactionid` | 175 / 169 | 175 / 0 |
| active hivemind backend-samples / of them `Lock` | 1,182 / 169 (14.3 %) | 1,031 / 1 (0.1 %) |
| `lock_wait` logged, Stage B / Stage A, all batches | — | 0.7 / 0.1 s |
| posts deferred / `apply_deferred` | — | 13,586 / 0.7 s |

A first candidate run tried each row against the locked ones with a `NOT EXISTS` anti-join of two CTE scans, which
doubled the partitions' CPU (401 samples against 193); the per-row lateral lock attempt replaced it.

**Fidelity.** #524's `fidelity_dump.sql` (dump_format 2): the candidate against both base runs, all 13 compared files
IDENTICAL (post and notification ids as drawn too). Kill and resume, each killed sync exiting rc=1 at its point and
the resumed one finishing with rc=0, each IDENTICAL to the base run:
- `--test-pipeline-kill=payouts_committed:4500001`, the batch whose Stage B deferred 70 posts' payouts in the
  uninterrupted run (the replay applies them before it runs that Stage B again);
- `flush_committed:4600001`;
- `stage_a_committed:4700001`.

**Not measured here.** The fixture's posts phase takes 0.4 s per batch, against 10–15 s in steem-20's replay
hours 1–4, so the production share of `Lock:transactionid` and HAF's replay-to-head time come from the next
steem-20 rebuild. The rshares update of `MASSIVE_WITH_INDEXES` still waits for the posts it updates, as before. It
reads `is_paidout` before the batch's payouts set it, so deferring it would defer those posts' payouts with it; the
measured rebuild never left `MASSIVE_WITHOUT_INDEXES` (`rshares_incr` 0 throughout).

## Batch step dependencies, and vote preparation in partitions (#573)

On the steem-20 lockstep run of 2026-12-03 (rebuild `20261203-stage1`, 13.13 M to 20 M), hivemind averaged 2.5
active sessions on a host that was half idle. The steps that ran on one session were posts, follows,
`prepare_votes_from_staging` and reblogs. Most of the concurrency the issue asked for was already in place: Stage A
of batch N+1 runs beside Stage B of N, and Stage B's Phase 4 runs the votes→payouts, reblogs and follows lanes at
once. This section maps what each step reads and writes against the others, and records the one serial step that
moved to several sessions.

### What each step writes, and who reads it

| step (stage) | writes | read by, within the batch | so it must run |
|---|---|---|---|
| posts, with `save_batch_post_results` (A) | `hive_posts`, `hive_permlink_data`, `hive_category_data`, the `hive_posts` id slots, `_post_results`, `_deleted_posts`, `_post_tags`, `_batch_post_results`, `_batch_post_tags`, `posts_applied` | vote preparation (resolves the voted posts in `hive_posts`/`hive_permlink_data`), reblogs (resolve the post; `_deleted_posts_b` cascade), payouts (resolve the post), post tags (`_post_tags_b`, `_deleted_posts_b`), post counts (`_post_results_b`), the body merge and flush (the result rows), post notifications | committed before Stage B: the handoff gives Stage B `_post_results_b`/`_deleted_posts_b`/`_post_tags_b` |
| community post ops (A) | `hive_posts` muting/pinning, `hive_moderation_log`, `stage_a_applied` | nothing in Stage B | after posts (they target the batch's posts) |
| vote preparation (B, votes lane) | `_vote_batch`, `_vote_folded`, `_vote_upsert`; draws `hive_votes` ids | vote upsert | after posts; ids drawn in one serial step, in batch order |
| vote upsert (B, votes lane) | `hive_votes` | the rshares update (`MASSIVE_WITH_INDEXES`) | after the preparation |
| rshares update (B, votes lane, `MASSIVE_WITH_INDEXES` only) | the voted posts' `hive_posts` rshares columns | payouts (same rows; `is_paidout` is read before the batch's payouts set it) | after the upsert, before the payouts |
| payouts (B, votes lane) | `hive_posts` payout columns, `_deferred_payouts` | nothing else in the batch | after the rshares update; payouts deferred beside the next posts phase are applied before the next Stage B (#534) |
| reblogs (B) | `hive_reblogs`, `hive_feed_cache`, `_reblog_ops`, `_reblog_final`; draws `hive_reblogs` ids | reblog notifications | after posts; beside the votes and follows lanes, which write none of its tables |
| post tags (B, since #574) | `hive_post_tags`, `hive_tag_data`, `post_tags_applied`; draws `hive_tag_data` ids | nothing else in the batch | after posts; beside the other lanes, which write none of its tables; in batch order (Stage Bs are serial) |
| follows (B) | `follows`, `muted`, `blacklisted`, `follow_muted`, `follow_blacklisted`, `hive_accounts` follower counters, `_follow_notification_events`, `_batch_mute_changes` | follow notifications | beside the votes and reblogs lanes |
| account updates, lastread, post counts (B, 4b) | `hive_accounts` | nothing else in the batch | after the follows: all three and the follows update `hive_accounts` rows, in different orders |
| post data flush (B, Phase 5) | `hive_post_data`, `hive_mentions`, `post_data_applied` | nothing else in the batch | after the body merge |
| notifications (B, Phase 6) | `hive_notification_cache` | — | after the lanes they read (posts, follows, reblogs) |

Every step that reads the batch's new posts reads them from tables Stage A committed, so each of them could run
in Stage A's place only if it moved off Stage B's critical path without moving onto Stage A's. None of the Stage B
lanes reads another lane's tables, which is why they already run at once. The barriers left are real
dependencies: posts before every Stage B reader, the votes lane's order (votes, rshares, payouts), and the
`hive_accounts` writers after the follows.

### What changed: vote preparation runs in partitions

After #526 and #534, the votes lane was `prepare_votes_from_staging` (one session) followed by the four-way upsert
and payouts; #527 measured the preparation at 1.65 s per batch over 10–30 M and the longest piece of most batches
from 25 M on, and the 2026-12-03 run at 1.88 s per call. It is now three steps, each committed before the next:

1. `prepare_votes_from_staging(_parts)`, on `Votes.db`: folds the batch's vote and `effective_comment_vote` ops
   into `_vote_batch`, one row per voter, post and block, as before. Each row also gets its partition,
   `hashtext(author/permlink) % _parts`, the key the payout partitions use, so that every row of a post, and so of
   each voter's vote on it, is in one partition. The analyze gate covers the partition column too.
2. `resolve_votes_partition(_part, _parts)`, one per vote worker (`--massive-vote-workers`, default 4), on the
   workers' connections at once: resolves its rows' posts in `hive_permlink_data` and `hive_posts`, folds each
   voter's blocks of a vote on a post into one row, and writes it to `_vote_folded` with its `ord`. A partition
   run again (a deadlock retry runs them all again) replaces its rows.
3. `draw_vote_ids()`, on `Votes.db`: copies `_vote_folded` to `_vote_upsert` in `ord` order, drawing the
   `hive_votes` ids as the one-step preparation drew them.

`ord` is the rank of each row's (block, voter, author, permlink) among the whole batch, computed in step 1 before
the split, and a folded row takes its first row's, so step 3 draws the ids in the same order whatever the
partitions. The upsert partitions are unchanged. With one worker, `process_votes_from_staging` runs the three steps
with one partition and then the upsert, as before.

The partitions read no table another step of the batch writes while they run. They write only their own
`_vote_folded` rows, and they read `hive_posts` while the next batch's posts phase may write it, as the one-step
preparation did. So they add no lock and no deadlock source. `[STAGE-TIMING]` adds `votes_resolve`, the parallel
step's time. It lies within `votes_prepare`, which still times the whole preparation and so stays comparable
with earlier runs.

### What this does not do

- **Posts on several sessions.** The posts phase is one transaction: its id reservation, the Step 0 locks, and
  the replay marker `posts_applied` all commit with it, so a replay never draws ids twice. Splitting it means
  committing roots, then each wave of comments by depth (a comment's parent must exist, and its id is its op's
  rank among the batch's comment ops). Each of those commits would need a replay marker of its own, and the
  posts must still commit before Stage B reads them. That needs its own design and fidelity runs, and is left to
  a follow-up issue.
- **A deeper pipeline** (two Stage Bs at once) or moving vote preparation into Stage A. Both change the ordering
  that #512 and #534 rely on (hive_votes ids in batch order, payouts in batch order).
- **Measurements.** Nothing here was timed on production data. Step 1's JSON parsing and grouping is still
  serial. Which share of the 1.65–1.88 s it takes against step 2's post lookups was not measured, so the gain
  per batch is not known yet. The steem-20 lockstep run (`m3run.sh` from `hm12`, L=100k, target 20 M) is the
  operator's check after the promote; workflows cannot reach steem-20.

## Post tags in a Stage B lane (#574)

#573 left the posts phase on one session. The issue offered two ways to shorten it. One splits the phase across
connections: roots, then comment waves by depth, each committed with a replay marker of its own. The other moves
out the parts that neither the next batch's posts phase nor any Stage B reader depends on. This change does the
second, for the post tags: Steps 5d, 5e and 7d, and the tag deletes of Step 7.

### Why tags, and not the comment waves

From #472's profile (`docs/measurements/posts-phase-profile/`, run F4, the state #478 left; 500 batches at
19.0–19.5 M, exclusive statement times, shares of the function's time):

| part of the posts phase | s | share |
|---|---|---|
| comment waves (`_post_batch` fill, wave insert, `hive_posts` insert, wave `count(*)`) | 124.9 | 40.5 % |
| tags, Steps 5d + 5e | 50.8 | 16.5 % |
| `hive_permlink_data` insert | 38.2 | 12.4 % |
| root posts | 24.2 | 7.8 % |
| `_comment_staging` fill | 21.4 | 6.9 % |

The waves are the largest part. But each wave depends on the one before it (its parents), and every wave draws
post ids that a replay must draw again, identically. Splitting them means a commit and a replay marker per wave.
A crash between two of those commits leaves a half-applied batch, which the next batch's Step 0 locks and Stage
B's payouts must then handle. Production's `pg_stat_statements` over 0–33 M put `process_tags_batch` at 1,522 s.
That is about 14 % of the posts time left once the bad `_post_batch` plan (#478, 8,800–9,000 s) is taken out, and
453 s of it are reads. The tags are the largest part that nothing else in the batch reads:

- no Stage B lane and no later step of the posts phase reads `hive_post_tags` or `hive_tag_data`;
- the next batch's posts phase wrote `hive_post_tags` only to delete the tags of the post versions it deletes.
  Those versions are exactly its `_deleted_posts`;
- each batch's tags depend only on the batch's own posts phase and on the tags of earlier batches, and Stage Bs
  run one after another, in batch order.

### What changed

- `process_posts_from_staging` no longer writes `hive_post_tags` or `hive_tag_data`. Steps 5d, 5e and 7d compute
  the same `process_tags_batch` inputs as before, in the same order. They store them in `_post_tags`, with the
  step (1, 2, 3) and each row's position in the input (`ord`). The tag deletes of Step 7a and of
  `delete_hive_post` are gone. The deleted versions are in `_deleted_posts`, as they already were for Stage B's
  reblog cascade and post counts.
- `save_batch_post_results` copies `_post_tags` to the logged `_batch_post_tags` in the phase's commit, and
  `restore_batch_post_results` refills it. So a replay applies what the committed phase chose.
  `hand_off_to_stage_b` copies `_post_tags` to `_post_tags_b`. Without the handoff tables, `_post_tags_b` is a
  view of `_post_tags`, like the other `_b` relations.
- `process_post_tags_from_staging(_first_block)` applies them in Stage B in the order the phase used: step 1,
  step 2, step 4, the deletes of `_deleted_posts_b`, then step 3. Step 4 (#577) is the category tag of each
  root post comment op that Step 7b's replay of a delete-create cycle applies. `process_hive_post_operation`
  used to draw it in the posts phase; the replay now calls it with `_apply_tags => FALSE` and stages one row
  per op, which Stage B applies with one `process_tags_batch` call each, in the replay's order. It commits together with
  `_batch_queue.post_tags_applied`, and a replay skips a batch whose marker is set. Without that,
  `process_tags_batch` would draw a `hive_tag_data` id again for every tag it is given, existing or not. When
  the schema is upgraded with a batch in flight, the new marker is copied from `posts_applied`: that batch's
  posts phase applied its tags itself.
- Stage B's Phase 4 has a fourth lane, `tags`, on a connection of its own (`Posts.db`). It runs beside the
  votes→payouts, reblogs and follows lanes and writes no table another lane writes. `[STAGE-TIMING]` adds `tags`
  and `lock_wait_tags` to the B line. Live sync applies the tags right after the posts phase, in the block's
  transaction.
- `--test-pipeline-kill=tags_committed:BLOCK` exits once the batch's tags lane has committed.

Ids: post ids do not change, as their reservation stays in the posts phase. `hive_tag_data` ids are drawn by the
same `process_tags_batch` calls, on the same arrays in the same order, by one writer at a time in batch order. So
they are drawn as before. Since #577, `process_tags_batch` inserts a call's distinct tags in tag order (`COLLATE
"C"`): before, the order came from the plan of its `DISTINCT` and of the Steps 5d/5e/7d `SELECT`s, so which tag
of a call got which id could differ between two runs of the same batches.

Deadlocks: the lane takes no lock on `hive_posts` or `hive_accounts`, so it adds no lock pair to #534's.

### Checked

`tests/sql/pipelined_stage_order.sql` now tags the posts of its two batches. It edits a post's tags within the
first batch and across the two, and deletes and re-creates a tagged post in the second batch, in a category no
earlier batch drew (#577). The tags, the number of `hive_tag_data` ids drawn and the id each tag got must be
the same in three runs:
- each Stage B right after its Stage A;
- the first batch's Stage B after the second batch's Stage A, through the handoff tables;
- each batch's tags replayed after they committed.

The tags must also match a run of one block at a time, and the expected set. Every posts phase of every run
must leave `hive_tag_data`'s sequence and the test posts' `hive_post_tags` as it found them.

### Not measured here

The posts phase time saved per batch and the number of active sessions are for the steem-20 lockstep run
(`m3run.sh` from `hm12`, L=100k, target 20 M). That is the operator's check after the promote. The fixture's
posts phase (0.4 s per batch) is too short to show the change. The estimate is the 14–16.5 % share above, minus
the Steps 5d/5e/7d `SELECT`s and their `json_metadata` parsing, which still run in Stage A; their share was not
measured separately. The comment waves still run on one session; this change does not split them.


## The posts phase in partitions (#576)

After #573 and #574 the posts phase, `process_posts_from_staging`, was the critical path of every batch under
lockstep pacing: 4.6 s per call over 13–20 M on steem-20 (2026-12-03), on one session. #472's profile puts the
`hive_posts` insert of the comment waves at 56.9 % of it and the root posts at 7.4 %. With more than one post
worker (`--massive-post-workers`, default 4) those inserts now run on several sessions.

### Resolve every wave first, then insert in parallel

#573 and #574 assumed a split would commit roots and then each comment wave, each with a replay marker. It does
not need to. A post's id is already fixed before it is inserted (`reserve_post_ids`: `_id_base` + its op's
`seq_id`). So a reply to a post of the same batch can take its parent's id, depth, root, category, community and
muting from the parent's resolved row rather than from `hive_posts`. Every wave is resolved on one session before
any post is inserted, and all of them are inserted at once. The phase runs as three steps, each committed before
the next starts:

1. `prepare_posts_partitions(start, parts, first_block)`, on Stage A's connection, does Steps 1–3
   (`stage_comment_ops`): the post id reservation, then the `hive_permlink_data` and `hive_category_data` inserts,
   by the same statements in the same order as the one-transaction phase, so their ids are the same. It then
   resolves the rows Steps 4 and 5 would write into `_post_rows`, wave by wave as `process_root_posts_batch` and
   `process_comments_batch` resolve them. Each wave looks up a reply's parent among the live posts from before the
   batch and among the new posts of earlier waves. A first op on a post that is live before the batch gets the batch
   functions' `ON CONFLICT` result, the existing row. Each row's partition is a hash of its author and permlink ids.
   The step records `post_id_base` and `post_parts` on the batch's `_batch_queue` row.
2. `apply_posts_partition(first_block, part)`, one per partition, runs on the post workers' connections
   (`PostPartitions`) at once. Each inserts its new posts in op order and its `hive_replies`, and updates its edited
   posts (`updated_at`, `active`, `block_num`, the batch functions' `ON CONFLICT DO UPDATE`). It locks those edited
   rows in id order first, as Step 0 does. It records its commit in `_batch_post_partitions`, in the same
   transaction. The partitions write disjoint `hive_posts` rows and take no lock on shared dictionaries.
3. `finish_posts_partitions(start, first_block)`, on Stage A's connection, refuses to run unless every partition has
   committed. It takes Step 0's locks, fills `_post_results` from `_post_rows`, and runs Steps 5b–8
   (`finish_posts_from_staging`): edits, comment_options, deletes and the replay of delete-create cycles, muting
   corrections and the muted-post notifications. It commits with `save_batch_post_results` and `posts_applied`, as
   before.

With one worker, `process_posts_from_staging` runs Step 0, `stage_comment_ops`, its own Steps 4–5 and
`finish_posts_from_staging` in one transaction. Its statements are the earlier ones, moved into those helpers
unchanged.

### Restart, deadlock retry and foreign keys

- **A replay after step 1 committed** (crash, or a deadlock retry of the phase) runs step 1 again with the saved
  `post_id_base` and `post_parts`. It reserves no ids and inserts no permlink or category: an `INSERT ... ON
  CONFLICT DO NOTHING` draws a sequence value for every row it is given, so a second insert would shift the next
  batch's ids. Its lookups skip the ids reserved for the batch, so posts that committed partitions already inserted
  are not taken for posts from before the batch, and the resolution comes out the same. The unlogged staging
  tables are rebuilt from the reloaded operations, so a PostgreSQL crash that truncated them changes nothing.
- **Step 2** skips any partition `_batch_post_partitions` records. A deadlock retry of the parallel step
  (`_run_parallel_sql`, now counted for Stage A) runs every partition again, and those that committed return at
  once. A replay that finds more prepared partitions than connections runs them in rounds.
- **Step 3** is one transaction with `posts_applied`, as the whole phase was.
- **Foreign keys.** A reply may be in a different partition from its parent, and that partition may commit later.
  Massive sync drops `hive_posts`' foreign keys before its first batch (`ensure_fk_are_disabled`, both massive
  stages). When `hive_posts`' references to itself are enforced, step 1 prepares one partition, which inserts the
  batch's posts in op order and so parents first.
- `--test-pipeline-kill=posts_prepared:F` exits after step 1 has committed, and `posts_partitioned:F` after step 2
  has. Both are refused with `--massive-post-workers=1`.

### Checked

`tests/sql/posts_partitions_equal.sql` (api-smoke) runs one batch three ways after an earlier batch: through
`process_posts_from_staging`, through the three steps with three partitions, and as a replay. The batch edits posts
of the earlier batch and replies to them. It builds a thread three replies deep under a new post, replies to a
missing post, re-creates a deleted post under which an older reply is edited, posts muted and unmuted into a council
community, and deletes and re-creates a post and its reply. The replay commits partition 1, checks that step 3
refuses to run, runs step 1 again with another worker count, and then applies all partitions. Each run must leave
the same `hive_posts` rows (every column, ids included), `hive_replies`, permlink and category ids, sequences, id
slots, staged tags, deleted versions, notifications and result rows. Each run must also apply each partition once.
Two deliberate breaks were each caught: dropping the edited posts' update, and dropping the reserved-id exclusion
from the replay's lookups.

### Not measured here

The whole-sync equality (0–5 M, before and after), the kill-and-resume runs at the two new points on the 5 M
fixture, and the time per batch were not run in this change. The steem-20 lockstep run (`m3run.sh` from `hm12`,
with `M3_PATCH=/var/tmp/pacing563.sql`, target 20 M) is the operator's check after the promote; workflows cannot
reach steem-20. What stays serial: Steps 1–3 (the `_comment_staging` fill, 6.9 %, and the permlink insert,
12.4 %, of #574's table), the wave resolution (the former `_post_batch` fill), and Steps 5b–8. The inserts the
partitions take over were 56.9 % + 7.4 % of the phase in #472's profile, including RETURNING and the result joins,
which no longer run. How far the parallel inserts scale against `hive_posts`' index pages is for the lockstep run
to show.


## The posts phase's serial steps on the post workers (#583)

#576's live run (steem-20, 2026-12-04, 4 post workers) gained 3–4 %: its parallel inserts took 80 ms per batch on
each of 4 sessions, while `prepare_posts_partitions` (2,128 ms) and `finish_posts_partitions` (698 ms) stayed on
one. In them: `stage_comment_ops` 780 ms (of which the permlink insert 343 ms), the ~25 per-wave `_post_batch`
resolutions ~650 ms plus their `_post_rows` inserts and ANALYZEs, `lock_batch_posts` 289 ms and
`finish_posts_from_staging` 271 ms. The posts phase in partitions now runs five steps, each committed before the
next:

1. `stage_posts_partitions(first_block)`, on Stage A's connection: Steps 1–2b (`stage_comment_rows`), which draw no
   id.
2. `resolve_post_keys_partition(first_block, part, parts)`, one per post worker, at once: every author/permlink
   pair the batch's comment, delete and comment_options ops name, and every comment's parent, hashed into
   `parts` shares. Each share looks up its account ids, permlink ids and live `hive_posts` row from before the batch
   into `_post_keys`. These are the index probes of the big tables that the waves and Step 0's lock made by name on
   one session.
3. `prepare_posts_partitions(start, parts, first_block)`, on Stage A's connection: the post id reservation, then
   Step 3 (`insert_batch_permlinks_and_categories`, the statements `stage_comment_ops` runs). It then resolves
   `_post_rows` in one recursive statement over
   the batch's comment trees instead of a statement, an insert and an ANALYZE per depth. A tree hangs from a root
   post of the batch or from a post live before it (`_post_keys`), and a reply finds its parent by name among those
   rows, with no `hive_posts` read.
4. `apply_posts_partition`, as before.
5. `finish_posts_partitions`: Step 0's locks by the ids step 2 found (one `hive_posts_pkey` probe each, in id
   order), then Steps 5b–8 as before. Only the rows live before the batch are locked: the partitions inserted the
   others, and no op of an earlier batch, which Stage B may still run, names them.

Step 3's permlink and category inserts stay as they were, one statement on one session in both paths. An
`INSERT ... ON CONFLICT DO NOTHING` draws a sequence value for every candidate, existing or not, in the order its
plan gives, and API output reads that order: `database_api.list_votes` `by_voter_comment` sorts by `permlink_id`.
Inserting only the missing permlinks in a sorted order, as a first version of this change did, gave other ids and
changed those pages. The one-worker path (`process_posts_from_staging`) changes in one place: Step 5d stages the
root posts' tags in operation order, each post's tags in their json order and its category last. Before, the order
followed the order of `_post_results`, which the waves and the one-statement resolution fill differently, so Stage B
would draw new `hive_tag_data` ids in another order.

Steps 1 and 2 write staging tables only. A replay whose step 3 had not committed starts over, and a replay whose
step 3 had committed runs steps 1–3 again on the saved ids, as #576's replay ran its step 1. The lookups skip the
batch's reserved ids. `--test-pipeline-kill=post_keys_resolved:F` exits after step 2 has committed.

### Checked

`tests/sql/posts_partitions_equal.sql` now runs steps 1–3 through the new functions, with the pairs in three shares,
and in two for the replay. A further run starts over after the lookups in three shares, before step 3, and then runs
in two. Every run must leave the tables of the one-transaction phase, ids, sequences and staged
tags included. On shape 9381e39f59cb:
- the lookups plan as index probes per pair (`hive_accounts_ux1` 1.74, `hive_permlink_data_permlink` 2.72,
  `hive_posts_ux1` 1.72);
- the lock is one `hive_posts_pkey` probe per id (2.61), against three probes by name per pair before.

### Not measured here

The serial time per batch, the whole-sync equality and the kill-and-resume runs on the 5 M fixture were not run in
this change. The steem-20 lockstep run is the operator's check after the promote. Still serial: the `_comment_staging`
fill and Step 2b, Step 3's permlink insert (343 ms on steem-20), the recursive resolution (its probes of
`hive_category_data`, `hive_communities` and `hive_roles` and of the permlinks step 3 has just inserted),
`_post_results` and Steps 5b–8 (`finish_posts_from_staging`, 271 ms, shared with the one-worker path).


## The permlink insert beside the lookups (#584)

After #583, Stage A still ran two serial steps of the posts phase in partitions on its own session: Step 3's
`hive_permlink_data` insert (343 ms per batch on steem-20, 2026-12-04) and `finish_posts_from_staging` (Steps 5b–8,
271 ms).

### What changed

The post id reservation and Step 3 (`insert_batch_permlinks_and_categories`) moved out of `prepare_posts_partitions`
into `draw_posts_partitions_ids(parts, first_block)`. It runs on Stage A's connection in the same parallel step as
the post workers' `resolve_post_keys_partition` shares, each in its own transaction. `prepare_posts_partitions(start,
first_block)` then reads the saved `post_id_base` and `post_parts` and only resolves `_post_rows`. The insert's
time now overlaps the lookups instead of following them.

The permlink and category inserts are the same statements, on the same `_comment_staging` and its statistics, as
the one-worker path's `stage_comment_ops` runs. They draw a sequence value for every candidate in their plan's order,
so the ids are unchanged; neither the candidate set nor its statistics depend on the lookups. Splitting the insert,
or inserting only the permlinks the lookups found missing, would change that order, and with it
`database_api.list_votes` `by_voter_comment`. That stays out of scope.

What the lookups may see of the concurrent insert does not change what step 3 resolves. A permlink the insert adds
names no `hive_posts` row, so the lookups find the same live rows either way. A permlink id the lookups missed is
found by `prepare_posts_partitions`, as before. Whether the lookups see the batch's `post_id_base` only changes
whether they skip the reserved ids, which no row has before step 4.

### Restart and deadlock retry

The ids are drawn once per batch: `draw_posts_partitions_ids` does nothing for a batch whose `post_id_base` is set,
so a deadlock retry of the parallel step, which runs every task again, draws nothing twice. A replay after the draw
committed takes the prepared path (`posts_prepared`), as a replay after `prepare_posts_partitions` did before. It
reruns the staging and lookups, skips the reserved ids, and keeps the saved number of partitions.
`--test-pipeline-kill=post_keys_resolved:F` now exits after the lookups and the draw have committed, before the
resolution.

### Checked

`tests/sql/posts_partitions_equal.sql` draws the ids before the lookups in one run and after them in the others, and
draws again after a repeated share, as a retry does. A further run restarts after the draw and the lookups have
committed, before the resolution, with fewer shares. It must keep the three partitions the draw saved. Every run
must leave the tables of the one-transaction phase, ids, sequences and staged tags included.

### Not done

`finish_posts_from_staging` (Steps 5b–8) stays serial and shared with the one-worker path. Its steps update the rows
the partitions wrote, and its staged tag and notification orders follow its own statements. The serial time this
change saves is at most the shorter of the permlink insert and the lookups. The steem-20 lockstep run is the
operator's check.


## The op bodies out of the posts phase's staging, and Steps 5b, 5c and 6 on the post workers (#586)

After #584, the posts phase in partitions still ran about 2.2 s of serial work per batch on Stage A's session on
steem-20 (134c611a, 9.6k-block batches): `prepare_posts_partitions` 919 ms, `stage_posts_partitions` 622 ms and
`finish_posts_partitions` 675 ms. No profile of 1966dbb9 (#584) at 13–30M exists; this change was chosen from the
statements of those three steps and from the #472 profile of the one-transaction phase
(`docs/measurements/posts-phase-profile/`), scaled to the batch size.

### What changed

- **Op bodies stay in `_ops_staging`.** `_comment_staging` no longer copies each comment op's body (`op_body`): every
  body over the toast threshold was written to its toast table again, once per batch, and `_post_results` copied it a
  second time. The fields the phase reads come out of one `jsonb_to_record` of the body (author, permlink, parents,
  `json_metadata`, the op's own parents for Step 7b), and `post_staging_results(from, to)` joins the bodies back from
  `_ops_staging` for the rows returned to Python's body merge. `_post_results.op_body` is left NULL; only
  `restore_batch_post_results` fills it, as before.
- **`delete_create_pairs`** looks the deleted pairs up in `_comment_staging` (its `(author, permlink)` index) instead
  of reading every comment op's body in `_ops_staging` again. It runs twice per batch (stage and finish). On shape
  9381e39f59cb with production's statistics the old form plans as a nested loop that scans every comment op per
  delete; the new one probes the index per delete.
- **Steps 5b, 5c and 6 per partition.** `apply_posts_partition` now also adds its partition's result rows to
  `_post_results` (the first ops, from `_post_rows`, and Step 5b's edits), updates its edited rows' `updated_at`,
  `active` and `block_num` (Step 5c) and applies the batch's comment_options ops to its rows (Step 6). It finds a
  pair's live row by the ids `resolve_post_keys_partition` looked up, not by three name probes per op. A post's
  comment_options ops go to the partition of its author and permlink ids, as its comment ops do. The partition locks
  the live rows from before the batch that its delete and comment_options ops name, with the rows it edits, in id
  order. The one-worker path runs the same steps whole: `apply_comment_edits` and `apply_comment_options`.
- **New permlink ids from the draw.** `insert_batch_permlinks_and_categories` keeps the permlinks it inserts and
  their ids in `_batch_permlinks`, through a data-modifying `WITH`. `prepare_posts_partitions` takes a new permlink's
  id from there instead of probing `hive_permlink_data`'s 9 GB permlink index once per new post. The insert statement
  is the same and is planned on its own, so its ids are drawn in the same order. A row left from an earlier batch is still
  correct, so a replay whose draw was skipped can read it; it also falls back to the probe.
- **The result rows are read in shares.** `finish_posts_partitions` returns the batch's number of comment ops. Once
  its transaction has committed, `Blocks._fetch_post_results` reads `post_staging_results` in contiguous seq_id shares
  on the post workers' connections at once. Each session detoasts and converts its share's bodies to text.

### Order of the drawn ids

Step 3's permlink insert draws a sequence value for every candidate in the order its plan reads `_comment_staging`
(#584). This change keeps that table's rows, their physical order and their statistics as they were. The fill is the
same two window functions. Its last sort is by operation order, which an explicit `ORDER BY s.id` now states; the
shape plans it without an extra sort. The normalization and replay updates are the same. The analyzed columns are
the same, and the bodies were never among them. The fill is not split across the workers for this reason: rows
inserted by several sessions at once would land in another physical order.

### Restart and deadlock retry

No commit point was added. An `apply_posts_partition` that finds its partition recorded still adds its result rows,
which a replay's `stage_comment_rows` cleared, and then returns. Re-running a partition skips rows already there, so a
deadlock retry of the step, which runs every partition again, adds no row twice. Steps 5c and 6 commit with the
partition's hive_posts rows and are skipped with them. The result rows are read after the last step's commit. A
replay after it restores them (`restore_batch_post_results`), as before.

### Checked

`tests/sql/posts_partitions_equal.sql` now reads the partitioned runs' result rows in two seq_id shares. Its batch also
sets the comment_options of a reply of the earlier batch (a live row from before the batch, locked and updated by its
partition) and of a missing post. Every run (installed foreign keys, partitions, replay after one partition committed,
restarts before and after the draw) must leave the one-transaction phase's tables and results. Ran:
`aidev test run --slot full --suite checks --with-stack -- --rerun` on it and on `massive_sync_reply_parents.sql`,
`post_batches_staged_join.sql`, `massive_batch_block_by_block.sql`, `pipelined_stage_order.sql`,
`staging_autovacuum_off.sql` and `post_count_maintained.sql`. All passed.

### Not done

Still serial on Stage A's session: the `_comment_staging` fill (now without the bodies), Step 2b, the recursive
resolution and its `hive_category_data`, `hive_communities` and `hive_roles` probes, Steps 5d–5e's tag staging
(the staged `ord` is the operation order across all posts), the deletes and replay (Step 7), and Steps 7e–8. The
serial time per batch and the time to 20M are the operator's steem-20 lockstep measurement.


## Each partition reads only its own part, and the recursion only the batch's nested replies (#602)

After #586 every `apply_posts_partition` call still did whole-batch work before filtering to its part. Its Step 6
called `batch_comment_options()`, which scans, parses and sorts every comment_options op of the batch, and its
Steps 5b and 5c self-joined all of `_comment_staging`'s edits before joining `_post_rows` on `part`, which had no
index. With N partitions the parse and the sort ran N times. `prepare_posts_partitions`' recursive resolution put
every post live before the batch that a reply names into its first level, and every level joined the working rows to
all of the batch's first comment ops.

### What changed

- **comment_options parsed once, by the lookups.** Each `resolve_post_keys_partition` share picks, among its own
  pairs, the last comment_options op that Step 6 applies (leaving out a replayed pair's ops from its `replay_from` on,
  as `batch_comment_options` does) and parses it into `_post_keys`' `co_` columns (`has_options`). The parse is
  divided among the post workers. `prepare_posts_partitions` copies the pairs with options into `_post_options` with
  their partition, computed from the pair's author and permlink ids with the same hash as `_post_rows.part`, and
  their live row from before the batch. A partition updates and locks only its `_post_options` rows, through
  `_post_options_part_idx`. The one-worker path keeps `apply_comment_options` and `batch_comment_options`. The Step 7b
  replay still reads its comment_options ops from `_ops_staging` in operation order.
- **Edits reached from the partition's own rows.** `_comment_staging.first_staging_id` names the op id of each op's
  pair's first op. The fill takes it from the window that already gives `is_first` (`first_value` over the same
  window), so the fill sorts no more than before. `_post_rows` carries its op's `staging_id`. Steps 5b and 5c in a
  partition start from its `_post_rows` (`_post_rows_part_idx`) and reach the edits through
  `_comment_staging_first_staging_id_idx`, a partial index on the edits only. They no longer self-join. The fill
  inserts the same rows in the same order, and Step 3's permlink insert reads no new column, so the permlink and
  category ids keep their draw order. A first form computed the first op's seq_id instead (`min(seq_id)` over the
  pair, around a subquery). It planned one more sort of the whole fill, bodies' `json_metadata` included, on the
  serial stage, and was dropped.
- **The recursion over the batch's nested replies only.** A reply to a post live before the batch is resolved under
  that post's `_post_keys` row in one join (`ops.pre_`). The recursive term joins each level only to `nested`, the
  replies whose parent is a post of the batch, which a materialized CTE holds with only the columns the recursion
  needs. The Step 5 resolution of a reply under its parent is `reply_post_values`, a SQL function the planner inlines
  into both places: no Function Scan, the same `hive_category_data`, `hive_communities` and `hive_roles` index
  probes. Every id, depth and column is resolved as before: a reply's parent is still the pre-batch row when one
  exists for its parent's pair, and otherwise the post a first comment op of the batch creates.
- `posts_partitions_version()` is 4: a replay of a batch whose partitions committed under version 3 applies them
  all again.

### Checked

`tests/sql/posts_partitions_equal.sql` adds a run in four partitions (four lookup shares). Its batch also gives
comment_options to a post between two of its three edits. Every run must still leave the one-transaction phase's
tables, ids, sequences, tags and result rows, and the edited posts their fixed values. Ran
`aidev test run --slot full --suite checks --with-stack -- --rerun` on it and on `staging_autovacuum_off.sql`,
`massive_sync_reply_parents.sql`, `post_batches_staged_join.sql`, `massive_batch_block_by_block.sql`,
`pipelined_stage_order.sql` and `post_count_maintained.sql`. All passed. With Step 6 reading another partition's
`_post_options` rows, the equality test fails.

On shape 9381e39f59cb with the worktree's code (`aidev db shape plan --candidate`), at the staging statistics the
shape holds (a few hundred `_post_keys` rows), partition 1 of 4:
- Step 6's rows: cost 55.38 (`batch_comment_options` over `_ops_staging`, `_replay_pairs` anti-join, `_post_keys`
  and `_batch_permlinks` joins) → 15.72 (`_post_options_part_idx`, then `hive_posts_ux1`);
- Step 5c's rows: 19.76 (seq scan of `_comment_staging` and a self-join) → 10.95 (`_post_rows_part_idx`, then
  `_comment_staging_first_staging_id_idx`);
- the `_comment_staging` fill: two sorts and two window aggregates, as before (cost 1.61 → 1.62);
- the resolution: 624.21 → 164.14. The recursion's estimated working table falls from 975 rows to 10, since the
  pre-batch parents left its seed.
The shape's staging tables hold no batch-sized statistics, so these costs show the plan shapes, not their size at
13–20M.

### Not done

Still serial on Stage A's session: the `_comment_staging` fill and Step 2b, the resolution's remaining passes (the
`ops` join, the recursion's levels, the `_post_rows` insert and its ANALYZE), and Steps 5d–8. The serial time per
batch (≤ 1.1 s for prepare + stage + finish) and the time to 20M are the operator's steem-20 lockstep measurement.

## Stage B's flush and notifications beside its lanes (#603)

After #602, Stage A of the steem-20 lockstep run C (13–20 M, 723 batches) took 2.42 s per batch and Stage B 3.46 s,
so Stage A waited for Stage B and cuts to Stage A no longer shortened the run.

### What was serial

Stage B ran Phase 4 (the votes→payouts, reblogs, follows and post tags lanes, with the body merge beside them), then
4b, then the post data flush (Phase 5), then the notifications (Phase 6), each after the one before. Phase 5 and 6
did not need that order:
- **The flush** writes `hive_post_data`, `hive_mentions` and `post_data_applied`, which no lane reads or writes, and
  reads, besides the body merge's `PostDataCache`, only account names and the `hive_posts` columns Stage A writes
  (`author_id`, `counter_deleted`, `block_num`, for the mentions). On #527's 10–30 M run it took 2,372 s of Stage B's
  12,519 s, 1.19 s per batch, all of it after the longest lane.
- **The notifications** read `_post_results_b` (Stage A's handoff), `hive_reblogs` (reblogs lane), the follow events
  and `_batch_mute_changes` (follows lane), and the mute lists (follows lane). They read neither the votes lane's
  `hive_votes` and payout columns nor what 4b writes (`hive_accounts` metadata, `lastread_at`, `post_count`). Their ids
  come from `notification_id(created_at, type, counter)`, not a sequence, so the order in which they run does not
  change them. In a lockstep replay HAF's irreversible block is older than 90 days, so they (and the flush's mentions)
  are skipped, as before; near head they run.

### What changed

`Blocks._run_stage_b` now runs, at once:
- the four lanes as before;
- on Stage B's thread, the body merge and then the flush (`cache_merge`, `flush`);
- when the batch is inside the notification window, a `notify` lane that waits for the follows and reblogs lanes and
  then runs the three notification flushes on their connections, as Phase 6 did. A failed follows or reblogs lane fails
  it without running them.

4b runs once all of them have ended, as before, so the `hive_accounts` writers stay serial after the follows. The
notification window (`block_before_irreversible('90 days')`) is read on Stage B's connection before the lanes start,
since the votes lane uses that connection in `MASSIVE_WITH_INDEXES`. The boundary vacuum still runs after the flush,
with no flush in flight. Stage B's critical path goes from the longest lane plus 4b, the flush and the notifications
to the longest of: the votes lane, the post tags, the body merge plus the flush, and the follows or reblogs plus the
notifications; then 4b, the vacuum and the staging reset.

**Times.** `flush` and `notify` move from Stage B's sequential phases to its lanes on the B line, and out of
`[PHASE-SUMMARY]`, whose `total` keeps only phases that do not overlap: both now lie within `parallel`. The B line
gives their lock waits as `lock_wait_flush` and `lock_wait_notify`, and the post tags' as `lock_wait_tags`; `all` is
unchanged.

### Restart and kill safety

Nothing a step commits changes. The flush commits its bodies with `post_data_applied`, so a replay of the batch skips
the body merge and the flush as before, whether a lane failed or the process died beside it. The notifications insert
`ON CONFLICT DO NOTHING` on their computed ids, so a replay that runs them again adds nothing. `flush_committed`
(above) now exits once every lane and 4b have committed, so it never cuts the votes lane between its id draw
(`draw_vote_ids`) and its upserts, which a replay would draw again; `payouts_committed` and `tags_committed` are
unchanged.

### Checked

- `tests/utils/test_pipelined_massive_sync.py`: the flush and the notifications run while the votes lane is still
  in its preparation, the notifications only after the follows and reblogs have run, a failed reblogs lane fails Stage
  B without notifications or 4b, and `flush_committed` exits after every lane has committed and before the vacuum.

### Not measured here

The breakdown of run C's 3.46 s by lane (item 1 of #603) needs that run's `[STAGE-TIMING] stage=B` lines, which
workflows cannot read on steem-20. The gain is estimated from #527's flush share only; the next steem-20 lockstep
run's B lines show it, with `flush` and `notify` among the lanes. The issue's other options were not taken here:
splitting the payouts' op scan or the vote preparation further, and moving the posts phase's permlink insert off
`draw_posts_partitions_ids`. Which lane is longest once the flush is off the serial tail is what that run's B lines
decide.

## Stage B's vote preparation and follows lane (#606)

The 2026-12-05 rebuild (hivemind aidev-14ba425d, #603's B line) gave, per batch at 13–20 M: Stage B 4.00 s against
Stage A's 3.50 s; the `votes_payouts` lane 3.36 s, of which `votes_prepare` 1.71 s (`votes_resolve` 0.43 s); the
`follows` lane 3.15 s; the flush 1.90 s, of which 0.78 s `lock_wait_flush`. Both long lanes set the critical path, so
this change shortens both.

### Vote preparation: every partition parses its own share

`votes_prepare` was three steps: `prepare_votes_from_staging` on one session parsed every vote op and
`effective_comment_vote` op of the batch, grouped them per voter, post and block, looked up the accounts, and ranked
every row (`ord`, a `row_number()` over the batch); the resolve partitions then looked up the posts; `draw_vote_ids`
drew the ids. Only the 0.43 s resolve ran in parallel. Now:

1. `prepare_votes_partition(_part, _parts)`, one per vote worker at once: takes the ops of the posts whose
   `hashtext(author/permlink) % _parts` is its own (the split the resolve and payout partitions already used), parses,
   groups and looks up the accounts of only those, into a temporary `_vote_batch` of its session, then resolves and
   folds them into `_vote_folded` in the same transaction, as the resolve did.
2. `draw_vote_ids(_parts)`, on `Votes.db`: draws the ids in the order of each folded row's first resolved block, then
   voter, author and permlink, the order the batch-wide `ord` gave (a folded row took its first resolved row's
   `ord`, and within a row the names are fixed, so the smallest `ord` is the smallest block). The same comparison of
   the same text values in the database's collation gives the same order, so every id is drawn as before.

`_vote_batch` is a temporary table so that each session's analyze gate describes its own fills and no partition waits
on another's `ANALYZE`, whose `ShareUpdateExclusiveLock` lasts to the end of the transaction. The shared table is
dropped; partition 0 drops the `_vote_folded` rows of partitions a run with more workers left, and the draw reads only
partitions below `_parts`. A deadlock retry or a replay runs every partition again, which replaces its rows; nothing
commits an id before the draw, as before. `votes_draw` times the serial draw; `votes_resolve` now times the whole
parallel step, the parse included.

### Follows lane: one statement for the parse

`process_follows_for_blocks` parsed the batch's follow ops in a PL/pgSQL loop, an exception block (a subtransaction)
per op for the inner JSON, and one-row `INSERT`s into `_follow_actions`, `_mute_actions` and `_follow_notifications` per
account named. Production's `pg_stat_statements` over 0–33 M (`docs/measurements/posts-phase-profile/data/production/`)
counts 155.7 M of those `_follow_actions` inserts and 133.3 M notification inserts in 33,270 calls; the function took
4,918 s, of which its listed statements about 3,100 s. Now:

- one `INSERT … SELECT` parses every op into `_follow_ops` (one row per op that takes effect), skipping an op wherever
  a check of the loop was true (a NULL check, e.g. a JSON null first element or author, does not skip, as in the loop);
  `pg_input_is_valid(…, 'jsonb')` replaces the exception block. Each op's `seq_before`, a running sum of what the ops
  before it used, gives every action and mute reset the `op_seq` the loop's counter gave;
- three set-based inserts fill `_follow_actions`, `_mute_actions` and `_follow_notifications` from it;
- the resets, rare, still run one by one in op order, each dropping the follower's list actions of earlier ops
  (`op_seq <= seq_before`), as the loop's delete of what it had collected so far did.

Phase 2 is the same set of statements with two changes. `_final_actions` is stored in `(follower_id, following_id)`
order, the key order of the lists' primary keys, so the upsert into `follows` (1,319 s in the same profile, 4.6 M
blocks read) and the deletes walk the indexes in order, not in name order. And the following/followers counters are
one `UPDATE` of each account's net change instead of six statements, two per kind of change; the three changes act on
distinct pairs (the dedup keeps one follow group action per pair), so the sums are the same.

### lock_wait_flush: the batch's `_batch_queue` row

The flush ends with `UPDATE _batch_queue SET post_data_applied` on the batch's row. The follows lane set
`follows_applied` on the same row right after its Phase 1, and held the row lock until it committed, through all of
Phase 2; the post tags lane sets its marker as its last statement. Since #603 the flush runs beside both, so it waited
for the follows lane's Phase 2 to end before it could commit. `follows_applied` is now the follows lane's last
statement, as `post_tags_applied` is the tags lane's, so each marker holds the row only for its commit. The flush still
reads nothing the follows write, and the marker commits with the lane's work as before. With the flush off the
critical path the wait cost no batch time, but it held the flush's connection and transaction open.

### Checked

- `tests/sql/follows_set_based.sql`: the loop of #603, kept in the test, against `process_follows_for_blocks` on 50 ops
  that cover each skip, every action and reset with actions before and after it, filtered names, accounts created
  after an action's block and the 6 M legacy form: the same lists, counters, mute changes, notification events,
  returned notifications and marker, after the phase and after its replay.
- `tests/sql/votes_partitioned_upsert.sql`: the partitions against `process_votes_from_staging`, ids included, with
  stale rows of a run with more partitions; `tests/sql/vote_batch_analyze_gate.sql`: the gate on the temporary table.
- `tests/utils/test_votes_workers.py`, `tests/utils/test_pipelined_massive_sync.py`: the call order and the times.

### Not measured here

Workflows cannot read steem-20's logs or database, so neither gain was measured on production. The next steem-20 run's
B lines show `votes_resolve`, `votes_draw`, `follows` and `lock_wait_flush`. What this does not do: split the follows'
Phase 2 across connections (the counter updates of different followers meet on the followed accounts' rows), or touch
`payouts` (0.86 s) and `votes_upsert` (0.80 s), the rest of the votes lane.

