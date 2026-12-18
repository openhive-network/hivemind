"""Guard the foreign key decision of a MASSIVE_WITH_INDEXES catch-up.

Dropping the foreign keys and restoring them takes locks on hive_posts and
hive_votes that queue behind every reader of those tables, so a catch-up drops
them only when at least --catch-up-fk-drop-blocks behind HAF's head; a shorter
backlog runs its batches with them in place and leaves live nothing to restore.
Each FK statement waits a bounded time for its locks and is retried on a short,
flat interval; each timeout logs what kept it waiting, and the time it waited is logged.
"""

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import psycopg2.errors
import pytest

from hive.db.db_state import DbState
from hive.db.lock_blockers import BlockerWatch
from hive.indexer.sync import SyncHiveDb

_FIRST_BLOCK = 112_363_513
_THRESHOLD = 50_000
_SET_LOCK_TIMEOUT = f"SET lock_timeout = '{DbState._FK_LOCK_TIMEOUT}'"


class _Db:
    """Records the statements; answers a HAF head `behind` blocks from _FIRST_BLOCK and fails the first FK statements with `failures`."""

    name = 'root'
    _PID = 4242

    def __init__(
        self,
        behind: int,
        failures: tuple[type[Exception], ...] = (),
        before_failing: Callable[[], object] = lambda: None,
        watch: Any = None,
    ) -> None:
        self._head = _FIRST_BLOCK + behind - 1
        self._failures = list(failures)
        self._before_failing = before_failing
        self._watch = watch
        self.clones: list[str] = []
        self.statements: list[str] = []

    def clone(self, name: str) -> Any:
        """The connection a BlockerWatch polls on."""
        assert self._watch is not None, f'unexpected clone {name}'
        self.clones.append(name)
        return self._watch

    def query_one(self, sql: str, **_: Any) -> Any:
        if sql == 'SELECT pg_backend_pid()':
            return self._PID
        self.statements.append(sql)
        if 'get_estimated_hive_head_block' in sql:
            return self._head
        raise AssertionError(f'unexpected query: {sql}')

    def query_no_return(self, sql: str, **_: Any) -> None:
        self.statements.append(sql)
        if 'foreign_keys' in sql and self._failures:
            self._before_failing()
            raise self._failures.pop(0)()

    def fk_statements(self) -> list[str]:
        return [sql for sql in self.statements if 'foreign_keys' in sql]


@contextmanager
def _dbstate(db: _Db, fk_were_disabled: bool = False) -> Iterator[MagicMock]:
    """DbState on `db`, its FKs dropped or in place; yield the backoff's sleep."""
    with (
        patch.object(DbState, 'db', staticmethod(lambda: db)),
        patch.object(DbState, '_ensure_tables_exist', MagicMock()),
        patch.multiple(
            DbState,
            catch_up_fk_drop_blocks=_THRESHOLD,
            _fk_were_disabled=fk_were_disabled,
            _fk_were_enabled=not fk_were_disabled,
        ),
        patch('hive.db.db_state.sleep') as sleep,
    ):
        yield sleep


def _table(sql: str) -> str:
    return sql.split("'")[-2]


def test_a_2000_block_backlog_keeps_the_foreign_keys_and_live_restores_nothing() -> None:
    db = _Db(behind=2_000)
    with _dbstate(db):
        DbState.ensure_fk_for_catch_up(_FIRST_BLOCK)
        DbState.ensure_fk_are_enabled()

    assert db.fk_statements() == [], 'a short catch-up runs no FK statement, so takes no table lock'
    assert _SET_LOCK_TIMEOUT not in db.statements


@pytest.mark.parametrize('behind', [_THRESHOLD, 2_000_000])
def test_a_backlog_at_the_threshold_or_over_drops_the_foreign_keys_and_live_restores_them(behind: int) -> None:
    db = _Db(behind=behind)
    with _dbstate(db) as sleep:
        DbState.ensure_fk_for_catch_up(_FIRST_BLOCK)
        dropped = db.fk_statements()
        DbState.ensure_fk_are_enabled()
        restored = db.fk_statements()[len(dropped) :]

    assert all('app_save_and_drop_foreign_keys' in sql for sql in dropped)
    assert [_table(sql) for sql in dropped] == DbState._TABLES_WITH_FKS
    assert all('app_restore_foreign_keys' in sql for sql in restored)
    assert [_table(sql) for sql in restored] == [f'hivemind_app.{table}' for table in DbState._TABLES_WITH_FKS]
    assert db.statements.count(_SET_LOCK_TIMEOUT) == 2 * len(DbState._TABLES_WITH_FKS)
    sleep.assert_not_called()


def test_foreign_keys_an_earlier_stage_dropped_stay_dropped_without_asking_for_the_head() -> None:
    db = _Db(behind=2_000)
    with _dbstate(db, fk_were_disabled=True):
        DbState.ensure_fk_for_catch_up(_FIRST_BLOCK)

    assert db.statements == []


