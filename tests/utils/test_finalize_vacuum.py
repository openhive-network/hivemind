"""Guard the vacuums of initial-sync finalization.

Only hive_posts is rewritten with VACUUM FULL, once, after the recompute and the
muted-parent propagation and before its index restore; no plain vacuum is followed
by a second vacuum of the same table; every table's last vacuum of the sync freezes
it (VACUUM FULL freezes what it rewrites); and each vacuum of the round after the
fills logs its start and its end.
"""

import logging
import re
from collections.abc import Callable, Sequence
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from hive.db.db_state import DbState

TABLES = [
    'hivemind_app.hive_posts',
    'hivemind_app.hive_post_data',
    'hivemind_app.hive_votes',
    'hivemind_app.hive_permlink_data',
    'hivemind_app.hive_feed_cache',
    'hivemind_app.hive_notification_cache',
]


def _initial_finalization() -> list[tuple[str, ...]]:
    """Run the initial-sync path of ensure_finalize_massive_sync; return its VACUUMs and hive_posts steps in order.

    A VACUUM is ('vacuum', options, table); a step of the hive_posts task is (name,).
    """
    events: list[tuple[str, ...]] = []
    db = MagicMock()
    db.query_all.side_effect = lambda sql: (
        [MagicMock(_mapping={'table_name': t}) for t in TABLES] if 'information_schema.tables' in sql else []
    )

    def record_vacuum(statement: str) -> None:
        match = re.fullmatch(r'VACUUM \(([A-Z, ]+)\) (\S+)', statement)
        assert match, statement
        events.append(('vacuum', match[1], match[2]))

    connection = db.clone.return_value
    connection.clone.return_value = connection
    connection.query_no_return_autocommit.side_effect = record_vacuum
    # No snapshot older than the recompute's writes is open, so hive_posts is compacted.
    connection.query_all_raw.return_value = []

    def record(name: str) -> staticmethod[..., None]:
        return staticmethod(lambda *a, **kw: events.append((name,)))

    def run_vacuums_and_hive_posts(
        info: str, methods: Sequence[tuple[str, Callable[..., None], list[Any]]], max_workers: int | None = None
    ) -> None:
        for description, method, args in methods:
            if description.startswith('VACUUM ') or description == 'hive_posts':
                method(*args)

    with (
        patch.object(DbState, 'db', staticmethod(lambda: db)),
        patch.object(DbState, 'process_tasks_in_threads', staticmethod(run_vacuums_and_hive_posts)),
        patch.object(DbState, '_post_data_frozen', False),
        patch.multiple(
            DbState,
            _recalculate_all_posts_votes_and_children=record('recompute'),
            _finish_muted_parents=record('muted_parents'),
            _restore_deferred_table_indexes=record('restore_hive_posts'),
            _execute_query_with_modified_work_mem=record('root_id'),
            _reputation_rescore_pending=staticmethod(lambda *a: False),
            _reputation_rescore_due=staticmethod(lambda *a: True),
            _finish_reputation_notification_scores=staticmethod(lambda *a: None),
            _finalize_completion_marker=record('marker'),
        ),
        patch('hive.signals.can_continue_thread', lambda: True),
    ):
        assert DbState.ensure_finalize_massive_sync(10**8, 0) is True
    return events


def _vacuums(events: list[tuple[str, ...]]) -> list[tuple[str, str]]:
    return [(event[1], event[2]) for event in events if event[0] == 'vacuum']


def test_only_hive_posts_is_rewritten_once() -> None:
    vacuums = _vacuums(_initial_finalization())
    assert [table for options, table in vacuums if 'FULL' in options] == ['hivemind_app.hive_posts']


def test_hive_posts_is_compacted_after_its_last_large_write_and_before_its_index_restore() -> None:
    events = _initial_finalization()
    compaction = events.index(('vacuum', 'FULL, VERBOSE', 'hivemind_app.hive_posts'))
    assert events.index(('recompute',)) < events.index(('muted_parents',)) < compaction
    assert compaction < events.index(('restore_hive_posts',)) < events.index(('root_id',))


def test_vacuums_of_each_table() -> None:
    events = _initial_finalization()
    by_table: dict[str, list[str]] = {}
    for options, table in _vacuums(events):
        by_table.setdefault(table, []).append(options)

    # Not written by finalization: frozen once, before it.
    for table in ('hive_post_data', 'hive_votes', 'hive_permlink_data'):
        assert by_table[f'hivemind_app.{table}'] == ['FREEZE, VERBOSE, ANALYZE']
    # Written by finalization: plain before it, frozen after it.
    for table in ('hive_feed_cache', 'hive_notification_cache'):
        assert by_table[f'hivemind_app.{table}'] == ['VERBOSE, ANALYZE', 'FREEZE, VERBOSE, ANALYZE']
    # hive_posts is compacted before its index restore instead, which freezes its rows;
    # no vacuum of it follows (the VisibilityWatch sets its map beside live sync).
    assert by_table['hivemind_app.hive_posts'] == ['VERBOSE, ANALYZE', 'FULL, VERBOSE']
    assert events.index(('marker',)) < events.index(
        ('vacuum', 'FREEZE, VERBOSE, ANALYZE', 'hivemind_app.hive_feed_cache')
    )


def test_each_vacuum_after_the_fills_logs_its_start_and_end(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger='hive.db.db_state'):
        _initial_finalization()
    messages = [record.getMessage() for record in caplog.records]
    marker = messages.index('[MASSIVE] Massive sync complete!')
    for table in ('hive_feed_cache', 'hive_notification_cache'):
        name = f'hivemind_app.{table} (FREEZE, VERBOSE, ANALYZE)'
        started = messages.index(f'Vacuuming table {name}: started')
        ended = next(
            i for i, m in enumerate(messages) if re.fullmatch(rf'Vacuumed table {re.escape(name)} in [0-9.]+s', m)
        )
        assert started < ended < marker
