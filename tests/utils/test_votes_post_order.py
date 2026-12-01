"""Guard the rewrite of hive_votes in post order at an initial sync's index restore.

The ordering's session raises its maintenance settings to the ordering's floor,
sized from the database server's settings and not the indexer host's RAM, then
drops the primary key and unique constraint, then the registered (post_id, voter_id)
index is built from its registered command, hive_votes is clustered on it and
vacuumed, and only then are its other indexes restored, beside the builds of the two
constraints' unique indexes, which then become the constraints. A rerun that finds
the index already clustered, and every restore outside an initial sync, leaves the
table as it is. CLUSTER sets the mark when it commits, so a restart after an
interruption before that clusters the table again, and one after it does not; either
ends with both constraints. A BM25 build running beside the rewrite does not hold
the vacuum back.
"""

import logging
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

import hive.conf
from hive.conf import Conf
from hive.db.adapter import Db
from hive.db.db_state import DbState

_COMMAND = 'create index if not exists hive_votes_post_id_voter_id_idx on hivemind_app.hive_votes (post_id, voter_id)'
_CLUSTER = 'CLUSTER hivemind_app.hive_votes USING hive_votes_post_id_voter_id_idx'
_VACUUM = 'VACUUM (FREEZE, ANALYZE) hivemind_app.hive_votes'
_RESTORE_HIVE_VOTES = "SELECT hive.app_restore_indexes('hivemind_app', 'hivemind_app.hive_votes')"
_ORDERING = [_COMMAND, _CLUSTER, _VACUUM]
_PKEY = 'hive_votes_pkey'
_UK = 'hive_votes_voter_id_author_id_permlink_id_uk'
_DROP_CONSTRAINTS = (
    f'ALTER TABLE hivemind_app.hive_votes DROP CONSTRAINT IF EXISTS {_PKEY}, DROP CONSTRAINT IF EXISTS {_UK}'
)
_BUILD_PKEY = f'CREATE UNIQUE INDEX IF NOT EXISTS {_PKEY} ON hivemind_app.hive_votes (id)'
_BUILD_UK = f'CREATE UNIQUE INDEX IF NOT EXISTS {_UK} ON hivemind_app.hive_votes (voter_id, author_id, permlink_id)'
_ADD_PKEY = f'ALTER TABLE hivemind_app.hive_votes ADD CONSTRAINT {_PKEY} PRIMARY KEY USING INDEX {_PKEY}'
_ADD_UK = f'ALTER TABLE hivemind_app.hive_votes ADD CONSTRAINT {_UK} UNIQUE USING INDEX {_UK}'


class _ProcessExit(BaseException):
    """The process ending mid-statement: no code of the rewrite catches it."""


class _Database:
    """A connection recording its statements, whose registration row carries the clustering mark it keeps.

    CLUSTER sets the mark only once it has completed. hive_votes' constraints are
    dropped and added by the statements that do so.
    """

    def __init__(self, registered: bool = True, clustered: bool = False) -> None:
        self.statements: list[str] = []
        self.parameters: dict[str, dict[str, Any]] = {}
        self.registered = registered
        self.clustered = clustered
        self.constraints = {_PKEY, _UK}
        self.exit_at: str | None = None
        self._lock = threading.Lock()

    def clone(self, name: str) -> _Database:
        return self

    def close(self) -> None:
        pass

    def query_no_return(self, sql: str, **kwargs: Any) -> None:
        with self._lock:
            self.statements.append(sql)
            if kwargs:
                self.parameters[sql] = kwargs
        if sql == self.exit_at:
            raise _ProcessExit
        if sql == _CLUSTER:
            self.clustered = True
        elif sql == _DROP_CONSTRAINTS:
            self.constraints.clear()
        elif sql in (_ADD_PKEY, _ADD_UK):
            self.constraints.add(_PKEY if sql == _ADD_PKEY else _UK)

    query_no_return_autocommit = query_no_return

    def query_col(self, sql: str, **kwargs: Any) -> list[Any]:
        return sorted(self.constraints) if 'pg_constraint' in sql else []

    def query_row(self, sql: str) -> Any:
        if 'hafd.indexes_constraints' in sql:
            self.query_no_return('registration lookup')
            if not self.registered:
                return None
            return MagicMock(_mapping={'command': _COMMAND, 'clustered': self.clustered})
        assert 'relallvisible' in sql, sql
        return MagicMock(
            _mapping={
                'relpages': 100,
                'relallvisible': 100,
                'maintenance_work_mem': '8GB',
                'max_parallel_maintenance_workers': '4',
                'max_parallel_workers': '12',
            }
        )


