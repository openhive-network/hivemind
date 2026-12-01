# hive_votes in post order

Massive sync writes votes in block order. A post collects its votes over about a week,
mixed in with every other vote of that week, so they end up about 0.67 heap pages apart.
Reading a post's votes (`top_votes`, `observer_vote`, `active_votes`) then reads about one
heap page per vote. That made `hive_votes` the table with the most physical reads on
api.syncad.com.

## What a sync from scratch does

When an initial sync first restores its registered indexes, the `hive_votes` restore thread
does four things before it restores that table's other indexes
(`DbState._order_hive_votes_by_post`):

1. It drops the two indexes massive sync kept: the primary key and the
   `(voter_id, author_id, permlink_id)` unique constraint.
2. It builds `hive_votes_post_id_voter_id_idx` from its registered command, which is
   `CREATE INDEX IF NOT EXISTS`. `CLUSTER` needs it to name the order, and refuses an
   invalid or partial index, so this build cannot be skipped or made cheaper.
3. It runs `CLUSTER hivemind_app.hive_votes USING hive_votes_post_id_voter_id_idx`. This
   rewrites the heap in `(post_id, voter_id)` order and rebuilds every index the table has,
   each with a scan of the new heap of its own. After step 1 that is only the index from
   step 2.
4. It runs `VACUUM (FREEZE, ANALYZE)` on the table, to set the visibility map and collect
   statistics.

Then the thread restores the table's other registered indexes on one connection and, on
two more, builds the unique indexes of the primary key and the unique constraint
(`DbState._restore_votes_constraints`), all three at once. These sessions turn
`synchronize_seqscans` back on (hivemind's connections turn it off), so their heap scans
can share their reads. `CREATE UNIQUE INDEX` takes the `SHARE` lock other index builds
also take; `ALTER TABLE ... ADD CONSTRAINT` would hold `ACCESS EXCLUSIVE` for the whole
build. Once all three finish, `ADD CONSTRAINT ... USING INDEX` makes the two indexes the
constraints, which changes only the catalog. Nothing writes `hive_votes` between step 1 and
this point, because the restore runs with the massive pipeline drained. The vote upsert of
the MASSIVE_WITH_INDEXES batches that follow names the unique constraint.

Before step 1 the thread's session raises `maintenance_work_mem` and
`max_parallel_maintenance_workers` to a floor sized from the database server, keeping a
server value that is higher (`DbState._raise_votes_order_maintenance_settings`). See
"Maintenance settings" below.

The restore that follows skips the index from step 1, because it already exists. The other
tables restore their indexes in parallel threads, so they don't wait for this step. Hivemind
builds the BM25 index on another thread at the same time, whether the restore goes straight
into finalization or MASSIVE_WITH_INDEXES batches follow it (they update the index as they
write posts). `CLUSTER` keeps each row's `xmin`, and the rows predate that build's snapshot,
so the vacuum freezes them and marks their pages all-visible beside it.

The sync log reports the step's added time:

```
[MASSIVE] Ordered hivemind_app.hive_votes by post_id in <s> (index build <s>, CLUSTER <s>, VACUUM <s>); <n> of <m> pages all-visible; maintenance_work_mem <v>, max_parallel_maintenance_workers <n>, max_parallel_workers <n>
```

If the vacuum cannot mark the pages all-visible (another app's snapshot is older than the
rows, #459), the VisibilityWatch of live sync vacuums the table again later.

If the process stops after `CLUSTER` commits, `pg_index.indisclustered` shows that the
rewrite is done, and the next start skips it. If it stops before the constraints are
rebuilt, the next start rebuilds the missing ones before it replays any batch
(`DbState.ensure_votes_constraints`). It reuses a unique index that was already built,
and the index phase rebuilds them too. The step runs only during an initial sync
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
tables' index restores, the BM25 build and `hive_post_data`'s freeze run beside it with the
server's own settings, and their parallel builds draw on the same `max_parallel_workers`
pool, which also bounds the workers the ordering launches.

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
CLUSTER hivemind_app.hive_votes USING hive_votes_post_id_voter_id_idx;
VACUUM (FREEZE, ANALYZE) hivemind_app.hive_votes;
```

## Checking it

After a CI sync, `scripts/ci/check_votes_post_order.sql` asserts three things:

- The posts with 100 or more votes span at most 0.05 heap pages per vote.
- `pg_stats.correlation` of `hive_votes.post_id` is at least 0.99.
- At least 95% of the table's pages are all-visible.

On a live node, use the same queries. A node clustered by post has an `id` correlation well
below 1.0, so read the correlation of `post_id`, not `id`.
