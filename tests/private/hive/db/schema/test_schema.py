"""Private-interface tests for hive.db.schema internals."""

import logging
from unittest.mock import MagicMock

import psycopg2.errors
import pytest

from hive.db.schema import _runtime_code_lock, _try_create_extension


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
