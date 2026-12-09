"""Guard the stages hivemind gives its HAF context, from which HAF picks each iteration's stage.

An initial sync (no massive sync completed: hive_state's last_completed_block_num
still at its seed) stays in MASSIVE_WITHOUT_INDEXES up to the head and then goes
live, so it never builds the MASSIVE_WITH_INDEXES batch indexes; its finalization
rebuilds every index anyway. A catch-up keeps MASSIVE_WITHOUT_INDEXES beyond
MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS of the head and MASSIVE_WITH_INDEXES within it.
Sync's start chooses from hive_state, so a restart in the middle of an initial sync
gets the initial stages back; the finalization's completion marker gives the context
the catch-up's stages in its own transaction.

HAF picks, of the stages, the one with the largest minimal distance to the head the
context's distance reaches; _haf_stage does the same on the stages the SQL sets.
"""

import re
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from hive.conf import MASSIVE_SYNC_BATCH_BLOCKS, MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS
from hive.db.adapter import Db
from hive.db.db_state import DbState
from hive.db.schema import SEED_LAST_COMPLETED_BLOCK
from hive.indexer.hive_db.haf_functions import prepare_app_context
from hive.indexer.sync import SyncHiveDb

_STAGE = re.compile(r"hive\.stage\( '(\w+)', (\d+), (\d+)")


def _stages(sql: str) -> list[tuple[str, int, int]]:
    """The (name, minimal distance to the head, batch blocks) of the SQL's first stage array's massive stages, then live."""
    array = sql.split(']::hive.application_stages')[0]
    if not array.rstrip().endswith('hive.live_stage()'):
        raise AssertionError(f'the stages do not end with the live stage: {sql}')
    return [(name, int(distance), int(blocks)) for name, distance, blocks in _STAGE.findall(array)] + [('live', 0, 1)]


def _haf_stage(stages: list[tuple[str, int, int]], distance: int) -> str:
    return max((stage for stage in stages if stage[1] <= distance), key=lambda stage: stage[1])[0]


class _Db:
    """Records the statements; answers hive_state's last_completed_block_num and the stages' update."""

    def __init__(self, last_completed: int | None) -> None:
        self._last_completed = last_completed
        self.statements: list[str] = []

    def query_one(self, sql: str, **_: Any) -> Any:
        self.statements.append(sql)
        if 'last_completed_block_num FROM hivemind_app.hive_state' in sql:
            return self._last_completed
        if 'UPDATE hafd.contexts SET stages' in sql:
            return True
        if 'root_id = 0' in sql:
            return 0
        if 'app_context_exists' in sql:
            return False
        if 'to_regprocedure' in sql:
            return False
        raise AssertionError(f'unexpected query: {sql}')

    def query_no_return(self, sql: str, **_: Any) -> None:
        self.statements.append(sql)

    query = query_no_return

    def query_no_return_autocommit(self, sql: str) -> None:
        self.statements.append(sql)

    def close(self) -> None:
        pass

    def stage_updates(self) -> list[str]:
        return [sql for sql in self.statements if 'UPDATE hafd.contexts SET stages' in sql]


def _stages_at_sync_start(last_completed: int | None) -> list[tuple[str, int, int]]:
    """Start a new sync process on a database at `last_completed`; return the stages it gave the context."""
    db = _Db(last_completed)
    settings = {'massive_sync_batch_blocks': MASSIVE_SYNC_BATCH_BLOCKS, 'test_max_block': None}
    conf = MagicMock()
    conf.db.return_value = db
    conf.get.side_effect = lambda key: settings.get(key, 4)
    with (
        patch.object(DbState, '_initial_sync', None),
        patch.object(DbState, 'db', staticmethod(lambda: db)),
    ):
        SyncHiveDb(conf, enter_sync=True, upgrade_schema=False)._set_synchronization_stages()
    (update,) = db.stage_updates()
    return _stages(update)