def _run_in_order(
    info: str, methods: Sequence[tuple[str, Callable[..., None], list[Any]]], max_workers: int | None = None
) -> None:
    for _description, method, args in methods:
        method(*args)


@contextmanager
def _db_state(
    database: _Database,
    initial_sync: bool = True,
    run_tasks: Callable[..., None] = _run_in_order,
) -> Iterator[None]:
    with (
        patch.object(DbState, 'db', staticmethod(lambda: database)),
        patch.object(DbState, 'process_tasks_in_threads', staticmethod(run_tasks)),
        patch.multiple(
            DbState,
            _initial_sync=initial_sync,
            _indexes_were_enabled=False,
            _indexes_were_disabled=True,
            _deferred_index_tables=[],
        ),
        patch('hive.db.schema.ensure_tables_logged', lambda *a: None),
    ):
        yield


def _ordering_statements(statements: list[str]) -> list[str]:
    return [sql for sql in statements if sql in _ORDERING]


def test_initial_sync_clusters_hive_votes_before_restoring_its_indexes() -> None:
    database = _Database()
    with _db_state(database):
        DbState.ensure_indexes_are_enabled()

    statements = database.statements
    assert _ordering_statements(statements) == _ORDERING
    assert statements.index(_VACUUM) < statements.index(_RESTORE_HIVE_VOTES)
    assert database.clustered


def test_cluster_rebuilds_neither_constraint_and_they_are_rebuilt_beside_the_restore() -> None:
    database = _Database()
    with _db_state(database):
        DbState.ensure_indexes_are_enabled()

    statements = database.statements
    assert statements.index(_DROP_CONSTRAINTS) < statements.index(_CLUSTER)
    after_vacuum = statements[statements.index(_VACUUM) :]
    builds = [_RESTORE_HIVE_VOTES, _BUILD_PKEY, _BUILD_UK]
    assert set(builds) <= set(after_vacuum)
    assert max(statements.index(sql) for sql in builds) < min(statements.index(_ADD_PKEY), statements.index(_ADD_UK))
    assert database.constraints == {_PKEY, _UK}


def test_ordering_logs_the_maintenance_settings_it_ran_with(caplog: pytest.LogCaptureFixture) -> None:
    database = _Database()
    with _db_state(database), caplog.at_level(logging.INFO, logger='hive.db.db_state'):
        DbState.ensure_indexes_are_enabled()

    [ordered] = [r.getMessage() for r in caplog.records if r.getMessage().startswith('[MASSIVE] Ordered ')]
    assert ordered.endswith(
        '100 of 100 pages all-visible; maintenance_work_mem 8GB, max_parallel_maintenance_workers 4, '
        'max_parallel_workers 12'
    )


@pytest.mark.parametrize(
    'host_memory_mb', [pytest.param(4096.0, id='4GB host'), pytest.param(253952.0, id='248GB host')]
)
def test_ordering_raises_its_sessions_maintenance_settings_before_building_the_index_whatever_the_host(
    host_memory_mb: float,
) -> None:
    database = _Database()
    with (
        _db_state(database),
        patch.object(DbState, 'votes_order_maintenance_work_mem', '1GB'),
        patch('hive.utils.misc.psutil.virtual_memory', lambda: MagicMock(total=host_memory_mb * 1024 * 1024)),
    ):
        DbState.ensure_indexes_are_enabled()

    # The ordering's session, then each constraint build's.
    raising = [sql for sql in database.statements if "set_config('max_parallel_maintenance_workers'" in sql]
    assert len(raising) == 3
    assert database.statements.index(raising[0]) < database.statements.index(_COMMAND)
    for sql in raising:
        assert database.parameters[sql] == {'memory': '1GB', 'shared_buffers_fraction': 8, 'workers': 8}
        assert "current_setting('shared_buffers')" in sql
        assert "current_setting('max_parallel_workers')" in sql


