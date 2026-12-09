"""Visibility-map coverage of hivemind's large tables, and the watch that vacuums them until it is reached.

Index-only scans read the heap for every page not marked all-visible. A table's
map is emptied when massive sync rewrites it (SET LOGGED, VACUUM FULL), and the
vacuums that follow cannot mark a page while a snapshot older than its rows is
open, which other HAF apps keep open for hours while they sync. Autovacuum may
then not return to the table for a long time, so the watch re-vacuums each large
table once nothing holds the xmin horizon behind its rows any more.
"""

import logging
import re
import threading
from collections.abc import Callable, Iterable, Sequence
from typing import Any, NamedTuple

import psycopg2

from hive.conf import SCHEMA_NAME
from hive.db.adapter import Db
from hive.indexer.auto_db_disposer import AutoDbDisposer
from hive.signals import can_continue_thread

log = logging.getLogger(__name__)

# Fraction of pages all-visible a large table is vacuumed until.
VISIBILITY_TARGET = 0.95
_LARGE_TABLE_BYTES = 1024**3
# Name of the connection each round of the watch measures coverage and the horizon on.
CHECK_CONNECTION_NAME = 'visibility_check'


class TableCoverage(NamedTuple):
    """A table's size and all-visible pages, as pg_class records them at its last vacuum or analyze."""

    name: str
    pages: int
    all_visible: int
    block_size: int

    @property
    def fraction(self) -> float:
        return self.all_visible / self.pages if self.pages else 1.0

    def __str__(self) -> str:
        return (
            f"{self.name} {100 * self.fraction:.1f}% all-visible "
            f"({self.all_visible}/{self.pages} pages, {self.pages * self.block_size / 1024**3:.1f} GiB)"
        )


class HorizonHolder(NamedTuple):
    """Something holding the xmin horizon behind a target transaction id."""

    holder: str
    xid_age: int
    open_for: str | None
    role: str | None = None
    xact_start: str | None = None
    query: str | None = None

    @property
    def who(self) -> str:
        return f"{self.holder} of role {self.role}" if self.role else self.holder

    def __str__(self) -> str:
        opened = f", transaction open {self.open_for} (since {self.xact_start})" if self.open_for else ""
        query = f", query: {self.query}" if self.query else ""
        return f"{self.who}: backend_xmin {self.xid_age} xids old{opened}{query}"


def large_table_coverage(db: Db) -> list[TableCoverage]:
    """Every hivemind table of at least 1 GiB, largest first, with its all-visible pages."""
    rows = db.query_all(
        f"""
SELECT c.relname, c.relpages, c.relallvisible, current_setting('block_size')::INT AS block_size
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = '{SCHEMA_NAME}' AND c.relkind = 'r'
  AND c.relpages::BIGINT * current_setting('block_size')::INT >= {_LARGE_TABLE_BYTES}
ORDER BY c.relpages DESC
"""
    )
    return [
        TableCoverage(
            f"{SCHEMA_NAME}.{row._mapping['relname']}",
            int(row._mapping['relpages']),
            int(row._mapping['relallvisible']),
            int(row._mapping['block_size']),
        )
        for row in rows
    ]


def log_coverage(db: Db, prefix: str) -> list[TableCoverage]:
    """Log each large table's coverage; returns those below VISIBILITY_TARGET."""
    coverage = large_table_coverage(db)
    for table in coverage:
        log.info("%s visibility: %s", prefix, table)
    return [table for table in coverage if table.fraction < VISIBILITY_TARGET]


def horizon_target(db: Db) -> str:
    """The first transaction id not yet assigned: every committed row is older than it."""
    return str(db.query_one("SELECT pg_snapshot_xmax(pg_current_snapshot())::xid"))


# What keeps a vacuum of this database from removing a row version replaced after
# the target, or marking a row written before it all-visible: a backend's snapshot
# or transaction id (datid is NULL for a walsender relaying hot_standby_feedback),
# a replication slot's xmin, a prepared transaction, each with its role and start.
# A backend or prepared transaction of another database counts by its transaction
# id alone: the vacuum's own snapshot keeps every transaction it sees running, of
# any database. Which backends hold it is decided by _holds_horizon.
_HORIZON_HOLDERS_SQL = """
SELECT kind, holder, application_name, backend_type, has_role, own_role, state, xid_age, open_for, role, xact_start,
       query
FROM (
  SELECT 'backend' AS kind, pid::TEXT AS holder, application_name, backend_type, usesysid IS NOT NULL AS has_role,
         coalesce(usename = current_user, false) AS own_role, state,
         CASE WHEN datid IS NULL OR datname = current_database()
              THEN greatest(age(backend_xmin), age(backend_xid))
              ELSE age(backend_xid) END AS xid_age,
         (now() - xact_start)::TEXT AS open_for, usename::TEXT AS role, xact_start::TEXT AS xact_start,
         left(query, 200) AS query
  FROM pg_stat_activity
  WHERE pid <> pg_backend_pid()
  UNION ALL
  SELECT 'replication slot', slot_name::TEXT, NULL, NULL, NULL, NULL, NULL, age(xmin), NULL, NULL, NULL, NULL
  FROM pg_replication_slots
  WHERE xmin IS NOT NULL AND (database IS NULL OR database = current_database())
  UNION ALL
  SELECT 'prepared transaction', gid, NULL, NULL, NULL, NULL, NULL, age(transaction), (now() - prepared)::TEXT,
         owner::TEXT, prepared::TEXT, NULL
  FROM pg_prepared_xacts
) holders
WHERE xid_age > age(%s::xid)
ORDER BY xid_age DESC
"""
_PLAIN_VACUUM = re.compile(r'^\s*vacuum\b(?!.*\bfull\b)', re.IGNORECASE | re.DOTALL)


