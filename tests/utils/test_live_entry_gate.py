"""Guard the gate in front of hivemind's live block processing.

With early block processing (haf#379) HAF hands blocks to hivemind while hived
restores the indexes of its massive sync, and hived already reports LIVE then,
so hive.app_next_iteration can put hivemind into the `live` stage while
hive.is_instance_ready() is false. Hivemind finalizes its massive sync then
(indexes, FKs, VACUUM, feed cache, ...), beside HAF's restore, as finalization
reads no HAF index that restore builds. It must not process a live block until
HAF is ready, and must not keep the advanced context position of an iteration
it skipped.
"""

from typing import NamedTuple
from unittest.mock import MagicMock, patch

from hive.db.db_state import DbState
from hive.indexer.sync import SyncHiveDb

_DBSTATE_LIVE_ENTRY = (
    'set_massive_sync',
    'ensure_on_synchronous_commit',
    'ensure_indexes_are_enabled',
    'restore_wal_safety_after_massive_sync',
    'close_admin_db',
    'ensure_finalize_massive_sync',
    'ensure_fk_are_enabled',
    'start_visibility_watch',
)

_LAST_IMPORTED = 4999990


class _Iteration(NamedTuple):
    dbstate: dict[str, MagicMock]
    statements: list[str]
    stages: list[str]
    process_live_blocks: MagicMock
    slept: bool
    idled: int


_RANGE = (4999991, 4999991)
_NO_RANGE = (None, None)


def _run_live_iteration(
    instance_ready: bool | list[bool],
    live_prepared: bool,
    last_completed: int,
    ranges: list[tuple[int | None, int | None]] | None = None,
) -> _Iteration:
    """Run _main_loop for `live` iterations taking `ranges` (one range by default), then stop it.

    instance_ready, given as a list, is hive.is_instance_ready()'s answer per call.
    """
    ranges = ranges or [_RANGE]
    ready_answers = iter(instance_ready if isinstance(instance_ready, list) else [])
    statements: list[str] = []
    stages: list[str] = []
    db = MagicMock()
    db.is_trx_active.return_value = False
    db.query_no_return.side_effect = statements.append

    def query_one(sql: str) -> str | bool:
        statements.append(sql)
        if 'get_current_stage_name' in sql:
            return 'live'
        if 'is_instance_ready' in sql:
            if isinstance(instance_ready, list):
                return next(ready_answers)
            return instance_ready
        raise AssertionError(f'unexpected query: {sql}')

    db.query_one.side_effect = query_one

    sync = SyncHiveDb.__new__(SyncHiveDb)
    sync._db = db
    sync._live_prepared = live_prepared
    sync._haf_ready = False
    sync._massive_consume_blocks_futures = None
    sync._ops_prefetch = None

    def report(stage: str) -> bool:
        stages.append(stage)
        return True

    dbstate = {name: MagicMock(return_value=False) for name in _DBSTATE_LIVE_ENTRY}
    with (
        patch.multiple(DbState, **dbstate),
        patch('hive.indexer.sync.Blocks.last_imported', return_value=_LAST_IMPORTED),
        # Finalization completes the imported blocks.
        patch(
            'hive.indexer.sync.Blocks.last_completed',
            side_effect=lambda: _LAST_IMPORTED if dbstate['ensure_finalize_massive_sync'].called else last_completed,
        ),
        patch('hive.indexer.sync.Blocks.set_stage_b_handoff'),
        patch.object(SyncHiveDb, '_query_for_app_next_block', side_effect=[*ranges, _NO_RANGE]),
        patch.object(SyncHiveDb, '_break_requested', side_effect=[False] * len(ranges) + [True]),
        patch.object(SyncHiveDb, '_process_live_blocks') as process_live_blocks,
        patch.object(SyncHiveDb, '_idle_until_new_block') as idle,
        patch('hive.indexer.sync.time.sleep') as sleep,
    ):
        sync._main_loop(report, active_connections_before=[])
    return _Iteration(dbstate, statements, stages, process_live_blocks, sleep.called, idle.call_count)


