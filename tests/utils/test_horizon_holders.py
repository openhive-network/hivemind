"""horizon_holders counts every snapshot a vacuum's horizon keeps, as the hivemind role reads pg_stat_activity.

Without pg_read_all_stats, another role's backend shows its backend_xmin and
backend_xid but no backend_type, state, xact_start or query. HAF's index restore,
seen that way, held hive_posts' compaction back unnoticed (#617). The rows here are
shaped as _HORIZON_HOLDERS_SQL returns them: kind, holder, application_name,
backend_type, has_role, own_role, state, xid_age, open_for, role, xact_start, query.
"""

from typing import Any, cast

import pytest

from hive.db.adapter import Db
from hive.db.visibility import horizon_holders

TARGET = '987654321'
OWN = 'hivemind_root'

HIVED_INDEX = (
    'backend',
    '255121',
    'hived_index',
    None,
    True,
    False,
    None,
    127_928,
    None,
    'haf_admin',
    None,
    '<insufficient privilege>',
)
HIVED_INDEX_PRIVILEGED = (
    'backend',
    '255121',
    'hived_index',
    'client backend',
    True,
    False,
    'active',
    127_928,
    '01:27:08',
    'haf_admin',
    '2026-12-08 04:11:08+00',
    "CALL hive.proc_restore_indexes( 'hafd.operations' );",
)
SLOT = ('replication slot', 'standby', None, None, None, None, None, 4_000_000, None, None, None, None)
PREPARED = ('prepared transaction', 'tx1', None, None, None, None, None, 3_000, '00:10:00', 'haf_admin', 't', None)


def _backend(
    application_name: str,
    backend_type: str | None,
    has_role: bool,
    own_role: bool,
    state: str | None,
    query: str | None,
) -> tuple[Any, ...]:
    return ('backend', '99', application_name, backend_type, has_role, own_role, state, 50_000, None, None, None, query)


class _Db:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows
        self.params: tuple[Any, ...] | None = None

    def query_all_raw(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        self.params = params
        return self.rows


def _holders(*rows: tuple[Any, ...]) -> list[str]:
    db = _Db(list(rows))
    holders = horizon_holders(cast(Db, db), TARGET, OWN)
    assert db.params == (TARGET,)
    return [holder.holder for holder in holders]


@pytest.mark.parametrize('row', [HIVED_INDEX, HIVED_INDEX_PRIVILEGED], ids=['hivemind-role', 'pg_read_all_stats'])
def test_hafs_index_restore_holds_the_horizon_however_it_is_read(row: tuple[Any, ...]) -> None:
    db = _Db([row])
    (holder,) = horizon_holders(cast(Db, db), TARGET, OWN)

    assert holder.holder.startswith('pid 255121 (hived_index, ')
    assert holder.xid_age == 127_928
    assert holder.role == 'haf_admin'


def test_the_unprivileged_shape_names_what_it_can() -> None:
    (holder,) = horizon_holders(cast(Db, _Db([HIVED_INDEX])), TARGET, OWN)
    assert str(holder) == (
        'pid 255121 (hived_index, ?) of role haf_admin: backend_xmin 127928 xids old, query: <insufficient privilege>'
    )


def test_slots_and_prepared_transactions_hold_it() -> None:
    assert _holders(SLOT, PREPARED) == ['replication slot standby', 'prepared transaction tx1']


@pytest.mark.parametrize(
    'row',
    [
        # The sync's own root connection.
        _backend(OWN, 'client backend', True, True, 'active', 'SELECT 1'),
        # Autovacuum, read with and without pg_read_all_stats: a worker has no role.
        _backend('', 'autovacuum worker', False, False, 'active', 'autovacuum: VACUUM hafd.operations'),
        _backend('', None, False, False, None, '<insufficient privilege>'),
        # A plain VACUUM, read with pg_read_all_stats.
        _backend('psql', 'client backend', True, True, 'active', '  vacuum (verbose) hivemind_app.hive_votes'),
    ],
    ids=['own-root', 'autovacuum', 'autovacuum-unprivileged', 'plain-vacuum'],
)
def test_what_the_horizon_ignores_is_left_out(row: tuple[Any, ...]) -> None:
    assert _holders(row) == []


@pytest.mark.parametrize(
    'row',
    [
        # The own application name under another role is not the sync's root.
        _backend(OWN, None, True, False, None, '<insufficient privilege>'),
        # VACUUM FULL takes a snapshot like any statement.
        _backend('psql', 'client backend', True, True, 'active', 'VACUUM (FULL, VERBOSE) hivemind_app.hive_posts'),
        # A VACUUM that has finished leaves its session idle in a transaction that may hold one.
        _backend('psql', 'client backend', True, True, 'idle in transaction', 'VACUUM hivemind_app.hive_votes'),
        # A walsender relaying hot_standby_feedback.
        _backend('walreceiver', None, True, False, None, '<insufficient privilege>'),
    ],
    ids=['own-name-other-role', 'vacuum-full', 'idle-after-vacuum', 'walsender'],
)
def test_what_the_horizon_respects_is_counted(row: tuple[Any, ...]) -> None:
    assert _holders(row) == ['pid 99 (' + row[2] + ', ' + (row[6] or '?') + ')']
