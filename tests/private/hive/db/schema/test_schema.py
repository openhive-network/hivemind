"""Private-interface tests for hive.db.schema internals."""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import psycopg2.errors
import pytest

from hive.db.schema import _query_retrying_catalog_conflicts, _runtime_code_lock, _try_create_extension


def test_failed_create_extension_logs_the_first_line_of_the_error(caplog: pytest.LogCaptureFixture) -> None:
    db = MagicMock()
    db.query.side_effect = psycopg2.errors.FeatureNotSupported(
        'pg_search must be loaded via shared_preload_libraries\nCONTEXT:  SQL statement "LOAD"'
    )

    with caplog.at_level(logging.WARNING, logger='hive.db.schema'):
        assert _try_create_extension(db, 'pg_search') is False

    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert messages == ['Could not create extension pg_search: pg_search must be loaded via shared_preload_libraries']


@pytest.mark.parametrize(
    ('lock_free', 'expected'),
    [
        (True, ['pg_try_advisory_lock', 'pg_advisory_unlock']),
        (False, ['pg_try_advisory_lock', 'pg_advisory_lock', 'pg_advisory_unlock']),
    ],
)
def test_runtime_code_lock_is_released_when_the_body_raises(lock_free: bool, expected: list[str]) -> None:
    db = MagicMock()
    db.query_one.return_value = lock_free

    with pytest.raises(psycopg2.errors.InternalError_), _runtime_code_lock(db):
        raise psycopg2.errors.InternalError_('tuple concurrently updated')

    statements = [call.args[0] for call in db.mock_calls]
    assert [sql.removeprefix('SELECT ').split('(')[0] for sql in statements] == expected
    assert all(sql.endswith("(hashtext('hivemind_setup_runtime_code'))") for sql in statements)


# psycopg2 sets diag only on errors the server raised; built with type() since psycopg2 has no type stubs.
_InternalErrorWithDiag: type = type(
    '_InternalErrorWithDiag',
    (psycopg2.errors.InternalError_,),
    {'diag': property(lambda self: SimpleNamespace(message_primary=self.args[0]))},
)


def _internal_error(message: str) -> BaseException:
    error: BaseException = _InternalErrorWithDiag(message)
    return error


@pytest.fixture
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr('hive.db.schema.sleep', sleeps.append)
    return sleeps


def test_catalog_conflict_is_retried_until_the_script_succeeds(
    no_backoff: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    db = MagicMock()
    db.query_no_return.side_effect = [
        _internal_error('tuple concurrently updated'),
        _internal_error('tuple concurrently updated'),
        None,
    ]

    with caplog.at_level(logging.WARNING, logger='hive.db.schema'):
        _query_retrying_catalog_conflicts(db, 'GRANT ...', 'grant_hivemind_user.sql')

    assert [call.args for call in db.query_no_return.call_args_list] == [('GRANT ...',)] * 3
    assert no_backoff == [0.5, 1.0]
    assert [r.getMessage() for r in caplog.records] == [
        'grant_hivemind_user.sql: another session updated the same catalog row'
        f' (attempt {attempt}/5, tuple concurrently updated), retrying'
        for attempt in (1, 2)
    ]


def test_catalog_conflict_on_the_last_attempt_is_raised(no_backoff: list[float]) -> None:
    db = MagicMock()
    db.query_no_return.side_effect = _internal_error('tuple concurrently updated')

    with pytest.raises(psycopg2.errors.InternalError_):
        _query_retrying_catalog_conflicts(db, 'GRANT ...', 'grant_hivemind_user.sql')

    assert db.query_no_return.call_count == 5
    assert len(no_backoff) == 4


@pytest.mark.parametrize(
    'error',
    [_internal_error('cache lookup failed for relation 1'), psycopg2.errors.InsufficientPrivilege('permission denied')],
)
def test_other_errors_are_not_retried(no_backoff: list[float], error: psycopg2.Error) -> None:
    db = MagicMock()
    db.query_no_return.side_effect = error

    with pytest.raises(type(error)):
        _query_retrying_catalog_conflicts(db, 'GRANT ...', 'grant_hivemind_user.sql')

    assert db.query_no_return.call_count == 1
    assert no_backoff == []
