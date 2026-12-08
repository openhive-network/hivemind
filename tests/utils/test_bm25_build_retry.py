"""A toast-chunk error in finalization's BM25 index build (#450, #492).

The build reads every row version hive_post_data's heap still holds, so it can
detoast a dead version whose toast is already gone. Toast autovacuum, which
removed those chunks once a co-tenant's transaction stopped holding the horizon
back, is off for every build attempt and back on after the last. One such error
is still absorbed by a vacuum of hive_post_data and a second build; a second
error still fails finalization before its completion marker.

The build starts before finalization's vacuums, after a frozen vacuum of
hive_post_data (#548), and runs beside the hive_posts recompute; hive_posts'
index restore waits for it, so its snapshot does not keep the row versions the
recompute replaced visible to that restore (#486). Without an error no other
vacuum runs.
"""

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest.mock import MagicMock, patch

import psycopg2.errors
import pytest

from hive.db.db_state import DbState

Call = tuple[Any, ...]

TOAST_ERROR = "missing chunk number 0 for toast value 126192046 in pg_toast_40738"
TOAST_AUTOVACUUM_OFF = ('alter', 'ALTER TABLE hivemind_app.hive_post_data SET (toast.autovacuum_enabled = off)')
TOAST_AUTOVACUUM_RESET = ('alter', 'ALTER TABLE hivemind_app.hive_post_data RESET (toast.autovacuum_enabled)')
FREEZE = ('vacuum', 'VACUUM (FREEZE, VERBOSE, ANALYZE) hivemind_app.hive_post_data')


class _FakeBuildDb:
    """A connection whose CREATE INDEX raises DataCorrupted for the first `failures` calls."""

    def __init__(
        self, calls: list[Call], failures: int, index_exists: bool = False, build_seconds: float = 0.0
    ) -> None:
        self._calls = calls
        self._failures = failures
        self._index_exists = index_exists
        self._build_seconds = build_seconds

    def query_one(self, sql: str, **kwargs: Any) -> bool:
        assert "to_regclass('hivemind_app.hive_post_data_bm25_idx')" in sql, sql
        return self._index_exists

    def query_no_return(self, sql: str, **kwargs: Any) -> None:
        if sql.startswith('ALTER TABLE'):
            self._calls.append(('alter', sql))
            return
        if sql.startswith('ANALYZE'):
            self._calls.append(('analyze', sql))
            return
        assert sql.startswith('CREATE INDEX IF NOT EXISTS hive_post_data_bm25_idx'), sql
        self._calls.append(('create_bm25',))
        time.sleep(self._build_seconds)
        if self._failures > 0:
            self._failures -= 1
            raise psycopg2.errors.DataCorrupted(TOAST_ERROR)
        self._calls.append(('bm25_built',))


def _run(
    massive_sync_preconditions: bool,
    failures: int,
    hive_posts: Callable[..., None] | None = None,
    index_exists: bool = False,
    build_seconds: float = 0.0,
    calls: list[Call] | None = None,
) -> tuple[Any, list[Call]]:
    """Start the BM25 build as finalization does, then run _finish_all_tables with the real Part 0 pool.

    Every other task only records itself.
    """
    calls = [] if calls is None else calls
    build_db = _FakeBuildDb(calls, failures, index_exists, build_seconds)

    def disposer(db: Any, name: str) -> MagicMock:
        mgr = MagicMock()
        mgr.__enter__.return_value.db = build_db
        return mgr

    def recorder(name: str) -> staticmethod[..., None]:
        return staticmethod(lambda *a, **kw: calls.append((name,)))

    def fake_vacuum(db: Any, name: str, sql: str) -> bool:
        calls.append(('vacuum', sql))
        return True

    def fake_marker(db: Any, preconds: bool, first: int, last: int) -> None:
        calls.append(('marker', preconds, first, last))

    stubs: dict[str, Any] = {
        name: recorder(name)
        for name in (
            '_finish_hive_feed_cache',
            '_finish_payout_stats_view',
            '_finish_communities_posts_and_rank',
            '_finish_vote_notifications_ranged',
            '_finish_notification_cache',
            '_finish_vote_notifications',
            '_finish_reputation_notification_scores',
        )
    }
    stubs['_reputation_rescore_pending'] = staticmethod(lambda *a: False)
    stubs['_reputation_rescore_due'] = staticmethod(lambda *a: True)
    stubs['_finish_hive_posts'] = staticmethod(hive_posts or recorder('_finish_hive_posts'))
    with (
        patch.multiple(DbState, db=MagicMock(return_value=build_db), **stubs),
        patch.object(DbState, '_run_vacuum', staticmethod(fake_vacuum)),
        patch.object(DbState, '_post_data_frozen', False),
        patch.object(DbState, '_finalize_completion_marker', staticmethod(fake_marker)),
        patch('hive.db.db_state.AutoDbDisposer', disposer),
        patch('hive.db.schema.pg_search_available', True),
        patch('hive.signals.can_continue_thread', lambda: True),
    ):
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                search_index = DbState._start_bm25_index(pool)
                result = DbState._finish_all_tables(massive_sync_preconditions, 100, 200, search_index)
        except psycopg2.errors.DataCorrupted as exc:
            result = exc
    return result, calls


