"""Guard the rewrite of hive_votes in post order at an initial sync's index restore.

The ordering's session raises its maintenance settings to the ordering's floor,
sized from the database server's settings and not the indexer host's RAM, then
drops the primary key and unique constraint, then the registered (post_id, block_num,
rshares, is_effective) index is built from its registered command (a no-op when the
switch to the batches with indexes built it), hive_votes is clustered on it and
analyzed, its vacuum left to live sync's visibility watch, and only then are its other missing registered indexes and the two
constraints' unique indexes built, all at once, each on a connection of its own (the
builds beyond three sharing three sessions' maintenance memory); the unique indexes
then become the constraints, and HAF's restore of the table, which finds every index
built, records them restored. A rerun that finds
the index already clustered, and every restore outside an initial sync, leaves the
table as it is. CLUSTER sets the mark when it commits, so a restart after an
interruption before that clusters the table again, and one after it does not; either
ends with both constraints. Before finalization, an initial sync's index phase
leaves hive_votes' index restore to finalization. Right before finalization it
starts the rewrite on a thread of its own, which finalization waits for; when
batches with indexes follow, it leaves the rewrite to finalization too and builds
only the indexes those batches read; the rewrite then
keeps the one it clusters on and drops the other before its CLUSTER, and the restore
after it builds that one again, whatever HAF holds it as.
"""

import logging
import re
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

_COVERING = 'hive_votes_post_id_block_num_rshares_vote_is_effective_idx'
_COMMAND = (
    f'create index if not exists {_COVERING} on hivemind_app.hive_votes (post_id, block_num, rshares, is_effective)'
)
_CLUSTER = f'CLUSTER hivemind_app.hive_votes USING {_COVERING}'
_ANALYZE = 'ANALYZE hivemind_app.hive_votes'
_RESTORE_HIVE_VOTES = "SELECT hive.app_restore_indexes('hivemind_app', 'hivemind_app.hive_votes')"
_ORDERING = [_COMMAND, _CLUSTER, _ANALYZE]
_BLOCK_NUM_COMMAND = 'create index if not exists hive_votes_block_num_idx on hivemind_app.hive_votes (block_num)'
_BLOCK_NUM = 'hive_votes_block_num_idx'
_VOTER_COMMAND = (
    'create index if not exists hive_votes_post_id_voter_id_idx on hivemind_app.hive_votes (post_id, voter_id)'
)
_DROP_BATCH_INDEXES = f'DROP INDEX IF EXISTS hivemind_app.{_BLOCK_NUM}'
_INDEX_BUILDS = {
    _VOTER_COMMAND: 'hive_votes_post_id_voter_id_idx',
    _BLOCK_NUM_COMMAND: _BLOCK_NUM,
    _COMMAND: _COVERING,
}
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
        # Massive sync dropped the registered indexes; the clustering mark lives on the order index.
        self.indexes: set[str] = {_COVERING} if clustered else set()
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
        elif sql in _INDEX_BUILDS:
            self.indexes.add(_INDEX_BUILDS[sql])
        elif sql == _DROP_BATCH_INDEXES:
            self.indexes.discard(_BLOCK_NUM)
        elif sql == _RESTORE_HIVE_VOTES:
            self.indexes |= set(_INDEX_BUILDS.values())
        elif sql == _DROP_CONSTRAINTS:
            self.constraints.clear()
        elif sql in (_ADD_PKEY, _ADD_UK):
            self.constraints.add(_PKEY if sql == _ADD_PKEY else _UK)

    query_no_return_autocommit = query_no_return

    def query_all(self, sql: str, **kwargs: Any) -> list[Any]:
        assert 'hafd.indexes_constraints' in sql and 'to_regclass' in sql, sql
        # The registered foreign keys share the table; HAF restores them with the other constraints.
        assert 'is_index AND NOT is_foreign_key' in sql, sql
        if not self.registered:
            return []
        commands = {name: command for command, name in _INDEX_BUILDS.items()}
        missing = [name for name in kwargs['names'] or commands if name not in self.indexes]
        return [MagicMock(_mapping={'name': name, 'command': commands[name]}) for name in missing]

    def query_col(self, sql: str, **kwargs: Any) -> list[Any]:
        return sorted(self.constraints) if 'pg_constraint' in sql else []

    def query_one(self, sql: str) -> int:
        assert "pg_size_bytes(current_setting('maintenance_work_mem'))" in sql, sql
        return 2**30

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
            _votes_order_deferred=False,
            _votes_ordering=None,
            _votes_vacuum_owed=False,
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
    assert statements.index(_ANALYZE) < statements.index(_RESTORE_HIVE_VOTES)
    assert database.clustered


