"""Guard the order of hive_post_data's frozen vacuum and the BM25 build (#548).

On a table massive sync has just written, the build's heap scan sets every row's
hint bits beside the table's own vacuum and took five times as long, so the build
starts only after a VACUUM (FREEZE, ANALYZE) of hive_post_data has ended: in the
index phase (on the build's own task, beside the other tables' index restores)
and in finalization's fills. The table is frozen once: the vacuum before
finalization leaves it out when the index phase froze it, and a build in the
fills does not vacuum it again after that vacuum froze it. A massive phase
without indexes writes it again, so its next build freezes it again.
"""

import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import psycopg2

from hive.db.adapter import Db
from hive.db.db_state import DbState

_FREEZE = 'VACUUM (FREEZE, VERBOSE, ANALYZE) hivemind_app.hive_post_data'
_FREEZE_END = 'end: ' + _FREEZE
_CREATE_BM25 = 'CREATE INDEX IF NOT EXISTS hive_post_data_bm25_idx'
_TABLES = ['hivemind_app.hive_posts', 'hivemind_app.hive_post_data', 'hivemind_app.hive_votes']


class _Database:
    """Every connection of the run: records its statements in order; a VACUUM takes `vacuum_seconds`."""

    def __init__(self, vacuum_seconds: float = 0.0) -> None:
        self.statements: list[str] = []
        self._vacuum_seconds = vacuum_seconds
        self._lock = threading.Lock()

    def _record(self, sql: str) -> None:
        with self._lock:
            self.statements.append(sql)

    def clone(self, name: str) -> _Database:
        return self

    def close(self) -> None:
        pass

    def query_one(self, sql: str, **kwargs: Any) -> bool:
        assert "to_regclass('hivemind_app.hive_post_data_bm25_idx')" in sql, sql
        return any(s.startswith(_CREATE_BM25) for s in self.statements)

    def query_all(self, sql: str, **kwargs: Any) -> list[Any]:
        assert 'information_schema.tables' in sql, sql
        return [MagicMock(_mapping={'table_name': t}) for t in _TABLES]

    def query_no_return(self, sql: str, **kwargs: Any) -> None:
        self._record(sql)

    def query_no_return_autocommit(self, sql: str) -> None:
        self._record(sql)
        time.sleep(self._vacuum_seconds)
        self._record('end: ' + sql)

    def builds(self) -> list[int]:
        return [i for i, s in enumerate(self.statements) if s.startswith(_CREATE_BM25)]

    def vacuums_of_post_data(self) -> list[str]:
        return [s for s in self.statements if s.startswith('VACUUM') and s.endswith('hivemind_app.hive_post_data')]


@contextmanager
def _db_state(database: _Database) -> Iterator[None]:
    with (
        patch.object(DbState, 'db', staticmethod(lambda: database)),
        patch.object(DbState, '_post_data_frozen', False),
        patch('hive.db.schema.pg_search_available', True),
    ):
        yield


def test_the_index_phase_builds_bm25_after_the_freeze_ends_beside_the_other_restores() -> None:
    database = _Database(vacuum_seconds=0.3)

    def restore(db: Any, full_table_name: str) -> None:
        database.query_no_return(f'restore {full_table_name}')

    with (
        _db_state(database),
        patch.object(DbState, '_ensure_tables_exist', staticmethod(lambda tables: None)),
        patch.object(DbState, '_restore_indexes_per_table', staticmethod(restore)),
        patch.object(Db, 'max_connections', 8),
    ):
        DbState._restore_indexes_in_threads(order_votes=False, build_search_index=True)

    statements = database.statements
    assert database.vacuums_of_post_data() == [_FREEZE]
    assert database.builds() == [database.builds()[0]]
    assert statements.index(_FREEZE_END) < database.builds()[0]
    assert statements.index('restore hivemind_app.hive_votes') < statements.index(_FREEZE_END), (
        'the other tables waited for the hive_post_data vacuum'
    )


def test_the_fills_build_bm25_after_the_freeze_ends_and_after_the_recompute() -> None:
    database = _Database(vacuum_seconds=0.1)
    recomputed: Future[None] = Future()
    recomputed.set_result(None)

    with _db_state(database):
        DbState._restore_bm25_index_after_recompute(DbState.db(), recomputed)

    assert database.vacuums_of_post_data() == [_FREEZE]
    assert database.statements.index(_FREEZE_END) < database.builds()[0]


def test_the_vacuum_before_finalization_freezes_post_data_once_ahead_of_a_build_in_the_fills() -> None:
    database = _Database()
    with _db_state(database):
        DbState.vacuum_all_hivemind_tables_in_threads()
        DbState._restore_bm25_index(database)

    assert database.vacuums_of_post_data() == [_FREEZE]
    assert database.statements.index(_FREEZE_END) < database.builds()[0]


def test_post_data_frozen_by_the_index_phase_is_not_vacuumed_again_before_finalization() -> None:
    database = _Database()
    with _db_state(database):
        DbState._restore_bm25_index(database)
        DbState.vacuum_all_hivemind_tables_in_threads()

    assert database.vacuums_of_post_data() == [_FREEZE]
    assert 'VACUUM (FREEZE, VERBOSE, ANALYZE) hivemind_app.hive_votes' in database.statements


def test_a_massive_phase_without_indexes_makes_the_next_build_freeze_again() -> None:
    database = _Database()
    with (
        _db_state(database),
        patch.multiple(DbState, _indexes_were_disabled=False, _initial_sync=True, _deferred_index_tables=[]),
        patch.object(DbState, '_drop_indexes_in_threads', staticmethod(lambda: None)),
    ):
        DbState._freeze_post_data(DbState.db())
        DbState.ensure_indexes_are_disabled()
        DbState._restore_bm25_index(database)

    assert database.vacuums_of_post_data() == [_FREEZE, _FREEZE]
    assert database.statements.index(_FREEZE_END, database.statements.index(_FREEZE_END) + 1) < database.builds()[0]


def test_a_freeze_without_a_connection_leaves_post_data_to_the_next_vacuum() -> None:
    database = _Database()
    refused = MagicMock(side_effect=psycopg2.OperationalError('too many clients'))
    with _db_state(database):
        with patch.object(DbState, '_VACUUM_CONNECT_BACKOFF_SECONDS', 0.0), patch.object(database, 'clone', refused):
            DbState._freeze_post_data(DbState.db())
        assert database.vacuums_of_post_data() == []
        DbState.vacuum_all_hivemind_tables_in_threads()

    assert database.vacuums_of_post_data() == [_FREEZE]
