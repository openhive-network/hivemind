"""A massive sync stopped by its worker thread's exception exits non-zero; one stopped by an operator exits as before.

Either way the stop keeps the batch queue for crash recovery and skips the index/FK rebuild.
"""

import logging
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import psycopg2
import pytest

from hive import cli
from hive.db.db_state import DbState
from hive.indexer.sync import MassiveSyncFailed, SyncHiveDb

_CORRUPT = 'invalid page in block 13778 of relation "pg_tblspc/16396/PG_18_202506291/16397/16828"'
_DBSTATE = (
    'ensure_votes_constraints',
    'restore_wal_safety_after_massive_sync',
    'ensure_on_synchronous_commit',
    'ensure_indexes_are_enabled',
    'ensure_fk_are_enabled',
    'close_admin_db',
)


def _failed_future(exc: Exception) -> Future[int]:
    future: Future[int] = Future()
    future.set_exception(exc)
    return future


def _sync(statements: list[str]) -> SyncHiveDb:
    db = MagicMock()
    db.is_trx_active.return_value = False
    db.query_no_return.side_effect = statements.append
    db.query_one.side_effect = lambda sql: 'MASSIVE_WITHOUT_INDEXES' if 'get_current_stage_name' in sql else 3450000

    sync = SyncHiveDb.__new__(SyncHiveDb)
    sync._db = db
    sync._conf = MagicMock()
    sync._massive_consume_blocks_futures = None
    sync._massive_sync_error = None
    sync._last_block_to_process = None
    return sync


@contextmanager
def _sync_stopping(
    stage_b_error: Exception | None = None, drain_error: Exception | None = None
) -> Iterator[dict[str, MagicMock]]:
    """Patch run()'s start-up and DbState around one _main_loop iteration that finds the sync told to stop."""
    dbstate = {name: MagicMock() for name in _DBSTATE}
    with (
        patch.multiple(DbState, **dbstate),
        patch.object(DbState, 'is_massive_sync', return_value=True),
        patch.object(SyncHiveDb, '_terminate_stale_connections'),
        patch.object(SyncHiveDb, '_check_unlogged_data_consistency'),
        patch.object(SyncHiveDb, '_replay_crashed_batch'),
        patch.object(SyncHiveDb, '_recover_skipped_live_blocks'),
        patch.object(SyncHiveDb, '_get_active_db_connections', return_value=[]),
        patch.object(SyncHiveDb, '_query_for_app_next_block', return_value=(3460001, 3470000)),
        patch.object(SyncHiveDb, '_process_massive_blocks', side_effect=AssertionError('processed after a stop')),
        patch.object(SyncHiveDb, 'print_summary'),
        patch('hive.indexer.sync.Blocks.set_head_date'),
        patch('hive.indexer.sync.Blocks.last_imported', return_value=3460000),
        patch('hive.indexer.sync.Blocks.raise_stage_b_error', side_effect=stage_b_error),
        patch('hive.indexer.sync.Blocks.wait_for_stage_b', side_effect=drain_error),
        patch('hive.indexer.sync.OPSM.start'),
        patch('hive.indexer.sync.can_continue_thread', return_value=False),
        patch('hive.indexer.sync.restore_default_signal_handlers'),
    ):
        yield dbstate


def _cli_run(body: Callable[[], None]) -> None:
    at_exit: list[Callable[[], None]] = []
    with patch.object(cli, '_run', body), patch('atexit.register', at_exit.append), patch('faulthandler.enable'):
        try:
            cli.run()
        finally:
            for handler in at_exit:
                handler()


def _exit_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == 'hive.cli']


def _assert_crash_recovery_stop(dbstate: dict[str, MagicMock], statements: list[str]) -> None:
    dbstate['restore_wal_safety_after_massive_sync'].assert_called_once_with()
    dbstate['ensure_indexes_are_enabled'].assert_not_called()
    dbstate['ensure_fk_are_enabled'].assert_not_called()
    assert not [s for s in statements if '_batch_queue' in s and 'DELETE' in s]


@pytest.mark.parametrize(
    'where',
    ['massive consume future', 'finished Stage B', 'Stage B drained at the stop'],
)
def test_a_massive_sync_whose_worker_thread_raises_exits_non_zero_naming_the_exception(
    where: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    error = psycopg2.errors.DataCorrupted(_CORRUPT)
    statements: list[str] = []
    sync = _sync(statements)
    if where == 'massive consume future':
        sync._massive_consume_blocks_futures = _failed_future(error)
    with _sync_stopping(
        stage_b_error=error if where == 'finished Stage B' else None,
        drain_error=error if where == 'Stage B drained at the stop' else None,
    ) as dbstate:
        with pytest.raises(MassiveSyncFailed) as raised:
            _cli_run(sync.run)

    assert raised.value.__cause__ is error
    exit_messages = _exit_messages(caplog)
    assert exit_messages[0] == (
        'Main thread ended (MassiveSyncFailed: massive sync stopped because its worker thread raised '
        f'DataCorrupted: {_CORRUPT}); exit code 1'
    )
    assert exit_messages[1].startswith('Process exiting with code 1, ')
    assert any(
        r.levelno == logging.ERROR
        and r.getMessage().startswith(f'Massive sync thread raised DataCorrupted: {_CORRUPT}')
        for r in caplog.records
    )
    _assert_crash_recovery_stop(dbstate, statements)


def test_a_massive_sync_stopped_by_a_signal_keeps_exit_code_zero(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    statements: list[str] = []
    sync = _sync(statements)
    with _sync_stopping() as dbstate:
        _cli_run(sync.run)

    assert _exit_messages(caplog)[0] == 'Main thread ended (finished); exit code 0'
    assert any(r.getMessage().startswith('SIGINT during massive sync') for r in caplog.records)
    _assert_crash_recovery_stop(dbstate, statements)
