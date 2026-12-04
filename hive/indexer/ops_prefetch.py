"""Loading the next massive batch's operations while the current batch is processed."""

import contextlib
import logging
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from time import perf_counter

from hive.conf import SCHEMA_NAME
from hive.db.adapter import Db

log = logging.getLogger(__name__)

# Transaction-local, so the floor ends with the prefetch's transaction and live mode,
# which never prefetches, keeps the server's work_mem.
_RAISE_WORK_MEM = """
SELECT set_config('work_mem',
                  GREATEST(pg_size_bytes(current_setting('work_mem')), pg_size_bytes(:work_mem)) / 1024 || 'kB',
                  TRUE)
"""

_WORK_MEM = "SELECT current_setting('work_mem')"


def raise_work_mem_locally(db: Db, work_mem: str) -> None:
    """Raise work_mem to at least `work_mem` until the end of `db`'s open transaction; '0' keeps the server value."""
    if work_mem != '0':
        db.query_no_return(_RAISE_WORK_MEM, work_mem=work_mem)


# How often OpsPrefetch logs the tally of its loads' sources, besides at its close.
_SUMMARY_EVERY = 100


@dataclass(frozen=True)
class PrefetchedOps:
    """What one prefetch_ops_staging_with_source loaded: up to `loaded_last` (None: nothing), from which source, why."""

    first_block: int
    loaded_last: int | None
    source: str | None
    reason: str | None
    detail: str | None
    rows: int
    insert_seconds: float

    @property
    def blocks(self) -> int:
        return 0 if self.loaded_last is None else self.loaded_last - self.first_block + 1


def prefetch_ops(db: Db, first_block: int, last_block: int) -> PrefetchedOps:
    """Load first_block..last_block into _ops_staging_next in `db`'s open transaction, and log its source.

    The [PREFETCH-SOURCE] line names the source read (the shared operation stage or hafd.operations),
    why the stage was not read, the blocks and rows loaded and the INSERT's time per block.
    """
    row = db.query_all(
        f"SELECT * FROM {SCHEMA_NAME}.prefetch_ops_staging_with_source({first_block:d}, {last_block:d})"
    )[0]
    loaded = PrefetchedOps(
        first_block=first_block,
        loaded_last=row[0],
        source=row[1],
        reason=row[2],
        detail=row[3],
        rows=row[4] or 0,
        insert_seconds=row[5] or 0.0,
    )
    log.info(
        "[PREFETCH-SOURCE] blocks=%d-%d loaded=%d source=%s reason=%s rows=%d insert=%.3fs per_block=%.3fms detail=%s",
        first_block,
        last_block,
        loaded.blocks,
        loaded.source or '-',
        loaded.reason or '-',
        loaded.rows,
        loaded.insert_seconds,
        1000 * loaded.insert_seconds / loaded.blocks if loaded.blocks else 0.0,
        loaded.detail or '-',
    )
    return loaded


class _SourceTally:
    """The loads of OpsPrefetch, by source and the stage's miss reason, with their blocks and INSERT time."""

    def __init__(self) -> None:
        self._loads: Counter[str] = Counter()
        self._blocks: Counter[str] = Counter()
        self._seconds: dict[str, float] = {}
        self._reasons: Counter[str] = Counter()

    def add(self, loaded: PrefetchedOps) -> None:
        source = loaded.source or '-'
        self._loads[source] += 1
        self._blocks[source] += loaded.blocks
        self._seconds[source] = self._seconds.get(source, 0.0) + loaded.insert_seconds
        if loaded.reason is not None:
            self._reasons[loaded.reason] += 1

    @property
    def total(self) -> int:
        return sum(self._loads.values())

    def log(self) -> None:
        if not self.total:
            return
        sources = ' '.join(
            f'{source}={self._loads[source]}/{self.total} blocks={self._blocks[source]}'
            f' per_block={1000 * self._seconds[source] / self._blocks[source] if self._blocks[source] else 0.0:.3f}ms'
            for source in sorted(self._loads)
        )
        reasons = ','.join(f'{reason}:{n}' for reason, n in self._reasons.most_common()) or '-'
        log.info("[PREFETCH-SOURCE] summary loads=%d %s reasons=%s", self.total, sources, reasons)


