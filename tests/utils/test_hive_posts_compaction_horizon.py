"""hive_posts' compaction waits a bounded time for snapshots older than the recompute's writes, else it is skipped.

pg_stat_activity, pg_replication_slots and pg_prepared_xacts are stubbed: the
holders query answers with the rows each poll is given.
"""

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast
from unittest.mock import patch

import pytest

from hive.db.adapter import Db
from hive.db.db_state import DbState

TABLE = 'hivemind_app.hive_posts'
RECOMPUTE_WRITTEN = '123456789'
HAFBE = (
    'pid 4242 (block_explorer_block_processing, active)',
    5_000_000,
    '00:20:00',
    'hafbe_owner',
    '2026-12-08 10:50:45+00',
    "CALL hafbe_app.process_blocks('(112342389,112342389)')",
)
SLOT = ('replication slot standby', 4_000_000, None, None, None, None)

VERBOSE = (
    'INFO:  vacuuming "hivemind_app.hive_posts"\n'
    'INFO:  "hivemind_app.hive_posts": found 75700000 removable, 138000000 nonremovable row versions '
    'in 8314192 pages\nDETAIL:  12 dead row versions cannot be removed yet.\nCPU: user: 1.00 s'
)


class _Database:
    """The compaction's connection: `polls` are the holder rows of each check, in turn; `events` its steps."""

    def __init__(self, polls: list[list[tuple[Any, ...]]]) -> None:
        self.name = 'finish_hive_posts'
        self.polls = polls
        self.holder_checks: list[tuple[Any, ...]] = []
        self.events: list[str] = []
        self.pages = iter([8_314_192, 5_680_000])

    def clone(self, name: str) -> _Database:
        return self

    def query_all_raw(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        assert 'pg_stat_activity' in sql and 'pg_replication_slots' in sql and 'pg_prepared_xacts' in sql
        self.holder_checks.append(params)
        return self.polls[min(len(self.holder_checks), len(self.polls)) - 1]

    def query_one(self, sql: str) -> Any:
        if 'pg_current_snapshot' in sql:
            self.events.append('mark')
            return RECOMPUTE_WRITTEN
        if 'pg_stat_get_dead_tuples' in sql:
            return 76_375_996
        assert 'pg_relation_size' in sql, sql
        return next(self.pages)

    def query_no_return(self, sql: str) -> None:
        self.events.append(sql.split()[0])

    @contextmanager
    def capturing_notices(self) -> Iterator[list[str]]:
        notices: list[str] = []
        yield notices
        notices.append(VERBOSE)

    def query_no_return_autocommit(self, sql: str) -> None:
        assert sql == f'VACUUM (FULL, VERBOSE) {TABLE}', sql
        self.events.append('compact')

    def close(self) -> None:
        pass


def _compact(polls: list[list[tuple[Any, ...]]], wait: int = 600) -> tuple[_Database, list[float]]:
    db = _Database(polls)
    slept: list[float] = []
    with patch.object(DbState, 'compaction_horizon_wait', wait), patch('hive.db.db_state.sleep', slept.append):
        DbState._compact_hive_posts(cast(Db, db), RECOMPUTE_WRITTEN)
    return db, slept


def test_no_older_snapshot_compacts_at_once_and_logs_the_outcome(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger='hive.db.db_state'):
        db, slept = _compact([[]])
    messages = [record.getMessage() for record in caplog.records]

    assert db.events == ['compact']
    assert slept == []
    # Checked against the recompute's mark, leaving out only the checking connection.
    assert db.holder_checks == [('hivemind_finish_hive_posts', RECOMPUTE_WRITTEN)]
    assert "[MASSIVE] hive_posts compaction: no snapshot older than the recompute's writes is open" in messages
    outcome = next(m for m in messages if m.startswith(f'[MASSIVE] Compacted {TABLE} (VACUUM FULL) in '))
    assert re.search(
        r': 75700000 removable and 138000000 nonremovable row versions, 12 of them dead but not removable yet; '
        r'8314192 pages before, 5680000 after$',
        outcome,
    ), outcome


def test_holder_ending_within_the_wait_lets_the_compaction_run(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger='hive.db.db_state'):
        db, slept = _compact([[HAFBE], [HAFBE], []])
    messages = [record.getMessage() for record in caplog.records]

    assert db.events == ['compact']
    assert slept == [15, 15]
    waiting = next(m for m in messages if m.startswith('[MASSIVE] hive_posts compaction waits up to 600s'))
    # The holder's role, application_name, xact_start and query are named.
    for part in HAFBE[0], 'hafbe_owner', '2026-12-08 10:50:45+00', 'hafbe_app.process_blocks':
        assert part in waiting
    assert "[MASSIVE] hive_posts compaction waited 30s for the snapshots older than the recompute's writes" in messages


def test_holder_outlasting_the_wait_skips_the_compaction(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger='hive.db.db_state'):
        db, slept = _compact([[HAFBE]], wait=40)
    messages = [record.getMessage() for record in caplog.records]

    assert db.events == []
    assert slept == [15, 15, 10]
    assert len(db.holder_checks) == 4
    assert (
        f'[MASSIVE] Skipping hive_posts compaction: {HAFBE[0]} of role hafbe_owner has held a snapshot since '
        '2026-12-08 10:50:45+00; 76375996 dead row versions stay for vacuum'
    ) in messages
    assert not any(m.startswith('[MASSIVE] Compacting') for m in messages)


def test_zero_wait_decides_at_once(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger='hive.db.db_state'):
        db, slept = _compact([[SLOT]], wait=0)
    messages = [record.getMessage() for record in caplog.records]

    assert db.events == []
    assert slept == []
    assert len(db.holder_checks) == 1
    assert (
        '[MASSIVE] Skipping hive_posts compaction: replication slot standby has held a snapshot since an unknown '
        'time; 76375996 dead row versions stay for vacuum'
    ) in messages


def test_the_wait_follows_the_next_oldest_holder(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger='hive.db.db_state'):
        db, slept = _compact([[HAFBE, SLOT], [SLOT]], wait=30)
    messages = [record.getMessage() for record in caplog.records]

    assert db.events == []
    assert slept == [15, 15]
    assert any(m.startswith('[MASSIVE] hive_posts compaction waits for replication slot standby') for m in messages)
    assert any(m.startswith('[MASSIVE] Skipping hive_posts compaction: replication slot standby ') for m in messages)


@pytest.mark.parametrize(('polls', 'compacted'), [([[]], ['compact']), ([[HAFBE]], [])])
def test_finish_hive_posts_marks_the_recompute_then_compacts_or_skips_and_restores_either_way(
    polls: list[list[tuple[Any, ...]]], compacted: list[str]
) -> None:
    db = _Database(polls)

    def record(name: str) -> staticmethod[..., None]:
        return staticmethod(lambda *a, **kw: db.events.append(name))

    with (
        patch.object(DbState, 'compaction_horizon_wait', 0),
        patch.multiple(
            DbState,
            _recalculate_all_posts_votes_and_children=record('recompute'),
            _finish_muted_parents=record('muted_parents'),
            _restore_deferred_table_indexes=record('restore'),
            _execute_query_with_modified_work_mem=record('root_id'),
        ),
    ):
        DbState._finish_hive_posts(cast(Db, db), True, 0, 10**8)

    assert db.events == ['recompute', 'muted_parents', 'mark', *compacted, 'restore', 'ANALYZE', 'root_id']
    assert db.holder_checks == [('hivemind_finish_hive_posts', RECOMPUTE_WRITTEN)]
