"""hive_posts' compaction runs in live sync when finalization left it owed, once no older snapshot is open.

Finalization's completion marker records the debt in hive_state; live sync's
compaction waits for every snapshot older than its start, then runs VACUUM FULL
under a lock timeout and clears the debt. pg_stat_activity, pg_replication_slots
and pg_prepared_xacts are stubbed: the holders query answers with the rows each
check is given, shaped as the hivemind role reads them.
"""

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import psycopg2.errors
import pytest

from hive.db.db_state import DbState

TABLE = 'hivemind_app.hive_posts'
TARGET = '123456789'
CLEAR = 'UPDATE hivemind_app.hive_state SET hive_posts_compaction_owed = false'
# HAF's index restore as the hivemind role (no pg_read_all_stats) sees it: no backend_type, state or start.
HIVED_INDEX = (
    'backend',
    '255121',
    'hived_index',
    None,
    True,
    False,
    None,
    134_917,
    None,
    'haf_admin',
    None,
    '<insufficient privilege>',
)
# The sync's own root connection, which runs the live blocks.
ROOT = ('backend', '7', 'hivemind_root', 'client backend', True, True, 'active', 40, '00:00:01', 'hivemind', None, '')

VERBOSE = (
    'INFO:  vacuuming "hivemind_app.hive_posts"\n'
    'INFO:  "hivemind_app.hive_posts": found 75700000 removable, 138000000 nonremovable row versions '
    'in 8314192 pages\nDETAIL:  12 dead row versions cannot be removed yet.\nCPU: user: 1.00 s'
)


