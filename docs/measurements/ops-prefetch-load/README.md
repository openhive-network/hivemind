# How the ops prefetch loads `_ops_staging_next` (#570)

`hivemind_app.prefetch_ops_staging` (`hive/db/sql_scripts/massive_sync.sql`) loads the next
massive batch's operations into the unlogged `_ops_staging_next`. It used to `TRUNCATE` the
table and `INSERT ... ORDER BY id` into it with its two indexes in place. This note measures
that and three other ways of loading the same rows, on one fixture range.

**Answer:** keep the table, drop its two indexes, `INSERT ... ORDER BY id`, then build the
indexes (variant B, now in `prefetch_ops_staging`). It dirties 12% fewer shared buffers than
before, hits 62% fewer and runs about 20% faster. The bulk paths (CREATE TABLE AS, `COPY ...
FREEZE`) dirty a few more pages and read more. They write through a 16 MB ring (about 2,048
pages), and a batch that does not fit in it has its first pages written out before they are
finished. The index builds and the `ANALYZE` that must follow read those pages back into
shared_buffers. After a CREATE TABLE AS load, the first reader also dirties them again to set
hint bits. `COPY` also sends the whole batch through the client and back.

## Setup

- HAF testnet `bd170b60` (the full slot's `.aidev/test-stack.compose.yml` image): PostgreSQL
  18.7, `shared_buffers` 16 GB, `maintenance_work_mem` 4 GB, `max_parallel_maintenance_workers`
  4. hivemind is installed by the full slot's `install` step, from this tree.
- `fixture.sql`: blocks 1..2001, 89 operations per block, 59 of them staged (votes, comments
  with a ~1 kB body, follows, virtual ops). 1,000 blocks stage 59,000 rows in about 2,075 heap
  pages. That is close to the ~1,900 pages haf#559 measured per 1,000 mainnet blocks.
- `measure.sql`: one warm-up load of 1..1000, then the measured `prefetch_ops_staging(first,
  last)` as massive sync runs it: role `hivemind`, `work_mem` raised to 256 MB
  transaction-locally (`raise_work_mem_locally`). Then one `count(*)` reads the batch after
  commit. Counters come from `pg_stat_statements` (`track = all`, so nested statements count)
  and `pg_stat_io`.
- Variants: A is the code before this change. B is the code after it. C is
  `variant_ctas.sql`. D is `variant_copy_freeze.sql`: `COPY ... TO` a file, standing in for the
  prefetch connection's buffer, then `COPY ... FROM ... (FREEZE)`.

The source tables are warm (`read` near 0). On a production host `hafd.operations` is mostly
read from disk. Those reads are the same in every variant, because each one runs the same
query.

PostgreSQL 18 counts each page a relation is extended by as `written`, so for A and B
`written` is the new heap and index pages. The writes that actually leave shared_buffers show
in `pg_stat_io` as `bulkwrite` writes.

## Results

### Blocks 1001..2000 (59,000 rows)

Three repeats (D two). Counters were the same across repeats to within a few pages, except the time.

| variant | hit | read | dirtied | written | temp blocks | ms | normal extends | bulkwrite writes | first reader dirtied |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A: INSERT with indexes (before) | 370,399 | 2 | 2,352 | 2,352 | 0 | 96–110 | 2,350 | 0 | 0 |
| **B: drop indexes, INSERT, build indexes** | 140,180 | 0 | 2,076 | 2,078 | 348 | 78–82 | 2,076 | 0 | 0 |
| C: CREATE TABLE AS, NOT NULLs, indexes | 80,900 | 64 | 2,107 | 2,176 | 348 | 76–83 | 0 | 64 | 64 |
| D: COPY TO + COPY FROM FREEZE, indexes | 78,379–79,959 | 80 | 2,108–2,112 | 2,209 | 348 | 145–157 + client | 1 | 80 | 0 |

### Blocks 1..2000 as one load (118,000 rows), a batch twice the ring

| variant | hit | read | dirtied | written | ms | bulkwrite writes | first reader dirtied | heap pages | heap resident after |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A | 714,774 | 2 | 4,688 | 4,688 | 188 | 0 | 0 | 4,139 | 4,143 |
| **B** | 279,600 | 0 | 4,141 | 4,143 | 145–151 | 0 | 0 | 4,139 | 4,143 |
| C | 158,477 | 2,176 | 4,198 | 6,401 | 141 | 2,176 | 2,176 | 4,224 | 4,224 |
| D | 154,034 | 2,192 | 4,198 | 6,433 | ~282 + client | 2,192 | 0 | 4,240 | 4,241 |

D's batch was 28 MB of COPY text (14 MB per 1,000 blocks). In production, hivemind's prefetch
connection would have to receive it and send it back.

## Reading

- The index pages A dirties (276 per 1,000 blocks) disappear in B. Built after the load,
  a btree is written outside shared_buffers. The hits that drop (370 k to 140 k) are A's
  index descents for each row.
- In every variant, the batch ends up resident in shared_buffers. Either it was written
  there, or the index builds and `ANALYZE` read it back in. Stage A then reads all of it. The
  ring only moves the batch's first pages out and back in, at the cost of extra writes and
  reads.
- An unlogged table's dirty buffers are not written by checkpoints. B's pages stay dirty in
  shared_buffers until they are read, so the hint bits the first reader sets dirty nothing new
  (0 above). D's `FREEZE` avoids those hint bits, but costs about twice B's time plus the
  client round trip.
- C gives strict id order on disk (`out_of_order` 0). A and B leave the order the
  `INSERT` leaves, the same as before this change (a few hundred rows per 1,000 blocks land on
  an earlier page when a comment does not fit the current one).
- The parallel index builds write their sort runs to temporary files (the temp blocks).
  `max_parallel_maintenance_workers = 0` removes them, but makes B 4% slower (151–156 ms on the
  2,000-block range). `maintenance_work_mem` 64 MB against 256 MB made no difference: a
  batch's index sort fits in either. The prefetch keeps the server's values for both.

## Which source each prefetch read

`prefetch_ops_staging_with_source` reads HAF's shared operation stage (haf#561) when it covers
the batch, else `hafd.operations`. Each load logs one line, and `OpsPrefetch` logs a running
tally every 100 loads and when it closes:

```
[PREFETCH-SOURCE] blocks=4510001-4511000 loaded=1000 source=operations reason=chunk_not_loaded rows=41000 insert=0.181s per_block=0.181ms detail=chunk 4510001..4520000; staged 4490001..4510000 in 2 chunks, consistent block 93000000
[PREFETCH-SOURCE] summary loads=1200 operations=1100/1200 blocks=1100000 per_block=0.181ms stage=100/1200 blocks=100000 per_block=1.102ms reasons=chunk_not_loaded:900,past_head:200
```

`insert` times only the `INSERT` into `_ops_staging_next`, the statement whose
`pg_stat_statements` row splits by source, not the index builds and `ANALYZE` after it.
`per_block` divides it by the blocks loaded, so batches of different sizes compare. The
numbers above only show the format. They are not measured.

`reason` is why the stage was not read, as HAF's chunk registry shows it once the fallback's
rows are loaded and indexed (`operation_stage_miss`, whose comment lists the reasons; a chunk
loaded or dropped since the attach shows as the registry's new state). `miss_unknown` means
the classification itself failed, its error in `detail`; the prefetch is not affected. For a
stage read, `detail` names the chunks the stage's view scans and their rows. A chunk has no
index, so a 1,000-block batch scans its whole 10,000-block chunk, every staged type included.
Comparing `rows` with the chunks' rows gives that scan's overhead.

What HAF's stager (haf `src/sql_serializer/operation_stage.cpp`, `operation_stage.sql`)
predicts the log will show:

- `chunk_not_loaded`: the stager stages only during hived's own massive sync, up to 20,000
  blocks past its fastest consumer, and only while its chunks fit 3% of `shared_buffers`
  (or `psql-operation-stage-cap-mb`). When hived is live, or a consumer needs more than the
  cap, nothing is staged ahead.
- `past_head`: a chunk is staged only once all of its 10,000 blocks are at or below HAF's
  consistent block, so a batch near the head always falls back.
- A stage read costs more per block than a fallback read while `detail`'s chunk rows run about
  10 times `rows`. The next change would then be to read a chunk once for all of its batches,
  or to give the chunks a block index in HAF. That is not decided until a real run's lines
  show it.