def _holds_horizon(row: Iterable[Any], own_application_name: str) -> bool:
    """Whether a row of _HORIZON_HOLDERS_SQL holds the horizon, as a vacuum computes it.

    Autovacuum workers and plain VACUUMs do not: the horizon ignores them
    (PROC_IN_VACUUM). Without pg_read_all_stats (the hivemind role has none),
    another role's backend shows its backend_xmin and backend_xid but no
    backend_type, state or query; it counts, unless it has no role at all, which
    of the processes showing a snapshot only an autovacuum worker has. The
    current role's backends named `own_application_name` do not count: the
    sync's own root connection holds only the snapshot of the block it is
    processing, which ends with that block, and the vacuums run beside live
    blocks by design.
    """
    kind, _, application_name, backend_type, has_role, own_role, state, *_, query = row
    if kind != 'backend':
        return True
    if own_role and application_name == own_application_name:
        return False
    if backend_type == 'autovacuum worker' or (backend_type is None and not has_role):
        return False
    return not (state == 'active' and query is not None and _PLAIN_VACUUM.match(query))


def _holder(row: Iterable[Any]) -> HorizonHolder:
    kind, name, application_name, backend_type, _, _, state, xid_age, open_for, role, xact_start, query = row
    if kind == 'backend':
        name = f"pid {name} ({application_name or backend_type or '?'}, {state or '?'})"
    else:
        name = f"{kind} {name}"
    return HorizonHolder(name, int(xid_age), open_for, role, xact_start, query)


def horizon_holders(db: Db, target: str, own_application_name: str) -> list[HorizonHolder]:
    """What holds the xmin horizon behind `target` (a horizon_target), oldest first.

    The current role's backends named `own_application_name` are not counted.
    """
    rows = db.query_all_raw(_HORIZON_HOLDERS_SQL, (target,))
    return [_holder(row) for row in rows if _holds_horizon(row, own_application_name)]


class VisibilityWatch(threading.Thread):
    """Vacuums the large tables below VISIBILITY_TARGET once nothing holds the horizon behind their rows.

    Each round measures coverage (a connection of its own), and returns once every
    large table is at the target. Otherwise it vacuums the tables below it when no
    holder older than the round's target remains, or logs the oldest holder, and
    waits; the wait doubles each round, from `first_delay` up to `max_delay`.
    After `max_vacuums` vacuum rounds that leave a table below the target (churn
    the vacuum cannot keep up with, or a holder it does not see), it stops and
    leaves the table to autovacuum. A failed round is logged and retried. Stops
    on stop() or when the sync shuts down, between statements: stop() does not
    cancel a running vacuum. `db`'s own connection (the sync's root, which runs
    the live blocks) is not counted as a holder.

    `before_rounds`, when given, runs first, with a pause(seconds) that waits
    and returns False once the watch is to stop; it is not retried when it fails.
    """

    def __init__(
        self,
        db: Db,
        vacuum: Callable[[Sequence[str]], None],
        first_delay: float = 30.0,
        max_delay: float = 300.0,
        max_vacuums: int = 5,
        before_rounds: Callable[[Callable[[float], bool]], None] | None = None,
    ) -> None:
        super().__init__(name='visibility_watch', daemon=True)
        self._db = db
        self._vacuum = vacuum
        self._first_delay = first_delay
        self._max_delay = max_delay
        self._max_vacuums = max_vacuums
        self._before_rounds = before_rounds
        self._stopped = threading.Event()

    def stop(self) -> None:
        self._stopped.set()

    def _running(self) -> bool:
        return not self._stopped.is_set() and can_continue_thread()

    def _pause(self, seconds: float) -> bool:
        self._stopped.wait(seconds)
        return self._running()

    def run(self) -> None:
        if self._before_rounds is not None:
            try:
                self._before_rounds(self._pause)
            except psycopg2.Error as exc:
                log.warning("[VISIBILITY] The task before the vacuum rounds failed: %s", exc)
        delay = self._first_delay
        target = None
        vacuums = 0
        while self._running():
            try:
                with AutoDbDisposer(self._db, CHECK_CONNECTION_NAME) as checker:
                    below = log_coverage(checker.db, "[VISIBILITY]")
                    if not below:
                        log.info("[VISIBILITY] Every large table is at least %d%% all-visible", 100 * VISIBILITY_TARGET)
                        return
                    if vacuums == self._max_vacuums:
                        log.warning(
                            "[VISIBILITY] Still below %d%% all-visible after %d vacuums: %s; leaving them to autovacuum",
                            100 * VISIBILITY_TARGET,
                            vacuums,
                            ', '.join(t.name for t in below),
                        )
                        return
                    if target is None:
                        target = horizon_target(checker.db)
                    holders = horizon_holders(checker.db, target, f'hivemind_{self._db.name}')
                if holders:
                    log.info(
                        "[VISIBILITY] Waiting to vacuum %s: the xmin horizon is held by %d holder(s), the oldest %s",
                        ', '.join(t.name for t in below),
                        len(holders),
                        holders[0],
                    )
                elif self._running():
                    log.info("[VISIBILITY] Vacuuming %s", ', '.join(t.name for t in below))
                    self._vacuum([t.name for t in below])
                    vacuums += 1
                    target = None
            except psycopg2.Error as exc:
                log.warning("[VISIBILITY] Round failed: %s; retrying in %.0fs", exc, delay)
            self._stopped.wait(delay)
            delay = min(delay * 2, self._max_delay)
