"""What keeps a backend's lock request waiting, read from a connection of its own while it waits.

A statement run under lock_timeout loses its lock request when it times out, so
what blocked it is only visible while it still waits: pg_blocking_pids() names
the backends holding a lock that conflicts with the request, or queued ahead of
it with a conflicting one. A row lock (an UPDATE waiting for another
transaction's row) shows as a wait on that transaction's id.
"""

import logging
import threading
from types import TracebackType
from typing import NamedTuple

import psycopg2

from hive.db.adapter import Db
from hive.indexer.auto_db_disposer import AutoDbDisposer

log = logging.getLogger(__name__)

# Without pg_read_all_stats (the hivemind role has none), another role's backend
# shows its role and application_name but no backend_type, state, xact_start or query.
_BLOCKERS_SQL = """
SELECT b.pid, a.application_name, a.usename::TEXT AS role, a.backend_type, a.state, a.xact_start::TEXT,
       left(a.query, 200) AS query,
       coalesce(w.relation::regclass::TEXT, 'transaction ' || w.transactionid::TEXT, w.locktype) AS object,
       w.mode AS wanted,
       (SELECT string_agg(l.mode, ', ' ORDER BY l.mode)
        FROM pg_locks l
        WHERE l.pid = b.pid AND l.granted AND l.locktype = w.locktype
          AND l.relation IS NOT DISTINCT FROM w.relation
          AND l.transactionid IS NOT DISTINCT FROM w.transactionid) AS held
FROM unnest(pg_blocking_pids(%s)) AS b(pid)
CROSS JOIN (SELECT locktype, relation, transactionid, mode FROM pg_locks WHERE pid = %s AND NOT granted) w
LEFT JOIN pg_stat_activity a ON a.pid = b.pid
ORDER BY a.xact_start NULLS LAST, b.pid
"""


class LockBlocker(NamedTuple):
    """A backend that keeps a lock request on `object` (in mode `wanted`) waiting."""

    pid: int
    application_name: str | None
    role: str | None
    backend_type: str | None
    state: str | None
    xact_start: str | None
    query: str | None
    object: str
    wanted: str
    held: str | None

    def __str__(self) -> str:
        who = f"pid {self.pid} ({self.application_name or self.backend_type or '?'}, role {self.role or '-'})"
        lock = f"holding {self.held}" if self.held else "queued ahead with a conflicting request"
        since = f", transaction since {self.xact_start}" if self.xact_start else ""
        state = f", {self.state}" if self.state else ""
        query = f", query: {self.query}" if self.query else ""
        return f"{who} {lock} on {self.object} (wanted {self.wanted}){since}{state}{query}"


def lock_blockers(db: Db, pid: int) -> list[LockBlocker]:
    """The backends keeping backend `pid`'s lock request waiting, oldest transaction first; [] when it waits for none."""
    return [LockBlocker(*row) for row in db.query_all_raw(_BLOCKERS_SQL, (pid, pid))]


class BlockerWatch:
    """Within `with`, polls every _POLL_SECONDS what keeps backend `pid` waiting, on a clone of `db` named `name`.

    `blockers` is the last non-empty answer, [] when none was seen. The clone
    opens at the first poll, so a statement done within _POLL_SECONDS opens
    none. A failed poll is logged and ends the watch, never the statement.
    """

    _POLL_SECONDS = 1.0

    def __init__(self, db: Db, pid: int, name: str) -> None:
        self._db = db
        self._pid = pid
        self._name = name
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self.blockers: list[LockBlocker] = []

    def __enter__(self) -> BlockerWatch:
        self._thread.start()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self._done.set()
        self._thread.join()

    def _run(self) -> None:
        if self._done.wait(self._POLL_SECONDS):
            return
        try:
            with AutoDbDisposer(self._db, self._name) as watcher:
                while True:
                    blockers = lock_blockers(watcher.db, self._pid)
                    if blockers:
                        self.blockers = blockers
                    if self._done.wait(self._POLL_SECONDS):
                        return
        except psycopg2.Error as exc:
            log.warning("Cannot read what keeps backend %d waiting for its locks: %s", self._pid, exc)