def test_ordering_leaves_hive_votes_vacuum_to_live_sync() -> None:
    database = _Database()
    with _db_state(database):
        DbState.ensure_indexes_are_enabled()

    assert not [sql for sql in database.statements if sql.upper().startswith('VACUUM')]


def test_a_sync_no_live_sync_follows_vacuums_the_ordered_hive_votes_once() -> None:
    database = _Database()
    with _db_state(database):
        DbState.vacuum_ordered_hive_votes()
        assert not [sql for sql in database.statements if sql.upper().startswith('VACUUM')]
        DbState.ensure_indexes_are_enabled()
        DbState.vacuum_ordered_hive_votes()
        DbState.vacuum_ordered_hive_votes()

    vacuums = [sql for sql in database.statements if sql.upper().startswith('VACUUM')]
    assert vacuums == ['VACUUM hivemind_app.hive_votes']
    assert database.statements.index(_RESTORE_HIVE_VOTES) < database.statements.index(vacuums[0])


def test_cluster_rebuilds_neither_constraint_and_they_are_rebuilt_beside_the_other_indexes() -> None:
    database = _Database()
    with _db_state(database):
        DbState.ensure_indexes_are_enabled()

    statements = database.statements
    assert statements.index(_DROP_CONSTRAINTS) < statements.index(_CLUSTER)
    after_analyze = statements[statements.index(_ANALYZE) :]
    builds = [_BUILD_PKEY, _BUILD_UK, _VOTER_COMMAND, _BLOCK_NUM_COMMAND]
    assert set(builds) <= set(after_analyze)
    attached = min(statements.index(_ADD_PKEY), statements.index(_ADD_UK))
    assert max(statements.index(sql) for sql in builds) < attached
    # HAF's restore comes last and finds every registered index built.
    assert max(statements.index(_ADD_PKEY), statements.index(_ADD_UK)) < statements.index(_RESTORE_HIVE_VOTES)
    assert database.constraints == {_PKEY, _UK}
    assert database.indexes == set(_INDEX_BUILDS.values())