def test_ordering_with_its_floor_turned_off_keeps_the_servers_maintenance_settings() -> None:
    database = _Database()
    with _db_state(database), patch.object(DbState, 'votes_order_maintenance_work_mem', '0'):
        DbState.ensure_indexes_are_enabled()

    assert not [sql for sql in database.statements if 'set_config(' in sql]
    assert _ordering_statements(database.statements) == _ORDERING


def _parsed_conf(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, *argv: str) -> Conf:
    monkeypatch.setattr(sys, 'argv', ['hive', 'sync', *argv])
    monkeypatch.setattr(hive.conf, 'REPTRACKER_SCHEMA_NAME', hive.conf.REPTRACKER_SCHEMA_NAME)
    root = logging.getLogger()
    level = root.level
    request.addfinalizer(lambda: root.setLevel(level))
    conf = Conf()
    # configargparse keeps one parser per name; a fresh name gets a parser with no arguments added yet.
    conf.init_argparse(name=request.node.nodeid)
    return conf


@pytest.mark.parametrize(
    ('argv', 'env', 'floor'),
    [
        ((), None, '1GB'),
        ((), '0', '0'),
        (('--votes-order-maintenance-work-mem=256MB',), '2GB', '256MB'),
    ],
    ids=['default', 'env-off', 'option-over-env'],
)
def test_the_ordering_floor_is_configurable_and_on_by_default(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, argv: tuple[str, ...], env: str | None, floor: str
) -> None:
    if env is None:
        monkeypatch.delenv('VOTES_ORDER_MAINTENANCE_WORK_MEM', raising=False)
    else:
        monkeypatch.setenv('VOTES_ORDER_MAINTENANCE_WORK_MEM', env)

    assert _parsed_conf(monkeypatch, request, *argv).get('votes_order_maintenance_work_mem') == floor


@pytest.mark.parametrize('value', ['8', '1.5GB', '-1GB', "1GB'; SELECT 1; --"])
def test_the_ordering_floor_refuses_a_size_without_a_whole_number_and_unit(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, value: str
) -> None:
    monkeypatch.delenv('VOTES_ORDER_MAINTENANCE_WORK_MEM', raising=False)
    with pytest.raises(SystemExit):
        _parsed_conf(monkeypatch, request, f'--votes-order-maintenance-work-mem={value}')


def test_rerun_after_the_rewrite_does_not_cluster_again() -> None:
    database = _Database(clustered=True)
    with _db_state(database):
        DbState.ensure_indexes_are_enabled()

    assert 'registration lookup' in database.statements
    assert _ordering_statements(database.statements) == []
    assert _RESTORE_HIVE_VOTES in database.statements


def test_unregistered_index_leaves_hive_votes_unordered_but_restored() -> None:
    database = _Database(registered=False)
    with _db_state(database):
        DbState.ensure_indexes_are_enabled()

    assert _ordering_statements(database.statements) == []
    assert _RESTORE_HIVE_VOTES in database.statements


def test_restore_outside_an_initial_sync_keeps_the_table() -> None:
    database = _Database()
    with _db_state(database, initial_sync=False):
        DbState.ensure_indexes_are_enabled(build_search_index=True)

    assert 'registration lookup' not in database.statements
    assert _ordering_statements(database.statements) == []
    assert _RESTORE_HIVE_VOTES in database.statements