class _Database:
    """Every connection of the compaction; `polls` are the holder rows of each check, in turn; `events` its steps."""

    def __init__(self, polls: list[list[tuple[Any, ...]]], owed: bool = True, vacuum_errors: int = 0) -> None:
        self.name = 'root'
        self.polls = polls
        self.owed = owed
        self.vacuum_errors = vacuum_errors
        self.holder_checks: list[tuple[Any, ...]] = []
        self.events: list[str] = []
        self.pages = iter([8_314_192, 5_680_000])

    def clone(self, name: str) -> _Database:
        assert name in ('compaction_check', 'compact_hive_posts'), name
        return self

    def query_all_raw(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        assert 'pg_stat_activity' in sql and 'pg_replication_slots' in sql and 'pg_prepared_xacts' in sql
        self.holder_checks.append(params)
        return [*self.polls[min(len(self.holder_checks), len(self.polls)) - 1], ROOT]

    def query_one(self, sql: str) -> Any:
        if 'hive_posts_compaction_owed' in sql:
            return self.owed
        if 'pg_current_snapshot' in sql:
            return TARGET
        if 'pg_backend_pid' in sql:
            return 7
        assert 'pg_relation_size' in sql, sql
        return next(self.pages)

    def query_no_return(self, sql: str) -> None:
        if sql == CLEAR:
            self.owed = False
        self.events.append(sql)

    @contextmanager
    def capturing_notices(self) -> Iterator[list[str]]:
        notices: list[str] = []
        yield notices
        notices.append(VERBOSE)

    def query_no_return_autocommit(self, sql: str) -> None:
        assert sql == f'VACUUM (FULL, VERBOSE) {TABLE}', sql
        if self.vacuum_errors:
            self.vacuum_errors -= 1
            raise psycopg2.errors.LockNotAvailable('canceling statement due to lock timeout')
        self.events.append('compact')

    def close(self) -> None:
        pass


_COMPACTED = ["SET lock_timeout = '5s'", 'compact', 'RESET lock_timeout', CLEAR]


def _compact(db: _Database, wait: int | None = None, enabled: bool = True, running_pauses: int = 10**6) -> list[float]:
    """Run compact_hive_posts_if_owed on `db`; return its pauses. The sync stops after `running_pauses` of them."""
    paused: list[float] = []

    def pause(seconds: float) -> bool:
        paused.append(seconds)
        return len(paused) <= running_pauses

    with (
        patch.object(DbState, 'db', staticmethod(lambda: db)),
        patch.object(DbState, 'compaction_horizon_wait', wait),
        patch.object(DbState, 'post_live_compaction', enabled),
    ):
        DbState.compact_hive_posts_if_owed(pause)
    return paused


def test_no_older_snapshot_compacts_at_once_clears_the_debt_and_logs_the_outcome(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = _Database([[]])
    with caplog.at_level(logging.INFO, logger='hive.db.db_state'):
        paused = _compact(db)
    messages = [record.getMessage() for record in caplog.records]

    assert db.events == _COMPACTED
    assert paused == []
    assert db.owed is False
    # Checked against a target taken at its start; the root's live block is not a holder.
    assert db.holder_checks == [(TARGET,)]
    assert "[LIVE] hive_posts compaction: no snapshot older than its start is open" in messages
    outcome = next(m for m in messages if m.startswith(f'[LIVE] Compacted {TABLE} (VACUUM FULL) in '))
    assert re.search(
        r': 75700000 removable and 138000000 nonremovable row versions, 12 of them dead but not removable yet; '
        r'8314192 pages before, 5680000 after$',
        outcome,
    ), outcome


def test_nothing_owed_runs_nothing() -> None:
    db = _Database([[HIVED_INDEX]], owed=False)
    assert _compact(db) == []
    assert db.events == []
    assert db.holder_checks == []


def test_switched_off_leaves_the_debt(caplog: pytest.LogCaptureFixture) -> None:
    db = _Database([[]])
    with caplog.at_level(logging.WARNING, logger='hive.db.db_state'):
        _compact(db, enabled=False)

    assert db.events == []
    assert db.owed is True
    assert 'owed but off (--post-live-compaction=false)' in caplog.text


def test_hafs_index_restore_holds_the_vacuum_full_until_it_ends(caplog: pytest.LogCaptureFixture) -> None:
    db = _Database([[HIVED_INDEX]] * 25 + [[]])
    with caplog.at_level(logging.INFO, logger='hive.db.db_state'):
        paused = _compact(db)
    messages = [record.getMessage() for record in caplog.records]

    assert paused == [15] * 25
    assert db.events == _COMPACTED
    waiting = next(m for m in messages if m.startswith('[LIVE] hive_posts compaction waits without a limit'))
    assert 'pid 255121 (hived_index, ?) of role haf_admin: backend_xmin 134917 xids old' in waiting
    assert '[LIVE] hive_posts compaction has waited 300s, still for pid 255121' in caplog.text
    assert "[LIVE] hive_posts compaction waited 375s for the snapshots older than its start" in messages
    assert messages.index("[LIVE] Compacting hivemind_app.hive_posts (VACUUM FULL): started") > messages.index(
        "[LIVE] hive_posts compaction waited 375s for the snapshots older than its start"
    )


@pytest.mark.parametrize(('wait', 'pauses'), [(40, [15, 15, 10]), (0, [])])
def test_holder_outlasting_the_wait_leaves_the_debt(
    wait: int, pauses: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    db = _Database([[HIVED_INDEX]])
    with caplog.at_level(logging.WARNING, logger='hive.db.db_state'):
        assert _compact(db, wait=wait) == pauses

    assert db.events == []
    assert db.owed is True
    assert len(db.holder_checks) == len(pauses) + 1
    assert (
        '[LIVE] hive_posts compaction not run: pid 255121 (hived_index, ?) of role haf_admin has held a snapshot '
        'since an unknown time; it stays owed to the next start'
    ) in caplog.text


def test_a_stopping_sync_ends_the_wait_and_leaves_the_debt() -> None:
    db = _Database([[HIVED_INDEX]])
    assert _compact(db, running_pauses=2) == [15, 15, 15]
    assert db.events == []
    assert db.owed is True


def test_a_vacuum_full_finding_its_lock_held_retries_after_a_backoff(caplog: pytest.LogCaptureFixture) -> None:
    db = _Database([[]], vacuum_errors=2)
    with caplog.at_level(logging.WARNING, logger='hive.db.db_state'):
        paused = _compact(db)

    assert paused == [2.0, 4.0]
    assert db.events == ["SET lock_timeout = '5s'", 'RESET lock_timeout'] * 2 + _COMPACTED
    assert db.owed is False
    assert f'Compacting {TABLE} found its locks held for 5s (attempt 2' in caplog.text


def test_a_sync_stopping_while_the_lock_is_held_leaves_the_debt() -> None:
    db = _Database([[]], vacuum_errors=1)
    assert _compact(db, running_pauses=0) == [2.0]
    assert 'compact' not in db.events
    assert db.owed is True


@pytest.mark.parametrize('initial', [True, False])
def test_only_an_initial_syncs_completion_marker_leaves_the_compaction_owed(initial: bool) -> None:
    marker_db = MagicMock()
    marker_db.query_one.return_value = 0
    db = MagicMock()
    db.clone.return_value = marker_db

    with (
        patch.multiple(DbState, massive_sync_batch_blocks=2500, _initial_sync=initial),
        patch('hive.db.db_state.set_synchronization_stages'),
        patch.object(DbState, '_execute_query_with_modified_work_mem'),
    ):
        DbState._finalize_completion_marker(db, initial, 0, 5_000_024)

    statements = [c.args[0] for c in marker_db.method_calls if c[0] in ('query', 'query_no_return')]
    owed = 'UPDATE hivemind_app.hive_state SET hive_posts_compaction_owed = true'
    assert (owed in statements) is initial
    if initial:
        # In the marker's transaction.
        assert statements.index('START TRANSACTION') < statements.index(owed) < statements.index('COMMIT')
