"""Guard the foreign key decision of a MASSIVE_WITH_INDEXES catch-up.

Dropping the foreign keys and restoring them takes locks on hive_posts and
hive_votes that queue behind every reader of those tables, so a catch-up drops
them only when at least --catch-up-fk-drop-blocks behind HAF's head; a shorter
backlog runs its batches with them in place and leaves live nothing to restore.
Each FK statement waits a bounded time for its locks and is retried after a
backoff, and the time it waited is logged.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import psycopg2.errors
import pytest

from hive.db.db_state import DbState
from hive.indexer.sync import SyncHiveDb

_FIRST_BLOCK = 112_363_513
_THRESHOLD = 50_000
_SET_LOCK_TIMEOUT = f"SET lock_timeout = '{DbState._FK_LOCK_TIMEOUT}'"


class _Db:
    """Records the statements; answers a HAF head `behind` blocks from _FIRST_BLOCK and fails the first FK statements with `failures`."""

    def __init__(self, behind: int, failures: tuple[type[Exception], ...] = ()) -> None:
        self._head = _FIRST_BLOCK + behind - 1
        self._failures = list(failures)
        self.statements: list[str] = []

    def query_one(self, sql: str, **_: Any) -> Any:
        self.statements.append(sql)
        if 'get_estimated_hive_head_block' in sql:
            return self._head
        raise AssertionError(f'unexpected query: {sql}')

    def query_no_return(self, sql: str, **_: Any) -> None:
        self.statements.append(sql)
        if 'foreign_keys' in sql and self._failures:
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


def test_an_fk_statement_that_times_out_on_its_locks_is_retried_after_a_backoff(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = _Db(behind=2_000_000, failures=(psycopg2.errors.LockNotAvailable,))
    with _dbstate(db) as sleep, caplog.at_level(logging.INFO, logger='hive.db.db_state'):
        DbState.ensure_fk_are_disabled()

    sleep.assert_called_once()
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
    assert any('drop FK on hive_posts found its table locks held' in message for message in messages)
    assert any(m.startswith('Dropped foreign keys:') and 'waiting on table locks' in m for m in messages)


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