def join_operation_stage(db: Db, next_block: int) -> bool:
    """Make the context a consumer of HAF's shared operation stage from `next_block` on; False when HAF has no stage.

    Run it before the first prefetch: OpsPrefetch's connection then only reads the context's row.
    """
    joined = bool(db.query_one(f"SELECT {SCHEMA_NAME}.join_operation_stage({next_block:d})"))
    if joined:
        log.info("Operations prefetch reads HAF's shared operation stage where it covers a batch")
    else:
        log.info("HAF has no shared operation stage; operations prefetch reads hafd.operations")
    return joined


class OpsPrefetch:
    """Runs prefetch_ops_staging for one block range at a time, on its own connection and thread.

    What it loads is in an UNLOGGED table and its range only in this object, and no
    marker is written: a process that dies mid-prefetch leaves nothing a restart
    reads, and the restart loads every batch, the replayed one included, from HAF.

    Each load runs with work_mem raised to at least `work_mem` in its own transaction.
    """

    def __init__(self, db: Db, work_mem: str) -> None:
        self._db = db
        self._work_mem = work_mem
        self._log_work_mem()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ops_prefetch')
        self._pending: Future[tuple[int, int | None, float]] | None = None
        self._sources = _SourceTally()

    def start(self, first_block: int, last_block: int) -> None:
        """Start loading first_block..last_block; take() must have collected any earlier load."""
        if self._pending is not None:
            raise RuntimeError('an operations prefetch is already in flight')
        self._pending = self._executor.submit(self._load, first_block, last_block)

    def take(self, first_block: int, last_block: int) -> float | None:
        """Wait for the load in flight; return how long it ran if it covers first_block..last_block, else None.

        A covered range is moved to _ops_staging by load_ops_staging_from_prefetch.
        Re-raises the load's exception.
        """
        if self._pending is None:
            return None
        pending, self._pending = self._pending, None
        loaded_first, loaded_last, seconds = pending.result()
        if loaded_last is not None and loaded_first == first_block and last_block <= loaded_last:
            return seconds
        log.info(
            "Operations prefetch of %d..%s does not cover the batch %d..%d; loading it from HAF",
            loaded_first,
            loaded_last,
            first_block,
            last_block,
        )
        return None

    def close(self) -> None:
        """Wait for the load in flight, discarding it, and close the connection."""
        if self._pending is not None:
            pending, self._pending = self._pending, None
            exc = pending.exception()
            if exc is not None:
                # Nothing reads a discarded prefetch, so its failure loses no data.
                log.warning("Discarding a failed operations prefetch: %s", exc)
        self._executor.shutdown(wait=True)
        self._sources.log()
        self._db.close()

    def _log_work_mem(self) -> None:
        """Log the work_mem each load runs with, read in a transaction that raises it as _load does."""
        self._db.query_no_return("START TRANSACTION")
        try:
            server = self._db.query_one(_WORK_MEM)
            raise_work_mem_locally(self._db, self._work_mem)
            effective = self._db.query_one(_WORK_MEM)
            self._db.query_no_return("ROLLBACK")
        except Exception:
            with contextlib.suppress(Exception):
                self._db.query_no_return("ROLLBACK")
            raise
        log.info("Operations prefetch runs with work_mem %s (server %s)", effective, server)

    def _load(self, first_block: int, last_block: int) -> tuple[int, int | None, float]:
        t0 = perf_counter()
        self._db.query_no_return("START TRANSACTION")
        try:
            raise_work_mem_locally(self._db, self._work_mem)
            loaded = prefetch_ops(self._db, first_block, last_block)
            self._db.query_no_return("COMMIT")
        except Exception:
            with contextlib.suppress(Exception):
                self._db.query_no_return("ROLLBACK")
            raise
        if loaded.source is not None:
            self._sources.add(loaded)
            if self._sources.total % _SUMMARY_EVERY == 0:
                self._sources.log()
        return first_block, loaded.loaded_last, perf_counter() - t0