def test_ordering_logs_the_maintenance_settings_it_ran_with(caplog: pytest.LogCaptureFixture) -> None:
    database = _Database()
    with _db_state(database), caplog.at_level(logging.INFO, logger='hive.db.db_state'):
        DbState.ensure_indexes_are_enabled()

    [ordered] = [r.getMessage() for r in caplog.records if r.getMessage().startswith('[MASSIVE] Ordered ')]
    assert re.search(r'\(index build [\d.]+s, CLUSTER [\d.]+s, ANALYZE [\d.]+s\)', ordered), ordered
    assert ordered.endswith(
        "100 of 100 pages all-visible, the VACUUM left to live sync's visibility watch; "
        'maintenance_work_mem 8GB, max_parallel_maintenance_workers 4, max_parallel_workers 12'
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

    # The ordering's session, then each build's after it: the two constraints' and the two missing registered ones'.
    raising = [sql for sql in database.statements if "set_config('max_parallel_maintenance_workers'" in sql]
    assert len(raising) == 5
    assert database.statements.index(raising[0]) < database.statements.index(_COMMAND)
    for sql in raising:
        assert database.parameters[sql] == {'memory': '1GB', 'shared_buffers_fraction': 8, 'workers': 8}
        assert "current_setting('shared_buffers')" in sql
        assert "current_setting('max_parallel_workers')" in sql
    # The four builds run at once share three sessions' memory.
    sharing = [sql for sql in database.statements if ':sessions / :builds' in sql]
    assert len(sharing) == 4
    assert database.parameters[sharing[0]] == {'sessions': 3, 'builds': 4}


def test_index_builds_up_to_three_at_once_keep_their_sessions_memory() -> None:
    database = _Database()
    with _db_state(database):
        DbState.ensure_indexes_are_enabled(defer_to_finalization=True, massive_batches_follow=True)

    assert _BLOCK_NUM_COMMAND in database.statements
    assert not [sql for sql in database.statements if ':sessions / :builds' in sql]


def test_ordering_with_its_floor_turned_off_keeps_the_servers_maintenance_settings() -> None:
    database = _Database()
    with _db_state(database), patch.object(DbState, 'votes_order_maintenance_work_mem', '0'):
        DbState.ensure_indexes_are_enabled()

    assert not [sql for sql in database.statements if 'set_config(' in sql and ':sessions' not in sql]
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
        DbState.ensure_indexes_are_enabled(defer_to_finalization=True, massive_batches_follow=True)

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


@pytest.mark.parametrize('exit_at', [_ANALYZE, _RESTORE_HIVE_VOTES])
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


def test_the_index_phase_before_massive_batches_builds_only_the_indexes_they_read() -> None:
    database = _Database()
    with _db_state(database):
        DbState.ensure_indexes_are_enabled(defer_to_finalization=True, massive_batches_follow=True)

    assert sorted(sql for sql in database.statements if 'hive_votes' in sql) == sorted([_BLOCK_NUM_COMMAND, _COMMAND])
    assert not database.clustered
    assert database.constraints == {_PKEY, _UK}


def test_the_index_phase_right_before_finalization_starts_the_ordering_and_leaves_hive_votes_indexes_to_it() -> None:
    database = _Database()
    release = threading.Event()
    record = _Database.query_no_return

    def query_no_return(self: _Database, sql: str, **kwargs: Any) -> None:
        if sql == _CLUSTER:
            release.wait(5)
        record(self, sql, **kwargs)

    with _db_state(database), patch.object(_Database, 'query_no_return', query_no_return):
        DbState.ensure_indexes_are_enabled(defer_to_finalization=True)
        # The index phase returns while the ordering still runs.
        assert not database.clustered
        assert _RESTORE_HIVE_VOTES not in database.statements
        release.set()
        # The vacuums before finalization's fills wait for it rather than order hive_votes again.
        DbState._finish_votes_ordering(cast(Db, database))
        assert database.clustered
        statements = list(database.statements)
        DbState._restore_deferred_indexes()

    assert _ordering_statements(statements) == _ORDERING
    assert _ordering_statements(database.statements) == _ORDERING, 'hive_votes was ordered twice'
    assert database.statements.index(_ANALYZE) < database.statements.index(_RESTORE_HIVE_VOTES)
    assert database.constraints == {_PKEY, _UK}


def test_a_failed_ordering_started_by_the_index_phase_fails_the_finalization_waiting_for_it() -> None:
    database = _Database()
    database.exit_at = _CLUSTER
    with _db_state(database), patch('threading.excepthook', lambda args: None):
        DbState.ensure_indexes_are_enabled(defer_to_finalization=True)
        with pytest.raises(_ProcessExit):
            DbState._finish_votes_ordering(cast(Db, database))

    assert not database.clustered


def test_finalization_orders_deferred_hive_votes_once_cluster_rebuilding_only_its_order() -> None:
    database = _Database()
    with _db_state(database):
        DbState.ensure_indexes_are_enabled(defer_to_finalization=True, massive_batches_follow=True)
        after_switch = list(database.statements)
        database.statements = []
        DbState._restore_deferred_indexes()
        statements = list(database.statements)
        DbState._restore_deferred_indexes()

    assert _ordering_statements(statements) == _ORDERING
    assert statements.index(_DROP_CONSTRAINTS) < statements.index(_CLUSTER)
    assert statements.index(_DROP_BATCH_INDEXES) < statements.index(_CLUSTER)
    assert statements.index(_ANALYZE) < statements.index(_RESTORE_HIVE_VOTES)
    assert database.clustered
    assert database.constraints == {_PKEY, _UK}
    assert database.statements == statements, 'a second restore ordered hive_votes again'
    after_cluster = statements[statements.index(_CLUSTER) :]
    assert _COMMAND not in after_cluster, 'the index CLUSTER rebuilt was built again'
    assert after_cluster.count(_BLOCK_NUM_COMMAND) == 1
    assert after_cluster.index(_BLOCK_NUM_COMMAND) < after_cluster.index(_RESTORE_HIVE_VOTES)
    assert not [sql for sql in statements if sql.startswith('DROP INDEX') and _COVERING in sql], (
        'the index CLUSTER orders by was dropped, so the switch built it for nothing'
    )
    assert _COMMAND in after_switch, 'the switch did not build the index CLUSTER orders by'


def test_a_batch_index_the_ordering_dropped_and_haf_holds_as_present_is_built_before_the_restore() -> None:
    database = _Database()
    with _db_state(database):
        DbState.ensure_indexes_are_enabled(defer_to_finalization=True, massive_batches_follow=True)
        database.statements = []
        with patch.object(_Database, 'query_no_return', _without_haf_rebuilding(_BLOCK_NUM)):
            DbState._restore_deferred_indexes()

    statements = database.statements
    assert statements.index(_BLOCK_NUM_COMMAND) < statements.index(_RESTORE_HIVE_VOTES)
    assert _BLOCK_NUM in database.indexes


def _without_haf_rebuilding(name: str) -> Callable[..., None]:
    """_Database.query_no_return with HAF's restore of hive_votes leaving `name` out."""
    record = _Database.query_no_return

    def query_no_return(self: _Database, sql: str, **kwargs: Any) -> None:
        present = name in self.indexes
        record(self, sql, **kwargs)
        if sql == _RESTORE_HIVE_VOTES and not present:
            self.indexes.discard(name)

    return query_no_return
