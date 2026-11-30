# The hive_votes ordering's maintenance settings (#553)

Finalization orders `hive_votes` by post (`DbState._order_hive_votes_by_post`): it builds the
`(post_id, voter_id)` index, runs `CLUSTER` on it and vacuums. On steem-20 this took
2114–2435 s, `CLUSTER` alone 1490–1643 s. This note measures the same three statements,
on the same data, under different `maintenance_work_mem` and `max_parallel_maintenance_workers`
values.

**Answer:** run the ordering with at least min(RAM/16, 8 GB) and 8 workers, and keep a server
value that is higher. Where the server value is small enough that the sort needs a second
merge pass, this cuts the ordering by about 40%. Where one pass is already enough, it cuts
`CLUSTER` by about 8–29%. Settings alone are not expected to bring steem-20's step under 1500 s if it
already runs with 4 GB and 4 workers (its `pgtune.conf` values, see
`docs/parallel-query-analysis.md`). The "Ordered" log line reports the values the step ran with.

## Setup

- `setup.sql`: 40 M synthetic votes in block order. Each post's votes are spread over the next
  1.3 M votes, as a post's votes are spread over its voting week. The table has the `hive_votes`
  columns, fillfactor 90, the primary key and the `(voter_id, author_id, permlink_id)` unique
  constraint, the two indexes massive sync keeps. That gives 39.9 M rows in a 4.3 GB heap,
  about 1/30 of mainnet's (1.2 billion rows, 17 M pages).
- `run.sql`: a fresh copy of that table in `id` order, a checkpoint, then the step's three
  statements, timed.
- `run.sh`: PostgreSQL 18.4 in a container capped at 3 GB, with `shared_buffers` 256 MB,
  `fsync` and `full_page_writes` off as in massive sync, and autovacuum off. It ran on a
  shared 32-core worker host, so expect noise of about ±20% between repeats.

`CLUSTER` sorts the heap in `maintenance_work_mem`. The sort needs a second merge pass when
its runs (each about `maintenance_work_mem` in size) outnumber the tapes it can merge at once
(one per 272 kB). On mainnet that happens at 64 MB. On this 1/30-size table it first happens
at about 16 MB, so the 16 MB rows below stand for mainnet at PostgreSQL's default.

A parallel index build gives each participant at least 32 MB, so the rows with scaled-down
memory (128 MB, 256 MB) get fewer workers than they ask for. Production's 4 GB and 8 GB do
not have that limit.

## Results

Seconds for each of two repeats.

| maintenance_work_mem, workers | index build | CLUSTER | VACUUM | step, mean |
|---|---|---|---|---|
| 16 MB, 2 (two merge passes, like 64 MB on mainnet) | 15.1 / 15.0 | 95.8 / 102.7 | 6.6 / 10.7 | 122.9 |
| 64 MB, 2 (PostgreSQL's defaults) | 7.5 / 9.9 | 64.7 / 65.7 | 4.8 / 7.2 | 79.9 |
| 1 GB, 2 | 9.5 / 10.5 | 63.8 / 83.9 | 4.3 / 5.3 | 88.6 |
| **1 GB, 8** | 6.5 / 10.7 | 58.9 / 59.8 | 5.1 / 7.4 | **74.2** |
| 128 MB, 4 (steem-20's 4 GB and 4 workers, scaled to the heap) | 16.0 / 8.8 | 66.5 / 68.6 | 4.9 / 4.9 | 84.9 |
| **256 MB, 8** (this change's 8 GB and 8 workers, scaled) | 25.2 / 12.2 | 59.4 / 48.7 | 4.6 / 4.5 | **77.3** |

- The two-pass sort costs most. Against it, 1 GB and 8 workers make the step 40% shorter
  (122.9 s → 74.2 s), with `CLUSTER` 40% and the index build 43% shorter.
- Where one pass is already enough, more memory alone does not help (64 MB → 1 GB, 2 workers).
  8 workers instead of 2 shorten `CLUSTER` by 8–29% (59 s against 64–84 s), because its
  rebuild of the table's indexes runs in parallel. Its sort and heap rewrite stay serial.
- With steem-20's values scaled to the heap, doubling memory and workers shortens `CLUSTER`
  by 20% (67.6 s → 54.0 s) and the step by 9%. The scaled index builds are starved of memory
  per worker (see Setup) and are within noise.
- `CLUSTER` without the primary key and unique constraint (1 GB, 8 workers, one run) took
  37.4 s against 59 s with them. Rebuilding those two indexes is about a third of `CLUSTER`.
  Removing that, together with the order-index build that `CLUSTER` makes redundant, would
  take fewer passes over the heap rather than faster ones. That is the follow-up to #553.