@pytest.mark.parametrize('last_completed', [None, SEED_LAST_COMPLETED_BLOCK])
def test_an_initial_sync_stays_without_indexes_up_to_the_head(last_completed: int | None) -> None:
    stages = _stages_at_sync_start(last_completed)

    assert stages == [('MASSIVE_WITHOUT_INDEXES', 101, MASSIVE_SYNC_BATCH_BLOCKS), ('live', 0, 1)]
    for distance in (110_000_000, MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS, 20_000, 101):
        assert _haf_stage(stages, distance) == 'MASSIVE_WITHOUT_INDEXES', distance
    assert _haf_stage(stages, 100) == 'live'


def test_a_restart_in_the_middle_of_an_initial_sync_gets_the_initial_stages_back() -> None:
    # The context holds the catch-up stages (an older hivemind set them, or an upgrade's
    # migration rewrote them), and hive_state still says no massive sync has completed:
    # the new process reads that, not a flag of the process before.
    stages = _stages_at_sync_start(SEED_LAST_COMPLETED_BLOCK)

    assert stages == _stages_at_sync_start(None)
    assert 'MASSIVE_WITH_INDEXES' not in {name for name, _, _ in stages}


@pytest.mark.parametrize('last_completed', [SEED_LAST_COMPLETED_BLOCK + 1, 110_351_000])
def test_a_catch_up_beyond_the_threshold_drops_the_indexes_then_switches_near_the_head(last_completed: int) -> None:
    stages = _stages_at_sync_start(last_completed)

    assert _haf_stage(stages, MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS + 500_000) == 'MASSIVE_WITHOUT_INDEXES'
    assert _haf_stage(stages, MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS) == 'MASSIVE_WITHOUT_INDEXES'
    assert _haf_stage(stages, MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS - 1) == 'MASSIVE_WITH_INDEXES'
    assert _haf_stage(stages, 100) == 'live'


def test_a_catch_up_within_the_threshold_keeps_the_indexes() -> None:
    stages = _stages_at_sync_start(110_351_000)

    for distance in (MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS - 1, 500_000, 101):
        assert _haf_stage(stages, distance) == 'MASSIVE_WITH_INDEXES', distance
    assert stages == [
        ('MASSIVE_WITHOUT_INDEXES', MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS, MASSIVE_SYNC_BATCH_BLOCKS),
        ('MASSIVE_WITH_INDEXES', 101, 1000),
        ('live', 0, 1),
    ]


def test_a_new_context_gets_the_initial_stages() -> None:
    db = _Db(last_completed=None)

    prepare_app_context(cast(Db, db), 2500)

    (create,) = (sql for sql in db.statements if 'hive.app_create_context' in sql)
    assert _stages(create) == [('MASSIVE_WITHOUT_INDEXES', 101, 2500), ('live', 0, 1)]


def test_the_completion_marker_gives_the_context_the_catch_up_stages_in_its_transaction() -> None:
    marker_db = _Db(last_completed=SEED_LAST_COMPLETED_BLOCK)
    db = MagicMock()
    db.clone.return_value = marker_db

    with patch.multiple(DbState, massive_sync_batch_blocks=2500, _initial_sync=True):
        DbState._finalize_completion_marker(db, True, 0, 5_000_024)
        assert not DbState.is_initial_sync(), 'a later catch-up in the same process takes the initial sync path'

    statements = marker_db.statements
    (update,) = marker_db.stage_updates()
    assert _stages(update) == [
        ('MASSIVE_WITHOUT_INDEXES', MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS, 2500),
        ('MASSIVE_WITH_INDEXES', 101, 1000),
        ('live', 0, 1),
    ]
    marker = next(i for i, sql in enumerate(statements) if 'update_last_completed_block(5000024)' in sql)
    assert statements.index('START TRANSACTION') < statements.index(update) < marker < statements.index('COMMIT')