def test_finalization_runs_while_haf_restores_indexes() -> None:
    run = _run_live_iteration(instance_ready=False, live_prepared=False, last_completed=4999000)

    run.dbstate['ensure_finalize_massive_sync'].assert_called_once_with(_LAST_IMPORTED, 4999000)
    run.dbstate['ensure_indexes_are_enabled'].assert_called_once_with(defer_to_finalization=True)
    run.dbstate['ensure_fk_are_enabled'].assert_called_once_with()
    run.dbstate['start_visibility_watch'].assert_called_once_with()
    run.process_live_blocks.assert_not_called()
    assert not run.slept
    # Logged under a stage of its own, so `live` still marks when live processing starts.
    assert run.stages == ['live: finalizing while HAF restores its indexes']
    # The context position app_next_iteration advanced is rolled back, not committed.
    assert 'ROLLBACK' in run.statements
    assert 'COMMIT' not in run.statements


def test_live_blocks_wait_while_haf_restores_indexes() -> None:
    run = _run_live_iteration(instance_ready=False, live_prepared=True, last_completed=_LAST_IMPORTED)

    run.dbstate['ensure_finalize_massive_sync'].assert_not_called()
    run.process_live_blocks.assert_not_called()
    assert run.slept
    assert run.stages == ['live: waiting for HAF to restore its indexes']
    assert 'ROLLBACK' in run.statements
    assert 'COMMIT' not in run.statements


def test_finalization_once_haf_is_ready() -> None:
    run = _run_live_iteration(instance_ready=True, live_prepared=False, last_completed=4999000)

    run.dbstate['ensure_finalize_massive_sync'].assert_called_once_with(_LAST_IMPORTED, 4999000)
    run.dbstate['set_massive_sync'].assert_called_once_with(False)
    run.process_live_blocks.assert_not_called()
    assert not run.slept
    assert run.stages == ['live']
    assert 'SELECT hive.is_instance_ready()' in run.statements


def test_live_blocks_processed_once_haf_is_ready() -> None:
    run = _run_live_iteration(instance_ready=True, live_prepared=True, last_completed=_LAST_IMPORTED)

    run.dbstate['ensure_finalize_massive_sync'].assert_not_called()
    run.process_live_blocks.assert_called_once_with(4999991, 4999991, [])
    assert not run.slept
    assert run.stages == ['live']


def test_finalization_runs_on_an_empty_iteration_while_haf_restores_indexes() -> None:
    # HAF hands out no block while it restores its indexes, so finalization cannot wait for one.
    run = _run_live_iteration(
        instance_ready=[False, False, True],
        live_prepared=False,
        last_completed=4999000,
        ranges=[_NO_RANGE, _NO_RANGE, _RANGE],
    )

    run.dbstate['ensure_finalize_massive_sync'].assert_called_once_with(_LAST_IMPORTED, 4999000)
    run.dbstate['ensure_indexes_are_enabled'].assert_called_once_with(defer_to_finalization=True)
    run.dbstate['ensure_fk_are_enabled'].assert_called_once_with()
    run.dbstate['start_visibility_watch'].assert_called_once_with()
    # The second empty iteration, after finalization, idles until HAF hands out a block.
    assert run.idled == 1
    assert run.stages == ['live: finalizing while HAF restores its indexes', 'live']
    # No live block before HAF is ready; the first one after it is processed.
    run.process_live_blocks.assert_called_once_with(4999991, 4999991, [])
    assert 'COMMIT' not in run.statements


def test_empty_iteration_idles_once_haf_is_ready() -> None:
    run = _run_live_iteration(instance_ready=True, live_prepared=False, last_completed=4999000, ranges=[_NO_RANGE])

    run.dbstate['ensure_finalize_massive_sync'].assert_not_called()
    run.process_live_blocks.assert_not_called()
    assert run.idled == 1
    assert run.stages == []