@pytest.mark.parametrize('massive_sync_preconditions', [True, False])
def test_one_toast_error_is_absorbed_and_marker_commits_once(massive_sync_preconditions: bool) -> None:
    completed, calls = _run(massive_sync_preconditions, failures=1)

    assert completed is True
    bm25 = [c for c in calls if c[0] in ('alter', 'create_bm25', 'bm25_built', 'vacuum')]
    assert bm25 == [
        FREEZE,
        TOAST_AUTOVACUUM_OFF,
        ('create_bm25',),
        ('vacuum', 'VACUUM hivemind_app.hive_post_data'),
        ('create_bm25',),
        ('bm25_built',),
        TOAST_AUTOVACUUM_RESET,
    ]
    assert [c for c in calls if c[0] == 'marker'] == [('marker', massive_sync_preconditions, 100, 200)]
    assert calls[-1][0] == 'marker'


def test_second_toast_error_fails_finalization_before_marker() -> None:
    result, calls = _run(massive_sync_preconditions=True, failures=2)

    assert isinstance(result, psycopg2.errors.DataCorrupted)
    assert TOAST_ERROR in str(result)
    assert [c[0] for c in calls].count('create_bm25') == 2
    assert [c for c in calls if c[0] == 'alter'] == [TOAST_AUTOVACUUM_OFF, TOAST_AUTOVACUUM_RESET]
    assert calls.index(TOAST_AUTOVACUUM_RESET) > max(i for i, c in enumerate(calls) if c[0] == 'create_bm25')
    assert not any(c[0] == 'marker' for c in calls)


@pytest.mark.parametrize('massive_sync_preconditions', [True, False])
def test_build_without_error_runs_once_without_vacuum(massive_sync_preconditions: bool) -> None:
    completed, calls = _run(massive_sync_preconditions, failures=0)

    assert completed is True
    assert [c for c in calls if c[0] in ('alter', 'create_bm25', 'bm25_built', 'vacuum')] == [
        FREEZE,
        TOAST_AUTOVACUUM_OFF,
        ('create_bm25',),
        ('bm25_built',),
        TOAST_AUTOVACUUM_RESET,
    ]
    expected_part0 = {'_finish_hive_feed_cache', '_finish_hive_posts', 'create_bm25'}
    expected_part0 |= (
        {'_finish_payout_stats_view', '_finish_communities_posts_and_rank'}
        if massive_sync_preconditions
        else {'_finish_vote_notifications_ranged'}
    )
    assert expected_part0 <= {c[0] for c in calls}
    assert [c for c in calls if c[0] == 'marker'] == [('marker', massive_sync_preconditions, 100, 200)]


def test_hive_posts_index_restore_waits_for_the_build_its_recompute_does_not() -> None:
    def record(name: str) -> Callable[..., None]:
        return lambda *a, **kw: calls.append((name,))

    calls: list[Call] = []
    with (
        patch.object(DbState, '_recalculate_all_posts_votes_and_children', staticmethod(record('recompute'))),
        patch.object(DbState, '_restore_deferred_table_indexes', staticmethod(record('restore_hive_posts'))),
        patch.object(DbState, '_execute_query_with_modified_work_mem', staticmethod(record('root_id'))),
        patch.object(DbState, '_finish_muted_parents', staticmethod(record('muted_parents'))),
        patch('hive.db.db_state.horizon_target', lambda db: '1000'),
        patch.object(
            DbState,
            '_compact_hive_posts',
            staticmethod(
                lambda db, written: calls.append(('vacuum', 'VACUUM (FULL, VERBOSE) hivemind_app.hive_posts'))
            ),
        ),
    ):
        completed, _ = _run(
            massive_sync_preconditions=True,
            failures=0,
            hive_posts=DbState._finish_hive_posts,
            build_seconds=0.3,
            calls=calls,
        )

    assert completed is True
    names = [c[0] for c in calls]
    compaction = calls.index(('vacuum', 'VACUUM (FULL, VERBOSE) hivemind_app.hive_posts'))
    assert names.index('recompute') < names.index('muted_parents') < names.index('bm25_built'), (
        'the recompute or the muted-parent propagation waited for the build'
    )
    assert names.index('bm25_built') < compaction, 'the compaction did not wait for the build'
    assert compaction < names.index('restore_hive_posts') < names.index('analyze') < names.index('marker')


def test_index_built_by_the_index_restore_is_not_built_again() -> None:
    completed, calls = _run(massive_sync_preconditions=True, failures=0, index_exists=True)

    assert completed is True
    assert not any(c[0] in ('alter', 'create_bm25', 'vacuum') for c in calls)
    assert [c for c in calls if c[0] == 'marker'] == [('marker', True, 100, 200)]