def test_an_fk_statement_that_times_out_on_its_locks_is_retried_after_a_short_pause(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = _Db(behind=2_000_000, failures=(psycopg2.errors.LockNotAvailable,))
    with _dbstate(db) as sleep, caplog.at_level(logging.INFO, logger='hive.db.db_state'):
        DbState.ensure_fk_are_disabled()

    sleep.assert_called_once_with(DbState._FK_LOCK_RETRY_SECONDS)
    assert db.statements[:5] == [
        _SET_LOCK_TIMEOUT,
        db.fk_statements()[0],
        'RESET lock_timeout',
        _SET_LOCK_TIMEOUT,
        db.fk_statements()[1],
    ]
    assert [_table(sql) for sql in db.fk_statements()] == ['hive_posts', *DbState._TABLES_WITH_FKS]
    assert db.statements.count('RESET lock_timeout') == db.statements.count(_SET_LOCK_TIMEOUT)
    messages = [record.getMessage() for record in caplog.records]
    assert any('drop FK on hive_posts found its locks held' in message for message in messages)
    assert any(m.startswith('Dropped foreign keys:') and 'waiting on table locks' in m for m in messages)


def test_an_fk_restore_held_off_for_many_attempts_retries_on_a_flat_interval() -> None:
    attempts = 25
    db = _Db(behind=2_000_000, failures=(psycopg2.errors.LockNotAvailable,) * attempts)
    with _dbstate(db, fk_were_disabled=True) as sleep:
        DbState.ensure_fk_are_enabled()

    assert [call.args for call in sleep.call_args_list] == [(2.0,)] * attempts
    assert [_table(sql) for sql in db.fk_statements()[: attempts + 1]] == ['hivemind_app.hive_posts'] * (attempts + 1)
    assert db.statements.count('RESET lock_timeout') == db.statements.count(_SET_LOCK_TIMEOUT)


# A pg_blocking_pids row: an anti-wraparound autovacuum of another role holding the referenced table.
_BLOCKER = (
    977,
    None,
    None,
    None,
    None,
    None,
    None,
    'hivemind_app.hive_permlink_data',
    'ShareRowExclusiveLock',
    'ShareUpdateExclusiveLock',
)


class _WatchDb:
    """The watch's clone: answers `rows` for the waiting backend, and sets `polled` once it has."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows
        self.polled = threading.Event()
        self.asked: list[tuple[Any, ...]] = []
        self.closed = False

    def query_all_raw(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        assert 'pg_blocking_pids' in sql and 'pg_stat_activity' in sql
        self.asked.append(params)
        self.polled.set()
        return self.rows

    def close(self) -> None:
        self.closed = True


def _restore_with_watch(watch_db: _WatchDb, caplog: pytest.LogCaptureFixture) -> tuple[_Db, list[str]]:
    """Restore the FKs on a _Db whose first restore waits for the watch to poll, then times out; it and its warnings."""

    db = _Db(
        behind=2_000_000,
        failures=(psycopg2.errors.LockNotAvailable,),
        before_failing=lambda: watch_db.polled.wait(5),
        watch=watch_db,
    )
    with (
        _dbstate(db, fk_were_disabled=True),
        patch.object(BlockerWatch, '_POLL_SECONDS', 0.01),
        caplog.at_level(logging.WARNING, logger='hive.db.db_state'),
    ):
        DbState.ensure_fk_are_enabled()
    return db, [record.getMessage() for record in caplog.records if 'found its locks held' in record.getMessage()]


def test_an_fk_restore_timing_out_logs_the_backend_that_held_its_lock(caplog: pytest.LogCaptureFixture) -> None:
    watch_db = _WatchDb([_BLOCKER])
    db, [message] = _restore_with_watch(watch_db, caplog)

    assert message.startswith('restore FK on hive_posts found its locks held for 5s (attempt 1,')
    assert message.endswith(
        'held by: pid 977 (?, role -) holding ShareUpdateExclusiveLock on hivemind_app.hive_permlink_data '
        '(wanted ShareRowExclusiveLock)'
    )
    assert watch_db.asked[0] == (_Db._PID, _Db._PID)
    assert db.clones[0] == 'root_lock_watch'
    assert watch_db.closed


def test_an_fk_restore_timing_out_with_no_blocker_seen_says_so(caplog: pytest.LogCaptureFixture) -> None:
    _, [message] = _restore_with_watch(_WatchDb([]), caplog)

    assert message.endswith('retrying in 2 s; no blocker seen')


def test_massive_with_indexes_decides_the_foreign_keys_from_its_batch_start() -> None:
    db = MagicMock()
    db.is_trx_active.return_value = False
    db.query_one.side_effect = lambda sql: 'MASSIVE_WITH_INDEXES' if 'get_current_stage_name' in sql else True
    sync = SyncHiveDb.__new__(SyncHiveDb)
    sync._db = db
    sync._massive_consume_blocks_futures = None
    names = ('set_massive_sync', 'ensure_off_synchronous_commit', 'ensure_fk_are_disabled', 'ensure_fk_for_catch_up')
    mocks = {name: MagicMock() for name in names}
    with (
        patch.multiple(DbState, **mocks),
        patch.object(DbState, 'are_indexes_enabled', return_value=True),
        patch('hive.indexer.sync.Blocks.last_imported', return_value=_FIRST_BLOCK - 1),
        patch.object(SyncHiveDb, '_query_for_app_next_block', return_value=(_FIRST_BLOCK, _FIRST_BLOCK + 999)),
        patch.object(SyncHiveDb, '_break_requested', side_effect=[False, True]),
        patch.object(SyncHiveDb, '_process_massive_blocks') as process_massive_blocks,
    ):
        sync._main_loop(lambda stage: False, active_connections_before=[])

    mocks['ensure_fk_for_catch_up'].assert_called_once_with(_FIRST_BLOCK)
    mocks['ensure_fk_are_disabled'].assert_not_called()
    process_massive_blocks.assert_called_once_with(_FIRST_BLOCK, _FIRST_BLOCK + 999, 'MASSIVE_WITH_INDEXES')
