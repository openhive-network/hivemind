"""Guard the #343 connection-tracking contract at the massive->live handoff.

pg_stat_activity is cached per transaction, and live mode keeps the
app_next_iteration transaction open across the handoff (#336), so every read
must first drop the cached snapshot -- and the post-block check must flag only
connections that were *opened* during the block, never ones that departed.
"""

from unittest.mock import MagicMock, call, patch

import pytest

from hive.db.db_state import DbState
from hive.indexer.sync import SyncHiveDb


def _sync_with_db(db: MagicMock) -> SyncHiveDb:
    sync = SyncHiveDb.__new__(SyncHiveDb)
    sync._db = db
    return sync


def _sql_calls(db):
    """All SQL strings executed on the mock, in order, whichever query_* method was used."""
    return [c.args[0] for c in db.mock_calls if c.args and isinstance(c.args[0], str)]


def test_departed_connections_are_not_a_leak():
    SyncHiveDb._assert_connections_closed(['hivemind_A', 'hivemind_root'], ['hivemind_root'])


def test_full_disconnect_at_shutdown_is_not_a_leak():
    SyncHiveDb._assert_connections_closed(['hivemind_A', 'hivemind_B', 'hivemind_root'], [])


def test_new_connection_is_reported_as_leak():
    with pytest.raises(AssertionError) as excinfo:
        SyncHiveDb._assert_connections_closed(['hivemind_root'], ['hivemind_root', 'hivemind_X'])
    assert "leaked: ['hivemind_X']" in str(excinfo.value)


def test_active_connections_read_clears_snapshot_first():
    db = MagicMock()
    db.query_col.return_value = ['hivemind_root']

    assert _sync_with_db(db)._get_active_db_connections() == ['hivemind_root']

    sql = _sql_calls(db)
    assert len(sql) == 2
    assert sql[0] == "SELECT pg_stat_clear_snapshot()"
    assert 'pg_stat_activity' in sql[1]
    assert 'pid' not in sql[1]


def test_terminate_stale_connections_polls_with_fresh_snapshots():
    db = MagicMock()
    db.query_one.return_value = 4242
    db.query_all.return_value = [(True, 'hivemind_Z')]
    db.query_col.side_effect = [['hivemind_Z'], []]

    with patch('hive.indexer.sync.time.sleep') as sleep:
        _sync_with_db(db)._terminate_stale_connections()

    assert sleep.call_count == 2  # one per poll; loop exited as soon as the list was empty
    sql = _sql_calls(db)
    clear = "SELECT pg_stat_clear_snapshot()"
    # A clear precedes the terminate select and each of the two polls.
    assert sql.count(clear) == 3
    for i, stmt in enumerate(sql):
        if 'pg_stat_activity' in stmt:
            assert sql[i - 1] == clear, f"pg_stat_activity read at {i} not preceded by a snapshot clear"
            # Another database's hivemind on the same server (a concurrent test run) is not ours to terminate.
            assert 'datname = current_database()' in stmt
    polls = [c for c in db.query_col.call_args_list]
    assert (
        polls
        == [
            call(
                "SELECT application_name FROM pg_stat_activity "
                "WHERE datname = current_database() AND application_name LIKE 'hivemind_%' AND pid != 4242"
            )
        ]
        * 2
    )


def test_terminate_stale_connections_skips_wait_when_nothing_terminated():
    db = MagicMock()
    db.query_one.return_value = 1
    db.query_all.return_value = []

    with patch('hive.indexer.sync.time.sleep') as sleep:
        _sync_with_db(db)._terminate_stale_connections()

    sleep.assert_not_called()
    db.query_col.assert_not_called()


class _Activity:
    """pg_stat_activity's hivemind_* backends, honouring a query's `application_name NOT IN (...)` filter."""

    def __init__(self, names: list[str]) -> None:
        self.names = names

    def query_col(self, sql: str) -> list[str]:
        excluded = sql.partition('NOT IN')[2]
        return [name for name in self.names if f"'{name}'" not in excluded]


def test_visibility_watch_connections_opened_between_live_blocks_are_not_a_leak() -> None:
    db = MagicMock()
    activity = _Activity(['hivemind_root'])
    db.query_col.side_effect = activity.query_col
    sync = _sync_with_db(db)

    with patch.object(DbState, '_visibility_watch', MagicMock()):
        before = sync._get_active_db_connections()
        activity.names = ['hivemind_root', 'hivemind_visibility_check', 'hivemind_visibility_vacuum']
        SyncHiveDb._assert_connections_closed(before, sync._get_active_db_connections())

        activity.names.append('hivemind_X')
        with pytest.raises(AssertionError) as excinfo:
            SyncHiveDb._assert_connections_closed(before, sync._get_active_db_connections())
    assert "leaked: ['hivemind_X']" in str(excinfo.value)


def test_live_switch_sweep_spares_a_running_visibility_watch_but_startup_terminates_a_leftover_one() -> None:
    db = MagicMock()
    db.query_one.return_value = 4242
    db.query_all.return_value = []

    _sync_with_db(db)._terminate_stale_connections()
    assert 'NOT IN' not in db.query_all.call_args.args[0]

    with patch.object(DbState, '_visibility_watch', MagicMock()):
        _sync_with_db(db)._terminate_stale_connections()
    live_sweep = db.query_all.call_args.args[0]
    assert (
        "application_name NOT IN ('hivemind_visibility_vacuum', 'hivemind_visibility_check', "
        "'hivemind_compact_hive_posts', 'hivemind_compaction_check')"
    ) in live_sweep