@pytest.mark.parametrize('exit_at', [_COMMAND, _CLUSTER])
def test_ordering_interrupted_before_cluster_completes_is_redone_on_restart(exit_at: str) -> None:
    uninterrupted = _Database()
    with _db_state(uninterrupted):
        DbState.ensure_indexes_are_enabled()

    database = _Database()
    database.exit_at = exit_at
    with _db_state(database), pytest.raises(_ProcessExit):
        DbState.ensure_indexes_are_enabled()
    assert not database.clustered

    database.exit_at = None
    database.statements = []
    with _db_state(database):
        DbState.ensure_indexes_are_enabled()

    # The restore and the constraint builds run on threads of their own, in any order.
    assert sorted(database.statements) == sorted(uninterrupted.statements)
    assert database.clustered
    assert database.constraints == {_PKEY, _UK}


@pytest.mark.parametrize('exit_at', [_VACUUM, _RESTORE_HIVE_VOTES])
def test_ordering_interrupted_after_cluster_completes_is_not_redone_on_restart(exit_at: str) -> None:
    database = _Database()
    database.exit_at = exit_at
    with _db_state(database), pytest.raises(_ProcessExit):
        DbState.ensure_indexes_are_enabled()
    assert database.clustered

    database.exit_at = None
    database.statements = []
    with _db_state(database):
        DbState.ensure_indexes_are_enabled()

    assert _ordering_statements(database.statements) == []
    assert _RESTORE_HIVE_VOTES in database.statements
    assert database.constraints == {_PKEY, _UK}


def test_a_start_after_a_stop_before_the_constraints_are_rebuilt_rebuilds_them_and_only_them() -> None:
    database = _Database()
    database.exit_at = _BUILD_PKEY
    with _db_state(database), pytest.raises(_ProcessExit):
        DbState.ensure_indexes_are_enabled()
    assert database.clustered
    assert _PKEY not in database.constraints

    database.exit_at = None
    database.statements = []
    DbState.ensure_votes_constraints(cast(Db, database))

    assert database.constraints == {_PKEY, _UK}
    assert _ordering_statements(database.statements) == []
    assert _RESTORE_HIVE_VOTES not in database.statements

    database.statements = []
    DbState.ensure_votes_constraints(cast(Db, database))

    assert [sql for sql in database.statements if 'CONSTRAINT' in sql or 'UNIQUE INDEX' in sql] == []


def _run_in_threads(
    info: str, methods: Sequence[tuple[str, Callable[..., None], list[Any]]], max_workers: int | None = None
) -> None:
    threads = [threading.Thread(target=method, args=args) for _description, method, args in methods]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def test_bm25_build_runs_beside_the_ordering_without_holding_back_its_vacuum() -> None:
    database = _Database()
    votes_restored = threading.Event()

    def build_bm25(db: Any) -> None:
        assert votes_restored.wait(timeout=10), 'the hive_votes restore waited for the BM25 build'
        database.query_no_return('bm25 built')

    def restore(db: Any, full_table_name: str, synchronized_scans: bool = False) -> None:
        database.query_no_return(f"SELECT hive.app_restore_indexes('hivemind_app', '{full_table_name}')")
        if full_table_name == 'hivemind_app.hive_votes':
            votes_restored.set()

    with (
        _db_state(database, run_tasks=_run_in_threads),
        patch.object(DbState, '_restore_bm25_index', staticmethod(build_bm25)),
        patch.object(DbState, '_restore_indexes_per_table', staticmethod(restore)),
    ):
        DbState.ensure_indexes_are_enabled(defer_to_finalization=True, build_search_index=True)

    statements = database.statements
    assert _ordering_statements(statements) == _ORDERING
    assert statements.index(_VACUUM) < statements.index('bm25 built')


def test_a_restore_without_build_search_index_leaves_bm25_to_finalization() -> None:
    database = _Database()
    build = MagicMock()
    with _db_state(database), patch.object(DbState, '_restore_bm25_index', build):
        DbState.ensure_indexes_are_enabled(defer_to_finalization=True)

    build.assert_not_called()
    assert _VACUUM in database.statements
