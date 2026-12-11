# hive_votes in post order

Massive sync writes votes in block order. A post collects its votes over about a week,
mixed in with every other vote of that week, so they end up about 0.67 heap pages apart.
Reading a post's votes (`top_votes`, `observer_vote`, `active_votes`) then reads about one
heap page per vote. That made `hive_votes` the table with the most physical reads on
api.syncad.com.

## What a sync from scratch does

An initial sync orders `hive_votes` in its finalization, which runs beside HAF's index
phase, not at the switch to MASSIVE_WITH_INDEXES, where HAF's replay waits for hivemind's
index restore (lockstep pacing, haf#589). On a thread of its own, started by the index phase
right before finalization (`DbState._start_votes_ordering`) beside the other tables' index
restores, it does four things (`DbState._order_hive_votes_by_post`); the vacuums before
finalization's fills wait for it on their hive_votes task (`DbState._finish_votes_ordering`).
Where batches follow the index phase (the switch to MASSIVE_WITH_INDEXES), the ordering
waits for finalization and runs on that task itself:

1. It drops the two indexes massive sync kept, the primary key and the
   `(voter_id, author_id, permlink_id)` unique constraint, and `hive_votes_block_num_idx`,
   if the switch built it (see below).
2. It builds `hive_votes_post_id_block_num_rshares_vote_is_effective_idx` from its
   registered command, which is `CREATE INDEX IF NOT EXISTS`. `CLUSTER` needs an index to
   name the order, and refuses an invalid or partial index. The switch to
   MASSIVE_WITH_INDEXES has already built this one for the batches, and then the command
   does nothing. Only a sync that reaches finalization without that switch builds it here.
3. It runs `CLUSTER hivemind_app.hive_votes USING hive_votes_post_id_block_num_rshares_vote_is_effective_idx`.
   This rewrites the heap in `(post_id, block_num, rshares, is_effective)` order and rebuilds
   every index the table has, each with a scan of the new heap of its own. After step 1 that
   is only the order index. Any index led by `post_id` stores a post's votes together, which
   is what the reads need. This one is the index the recompute of the posts' vote aggregates
   reads (an index-only scan), so `CLUSTER` leaves the recompute what it needs.
4. It runs `ANALYZE` on the table, so the recompute and the index builds plan with the new
   heap's statistics. The vacuums before finalization leave `hive_votes` to it. The
   table's visibility map, which the rewrite leaves empty, is set after live by the
   VisibilityWatch (see "The ordering's vacuum after live (#621)" below).

Until #601 the order index was `hive_votes_post_id_voter_id_idx`, which no batch builds, so
step 2 built it every time: 1,175 s of the 2,158 s ordering on the steem-20 replay
`20261206-aidev-546e61b4`, where HAF's own index builds ran beside it.

Then, beside the recompute, a task of finalization's fills builds the table's missing
registered indexes from their registered commands and the unique indexes of the primary key
and the unique constraint (`DbState._restore_votes_constraints`), all at once, each on a
connection of its own: five builds on mainnet (`block_num`, `(post_id, voter_id)`,
`(voter_id, last_update)` and the two constraints'). Until #619, HAF's restore built the
three registered ones one after another on a single connection, beside the two constraint
builds, and that serial chain (about 870 s on the steem-20 replay `20261207-aidev-3f61d135`)
outlasted the recompute, so hive_posts' index restore waited for it. These sessions turn
`synchronize_seqscans` back on (hivemind's connections turn it off), so their heap scans
share one pass over the table. Beyond three builds at once they share three sessions'
`maintenance_work_mem` (a fifth less than one each, for five builds), which keeps the
server's memory use where it was and still leaves each sort one merge pass.
`CREATE UNIQUE INDEX` takes the `SHARE` lock other index builds also take; `ALTER TABLE
... ADD CONSTRAINT` would hold `ACCESS EXCLUSIVE` for the whole build. Once all finish,
`ADD CONSTRAINT ... USING INDEX` makes the two indexes the constraints, which changes only
the catalog, and HAF's restore of the table records the registered ones as restored (each
`CREATE INDEX IF NOT EXISTS` finds its index built). Nothing
writes `hive_votes` between step 1 and this point: the batches have ended, and
finalization reads the table only. No part of the recompute needs these indexes. The
notification fills, which do, run after it. Until #620, hive_posts' index restore waited
for this task, because an index build's snapshot, taken before the recompute committed,
keeps every row version the recompute replaced visible to that restore (#486). HAF's own
index builds keep them just the same for as long as finalization runs, and the compaction
in live sync (#617) drops them either way. Now the restore starts when the recompute ends,
and each of its builds waits only for memory: hivemind's index builds hold their
`maintenance_work_mem` in one ledger (`hive/db/index_build_memory.py`), whose budget is
the larger of the two groups' totals (hive_votes' five builds sharing three sessions,
hive_posts' builds on `--finalization-workers` connections sharing three sessions), and a
hive_posts build starts once the hive_votes builds still running leave room for its share.

Before step 1 the thread's session raises `maintenance_work_mem` and
`max_parallel_maintenance_workers` to a floor sized from the database server, keeping a
server value that is higher (`DbState._raise_votes_order_maintenance_settings`). See
"Maintenance settings" below.

The recompute's first step, `prepare_posts_children` (the child counts and the muted
posts' descendants, about 15 min on mainnet), reads only `hive_posts`, which nothing writes
between the end of the batches and the recompute. It runs on a task of its own in the same
round as the ordering and the vacuums (`DbState._prepare_posts_children`), so the recompute
after the ordering starts with its ranges. The round leaves the recompute's scratch tables
(`__post_children` and the like) unvacuumed, as that task drops and truncates them.

At the switch to MASSIVE_WITH_INDEXES, the index restore builds only the two `hive_votes`
indexes those batches read (`DbState._build_votes_batch_indexes`), each on a connection of
its own with the same floor: `hive_votes_block_num_idx`, through which a batch finds its
voted posts, and `hive_votes_post_id_block_num_rshares_vote_is_effective_idx`, from which
`update_posts_rshares` sums those posts' votes (an index-only scan on the production shape,
as before). The vote upsert names the unique constraint, which massive sync kept. The ordering
drops `hive_votes_block_num_idx` before `CLUSTER`, and the restore after it builds it again,
whatever HAF holds it as, and leaves the order index as `CLUSTER` rebuilt it. The other two registered indexes, `(post_id, voter_id)`
and `(voter_id, last_update)`, are read by no batch query, and the batches no longer
maintain them. A sync that goes from MASSIVE_WITHOUT_INDEXES straight to live, or stops at
`--test-max-block`, builds neither at the switch.

The BM25 index and the freeze of `hive_post_data` it waits for (#548) left the switch too.
Finalization starts the BM25 task first, before its vacuums: it freezes `hive_post_data`
and then builds the index, beside the vacuums and the ordering. Nothing finalization writes
is read by the build. It indexes `hive_post_data`, and its predicate reads
`hive_posts.depth`, which the recompute does not change. hive_posts' index restore waits for
the build, for the reason given above. No batch query reads the BM25 index, and the build in
finalization covers the posts the batches wrote.

The sync log reports the step's added time:

```
[MASSIVE] Ordered hivemind_app.hive_votes by post_id in <s> (index build <s>, CLUSTER <s>, ANALYZE <s>); <n> of <m> pages all-visible, the VACUUM left to live sync's visibility watch; maintenance_work_mem <v>, max_parallel_maintenance_workers <n>, max_parallel_workers <n>
```

Live sync's VisibilityWatch vacuums the table once no snapshot older than its round is open,
after #617's compaction of hive_posts, and logs `[VISIBILITY] Vacuumed hivemind_app.hive_votes in <s>`.

If the process stops after `CLUSTER` commits, `pg_index.indisclustered` shows that the
rewrite is done, and the next start skips it. If it stops before the constraints are
rebuilt, the next start rebuilds the missing ones before it replays any batch
(`DbState.ensure_votes_constraints`). It reuses a unique index that was already built,
and the ordering's restore rebuilds them too. A stop before finalization commits leaves
the sync an initial one, so the next start's index phase defers the ordering to its
finalization again. The step runs only during an initial sync
(`DbState.is_initial_sync`). A catch-up massive sync on a node that has already finished
one leaves the table unchanged.

New votes keep arriving in block order at the end of the table. Votes on posts older than
about a week no longer change, and the last week's votes are about 0.1% of the table, so
the ordering stays good without re-clustering.

## Cost

These numbers come from a ZFS clone of api.syncad.com's replayed database (PG 18.7,
`maintenance_work_mem` 4 GB, 4 parallel maintenance workers, 2026-11-16):

| `WHERE post_id = X ORDER BY abs(rshares) DESC, voter_id` | pages/call | cold ms (avg / p95) |
|---|---|---|
| block order, posts >30 days old | 213 | 8.85 / 22.5 |
| block order, posts of the last 7 days | 91 | 1.53 / 6.3 |
| post order, posts >30 days old | 8.5 | 0.85 / 1.42 |
| post order, posts of the last 7 days | 6.6 | 0.37 / 0.77 |

On the clone, a standalone `CLUSTER` took 49 min, including the rebuild of all 8 indexes
(130 GB heap, 232 GB indexes). The vacuum after it took 2 min 54 s. During a sync, only 3 of
those indexes exist when `CLUSTER` runs. The tables stay LOGGED through massive sync, so the
rewrite is WAL-logged.

Afterwards the table takes no extra disk space. While `CLUSTER` runs, the old heap stays in
place until the command commits. The sort also spills to temporary files, roughly the size
of the heap. Expect a transient peak of about twice the heap size (about 260 GB on mainnet).
The primary key and unique constraint are dropped by then and come back after it.

A parallel sort into an UNLOGGED copy, copied back into the truncated table, was tried
instead (hivemind 27c626b3). It writes the table twice, and its copied tuples are neither
frozen nor hinted, so the vacuum after it takes about twice as long. On the steem-20 rebuild
`20261126-bd170b60` it took 2,143 s (sort 772, copy-back 623, index and constraint rebuild
555), against 1,353 s for the `CLUSTER` step on `20261125-bd170b60`. On 40 M synthetic
votes in block order (PG 17, 4.6 GB heap), the two gave identical rows in identical
physical places. `CLUSTER` was faster, through the vacuum, the index restore and a
checkpoint:

| run, mean of 2 | `CLUSTER` | sort and copy-back |
|---|---|---|
| container capped at 1.5 GB, `shared_buffers` 256 MB | 228.5 s | 259.9 s |
| table cached, `shared_buffers` 8 GB | 148.8 s | 165.0 s |

## Why `CLUSTER` stays on finalization's path (#619)

Since #612 the ordering runs entirely beside HAF's index builds, and on the steem-20 replay
`20261209-aidev-56cc1f90` it took 4,299 s (order index 532 s, `CLUSTER` 3,000 s, vacuum
768 s), with hivemind live 22 min after HAF. The alternatives the issue named were weighed
against what the ordering and the steps after it need:

- Dropping the ordering: the table above puts a post's votes at 213 pages per call in block
  order against 8.5 in post order (cold 8.85 ms against 0.85 ms), far outside a 10% budget.
- A sorted copy (`CREATE TABLE ... AS SELECT ... ORDER BY`, or a copy and swap after live):
  its rows get the copying transaction's xid, newer than the snapshots HAF's index builds
  hold for the whole phase, so the vacuum after it can mark no page all-visible until HAF
  is done. `CLUSTER` keeps each row's xmin and freezes the rows older than the horizon.
  The recompute needs that visibility map: on shape 9381e39f59cb its per-range aggregate is
  a parallel Index Only Scan on the order index (cost 3.4 M) with the table all-visible, and
  a parallel Seq Scan of the whole table (cost 24.4 M, 7.2x, for each of its 16 ranges) with
  none of it. Since #621 the recompute keeps the index scan without the map, and the map is
  set after live. A swap would also have to rebind the views on the table, its sequence, grants
  and HAF registrations. After live, it would race the live vote upserts and #617's
  compaction.
- Starting earlier: finalization already starts within seconds of HAF's index phase, and
  building the order index in the last batches is what #612 removed for slowing them.

So the ordering keeps its steps, and the work after it was shortened instead:

- the recompute's `prepare_posts_children` (922 s on `20261208-aidev-56cc1f90`) runs beside
  the ordering, so the recompute after it starts with its ranges (about 330 s);
- hive_votes' index builds after the ordering run all at once instead of three in a row
  (about 870 s on `20261207-aidev-3f61d135`), and hive_posts' index restore waits for them;
- hive_posts' deferred index restore builds its registered indexes on
  `--finalization-workers` connections, with synchronized scans, instead of HAF's one
  connection (that restore and the root_id repair took 444 s on `20261207-aidev-3f61d135`);
  HAF's restore then records them restored.

On 12-09 finalization spent 2,414 s after the ordering, about 315 s of it in the
compaction #617 has since moved after live. Scaling the 12-07 and 12-08 step times to
12-09's load, these changes are expected to take that to roughly 900 s (the larger of
the ranges and hive_votes' parallel builds, then hive_posts' faster restore, the
notifications and the marker), so that finalization (about 5,200 s) ends a few minutes
before HAF's 5,455 s index phase. The builds at once are an estimate, not a
measurement; only a full replay measures them. Its log shows the
`prepare_posts_children executed beside the vacuums`, `Building ... of hivemind_app.hive_votes`
and `Built <n> indexes of hivemind_app.hive_posts` lines.

## Two waits removed from finalization's path (#620)

On the steem-20 replay `20261209-aidev-56cc1f90` of 12-10, finalization (105 min) still
ended 12 min after HAF's 93 min index phase. Its log shows two waits on the critical path,
neither of them work:

- The ordering started at 08:22:40, 181 s after finalization began at 08:19:39, because the
  index phase first restored the other tables' indexes (`follows` the longest). The ordering
  reads and writes only `hive_votes`, which nothing else touches once no batch follows, so
  it now starts on its own thread before those restores. Expected: about 3 min earlier.
- hive_posts' index restore "waited 359 s for the index builds started before the
  recompute": the recompute ended at 09:49:42, and only `hive_votes_voter_id_last_update_idx`
  (1,120 s) was still building, until 09:55:27. The restore now starts when the recompute
  ends, its builds gated by the memory ledger above. With steem-20's numbers (the server's
  `maintenance_work_mem` 4 GB, so five hive_votes builds at 2.4 GB of a 12 GB budget, and
  four hive_posts connections at 3 GB each), three hive_posts builds fit beside the last
  hive_votes build and the fourth connection starts when it ends. Expected: about 6 min
  earlier.

The memory peak stays the 12 GB the hive_votes builds already reach. The other levers the
issue named were left: option 2 (the order index beside BM25) was already the case,
and the order index build now starts before BM25's freeze, still beside it; the 1,120 s build is `voter_id_last_update`, not the
primary key or unique constraint (both done by 09:48:31), and keeping those through
`CLUSTER` would make its one session rebuild them one after another; more memory for
`CLUSTER` risks swap on a host that already swaps through HAF's index phase.

What it costs: in the window from the recompute's end to HAF live, hive_posts' builds now
read beside the last hive_votes build, where they used to start after it. That is I/O in the
window in which hafbe's pre-live steps slowed on 12-10. The ledger caps it at the memory
already in use there, and the builds that used to run after HAF live now run before it,
so whether hafbe's steps gain or lose by it is for the next replay to measure. hive_posts'
builds now also see the row versions the recompute replaced while the last hive_votes build
holds its snapshot, as they do while HAF's own builds run; #617's compaction drops them.

## The ordering's vacuum after live (#621)

On the steem-20 replay `20261210-aidev-56cc1f90` of 12-10, finalization still ended 12 min
after HAF went live. Its critical path was hive_votes: the ordering (index build 805 s,
`CLUSTER` 3,063 s, `VACUUM` 771 s), then the five hive_votes builds (the unique constraint's
1,294 s the longest), then the restore and the vacuum round (195 s).

The `VACUUM` only set the visibility map: `CLUSTER` freezes every row older than its
horizon (it runs with a freeze age of 0), and every vote precedes the ordering. It now runs
after live, in the VisibilityWatch, which vacuums every large table below 95% all-visible.
That watch runs the owed hive_posts compaction first and its own rounds after it, so the
vacuum never runs beside the compaction's `VACUUM FULL`, and it waits for the snapshots
older than its round as before. It runs beside live blocks and blocks none of them. A sync
that stops at `--test-max-block` has no live sync to follow, so it vacuums the table before
it exits (`DbState.vacuum_ordered_hive_votes`), which the CI check below relies on. The
ordering keeps an `ANALYZE`, a sample of the table.

The recompute read the votes through an Index Only Scan of the order index, which needs that
map. With it empty, the planner costs each heap fetch as a random read. On shape
9381e39f59cb, a range of the recompute as wide as the first of its 16 (ids 0..45 M, 182 M
votes) then plans a Bitmap Heap Scan and a sort of its votes, and a call over all post ids
plans a Seq Scan and a sort of all 1.2 billion. The 1/16 ranges of later ids still keep the
Index Only Scan. On the clustered heap, a range's heap fetches read its own pages once, in
order, so `recalculate_posts_votes_and_children` now turns off sequential and bitmap scans,
as `update_posts_rshares` already did. With that, every range plans the Index Only Scan,
whatever the map. Taken over all ranges, the recompute reads the heap once, in parallel and
beside the hive_votes builds. Before, one `VACUUM` read the heap serially ahead of the builds
and dirtied every page. With the map set, as in live or after a rerun, the plans are the same
as before.

Until the watch has vacuumed it, an API read of a post's votes also reads the heap pages that
hold them. In post order those are few: the check below allows at most 0.05 heap pages per
vote.

The issue also asked whether the `_uk` and `voter_id_last_update` builds would finish
sooner with more memory or parallel workers once hive_posts' builds wait. They keep the
current sharing (five builds on three sessions' `maintenance_work_mem`). At 3/5 of the
floor, each sort already merges in one pass, as "Maintenance settings" below describes.
More workers would come from the `max_parallel_workers` pool that HAF's index builds draw
on in the same window. No replay has measured either change, so neither was made.

## Maintenance settings

`CLUSTER` sorts the whole heap in `maintenance_work_mem`. PostgreSQL's default of 64 MB makes
that sort take a second merge pass over mainnet's 1.2 billion votes. It also leaves a
parallel index build one worker, since each participant gets at least 32 MB. The ordering's
session therefore raises, where the server's values are lower:

- `maintenance_work_mem` to `--votes-order-maintenance-work-mem`
  (`VOTES_ORDER_MAINTENANCE_WORK_MEM`, default 1 GB), but at most to an eighth of the server's
  `shared_buffers`.
- `max_parallel_maintenance_workers` to 8, but at most to half the server's
  `max_parallel_workers`.

`--votes-order-maintenance-work-mem=0` keeps both at the server's values.

About 190 MB already merges mainnet's 130 GB heap in one pass, and 1 GB gives each of 9
participants of a parallel build over 100 MB, so a larger floor buys little. The floor comes
from the database server's settings, not from the RAM of the host the indexer runs on: the
two are often different machines (a CI gate cloning a database on a shared server, or a HAF
container limited below its host's RAM). The ordering doesn't run alone either. The other
vacuums before finalization run beside it with the server's own settings, as do the other
tables' index restores where the ordering runs in an index restore (the one a sync that
stops before its finalization runs on its way out). Parallel work draws on the same `max_parallel_workers` pool,
which also bounds the workers the ordering launches. The BM25 build runs beside the ordering
again (since #601), with the server's own maintenance settings: its session raises nothing.
The ordering no longer builds its index before `CLUSTER` when the switch built it, so that
build's sessions no longer overlap the BM25 build either.

Until #558 the floor was min(RAM/16, 8 GB) of the indexer's host with 8 workers. On a CI
gate host with 247 GB of RAM that set 8 GB, twice the shared test server's own 4 GB inside
a 40 GB container, and the server's backends were killed. On that server (`shared_buffers`
16 GB, `maintenance_work_mem` 4 GB, `max_parallel_maintenance_workers` 4,
`max_parallel_workers` 8) the new rule keeps its own values whatever the gate host; on a
server with PostgreSQL's defaults beyond `shared_buffers` 16 GB it gives 1 GB and 4 workers.

`docs/measurements/hive-votes-ordering/` measures this against the unchanged `CLUSTER` on
the same 40 M synthetic votes. Against a two-pass sort it shortens the step by about 40%.
Where one pass is already enough, `CLUSTER` is about 8–29% shorter, through the parallel
rebuild of the table's indexes. Rebuilding the primary key and unique constraint was about a
third of `CLUSTER`. Since #554 `CLUSTER` no longer does that work: the same synthetic votes
show it reading the heap twice instead of four times. The section on #554 in that note gives
what the moved builds cost beside the restore.

## Existing nodes

The upgrade doesn't change an existing node. The node gets the order on its next rebuild
from scratch, or an operator can apply it by hand while hivemind is stopped (about 49 + 3
min on mainnet, under ACCESS EXCLUSIVE on `hive_votes`):

```sql
CLUSTER hivemind_app.hive_votes USING hive_votes_post_id_block_num_rshares_vote_is_effective_idx;
VACUUM (FREEZE, ANALYZE) hivemind_app.hive_votes;
```

A node already clustered on `hive_votes_post_id_voter_id_idx` (hivemind before #601) stores
each post's votes together just as well, and needs nothing.

## Checking it

After a CI sync, `scripts/ci/check_votes_post_order.sql` asserts three things:

- The posts with 100 or more votes span at most 0.05 heap pages per vote.
- `pg_stats.correlation` of `hive_votes.post_id` is at least 0.99.
- At least 95% of the table's pages are all-visible.

On a live node, use the same queries. A node clustered by post has an `id` correlation well
below 1.0, so read the correlation of `post_id`, not `id`.
