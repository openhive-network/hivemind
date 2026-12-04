"""The prefetch of the next massive batch's operations: which range it loads, and when a batch may use it."""

import logging
import threading
from typing import Any
from unittest.mock import MagicMock

import psycopg2
import pytest

from hive.indexer.blocks import Blocks
from hive.indexer.db_adapter_holder import DbLiveContextHolder
from hive.indexer.ops_prefetch import OpsPrefetch, join_operation_stage, prefetch_ops
from hive.indexer.sync import SyncHiveDb

_PREFETCH = 'SELECT * FROM hivemind_app.prefetch_ops_staging_with_source('
_WORK_MEM = '256MB'
_SERVER_WORK_MEM = '64MB'


def _db(
    loaded_last: int | None,
    statements: list[str],
    release: threading.Event | None = None,
    error: Exception | None = None,
) -> MagicMock:
    """A connection whose prefetch loads up to `loaded_last` (after `release` is set when given) or raises `error`.

    Its work_mem is the server's until a transaction-local set_config raises it.
    """
    db = MagicMock()
    work_mem = [_SERVER_WORK_MEM]

    def query_no_return(sql: str, **kwargs: Any) -> None:
        statements.append(sql)
        if 'set_config' in sql:
            work_mem[0] = kwargs['work_mem']
        elif sql in ('COMMIT', 'ROLLBACK'):
            work_mem[0] = _SERVER_WORK_MEM

    def query_one(sql: str) -> Any:
        statements.append(sql)
        return work_mem[0]

    def query_all(sql: str) -> list[tuple[Any, ...]]:
        statements.append(sql)
        if error is not None:
            raise error
        if release is not None:
            assert release.wait(5)
        if loaded_last is None:
            return [(None, None, None, None, None, None)]
        return [(loaded_last, 'operations', 'no_stage', None, 59, 0.25)]

    db.query_no_return.side_effect = query_no_return
    db.query_one.side_effect = query_one
    db.query_all.side_effect = query_all
    return db


def _prefetch(db: MagicMock, statements: list[str], work_mem: str = _WORK_MEM) -> OpsPrefetch:
    """An OpsPrefetch on `db`, with the statements of its construction left out of `statements`."""
    prefetch = OpsPrefetch(db, work_mem)
    statements.clear()
    db.reset_mock(return_value=False, side_effect=False)
    return prefetch


def test_a_batch_uses_the_prefetch_that_covers_it() -> None:
    statements: list[str] = []
    prefetch = _prefetch(_db(2000, statements), statements)

    prefetch.start(1001, 2000)

    assert prefetch.take(1001, 2000) is not None
    assert statements[0] == 'START TRANSACTION'
    assert statements[2:] == [f'{_PREFETCH}1001, 2000)', 'COMMIT']
    prefetch.close()


def test_the_prefetch_raises_work_mem_inside_its_own_transaction() -> None:
    statements: list[str] = []
    db = _db(2000, statements)
    prefetch = _prefetch(db, statements)
    prefetch.start(1001, 2000)
    prefetch.take(1001, 2000)

    raised = [c for c in db.query_no_return.call_args_list if 'work_mem' in c.args[0]]
    assert len(raised) == 1
    # set_config's is_local argument: the floor ends with the prefetch's transaction
    assert "'work_mem'" in raised[0].args[0] and 'TRUE' in raised[0].args[0]
    assert raised[0].kwargs == {'work_mem': _WORK_MEM}
    assert db.query_no_return.call_args_list.index(raised[0]) == 1
    prefetch.close()


def test_a_work_mem_of_0_keeps_the_server_value() -> None:
    statements: list[str] = []
    prefetch = _prefetch(_db(2000, statements), statements, '0')
    prefetch.start(1001, 2000)
    prefetch.take(1001, 2000)

    assert statements == ['START TRANSACTION', f'{_PREFETCH}1001, 2000)', 'COMMIT']
    prefetch.close()


@pytest.mark.parametrize(('work_mem', 'effective'), [(_WORK_MEM, _WORK_MEM), ('0', _SERVER_WORK_MEM)])
def test_the_work_mem_the_loads_run_with_is_logged_once_when_the_prefetch_starts(
    work_mem: str, effective: str, caplog: pytest.LogCaptureFixture
) -> None:
    statements: list[str] = []
    with caplog.at_level(logging.INFO, logger='hive.indexer.ops_prefetch'):
        prefetch = OpsPrefetch(_db(2000, statements), work_mem)
        prefetch.start(1001, 2000)
        prefetch.take(1001, 2000)
        prefetch.start(2001, 3000)
        prefetch.take(2001, 3000)

    logged = [r.getMessage() for r in caplog.records if 'work_mem' in r.getMessage()]
    assert logged == [f'Operations prefetch runs with work_mem {effective} (server {_SERVER_WORK_MEM})']
    # read in a transaction of its own, which leaves nothing behind
    assert statements[0] == 'START TRANSACTION'
    assert statements.index('ROLLBACK') < statements.index(f'{_PREFETCH}1001, 2000)')
    prefetch.close()


def test_a_shorter_range_from_the_same_block_is_served_from_the_prefetch() -> None:
    prefetch = OpsPrefetch(_db(11000, []), _WORK_MEM)
    prefetch.start(1001, 11000)

    assert prefetch.take(1001, 2000) is not None
    prefetch.close()


@pytest.mark.parametrize(
    ('loaded_last', 'batch'),
    [
        (None, (1001, 2000)),  # HAF had no consistent block of the range yet
        (1500, (1001, 2000)),  # it had only part of it
        (2000, (1002, 2000)),  # HAF handed out a range from another block
    ],
)
def test_a_batch_the_prefetch_does_not_cover_is_loaded_from_haf(
    loaded_last: int | None, batch: tuple[int, int]
) -> None:
    prefetch = OpsPrefetch(_db(loaded_last, []), _WORK_MEM)
    prefetch.start(1001, 2000)

    assert prefetch.take(*batch) is None
    prefetch.close()


def test_take_waits_for_the_load_in_flight() -> None:
    release = threading.Event()
    prefetch = OpsPrefetch(_db(2000, [], release), _WORK_MEM)
    prefetch.start(1001, 2000)
    taken: list[float | None] = []
    taker = threading.Thread(target=lambda: taken.append(prefetch.take(1001, 2000)))

    taker.start()
    taker.join(0.2)
    assert taker.is_alive()
    release.set()
    taker.join(5)

    assert taken and taken[0] is not None
    prefetch.close()


def test_without_a_prefetch_a_batch_is_loaded_from_haf() -> None:
    prefetch = OpsPrefetch(_db(2000, []), _WORK_MEM)

    assert prefetch.take(1001, 2000) is None
    prefetch.close()


def test_a_second_prefetch_before_the_first_is_taken_is_refused() -> None:
    prefetch = OpsPrefetch(_db(2000, []), _WORK_MEM)
    prefetch.start(1001, 2000)

    with pytest.raises(RuntimeError):
        prefetch.start(2001, 3000)
    prefetch.close()


def test_a_failed_prefetch_is_rolled_back_and_raised_to_the_batch() -> None:
    statements: list[str] = []
    db = _db(2000, statements, error=psycopg2.OperationalError('server closed the connection'))
    prefetch = _prefetch(db, statements)
    prefetch.start(1001, 2000)

    with pytest.raises(psycopg2.OperationalError):
        prefetch.take(1001, 2000)
    assert [s for s in statements if 'work_mem' not in s] == [
        'START TRANSACTION',
        f'{_PREFETCH}1001, 2000)',
        'ROLLBACK',
    ]
    prefetch.close()


def test_close_discards_the_load_in_flight_and_closes_the_connection() -> None:
    statements: list[str] = []
    db = _db(2000, statements, error=psycopg2.OperationalError('server closed the connection'))
    prefetch = _prefetch(db, statements)
    prefetch.start(1001, 2000)

    prefetch.close()

    db.close.assert_called_once()


def _sync(max_batch: int | None = None, last_block_to_process: int | None = None) -> SyncHiveDb:
    sync = SyncHiveDb.__new__(SyncHiveDb)
    sync._max_batch = max_batch
    sync._massive_batch_blocks = 10_000
    sync._last_block_to_process = last_block_to_process
    return sync


@pytest.mark.parametrize(
    ('sync', 'stage', 'expected'),
    [
        (_sync(), 'MASSIVE_WITHOUT_INDEXES', (20_001, 30_000)),
        (_sync(), 'MASSIVE_WITH_INDEXES', (20_001, 21_000)),
        (_sync(max_batch=500), 'MASSIVE_WITHOUT_INDEXES', (20_001, 20_500)),
        (_sync(last_block_to_process=25_000), 'MASSIVE_WITHOUT_INDEXES', (20_001, 25_000)),
        (_sync(last_block_to_process=20_000), 'MASSIVE_WITHOUT_INDEXES', None),
    ],
)
def test_the_prefetched_range_is_the_one_haf_hands_out_next(
    sync: SyncHiveDb, stage: str, expected: tuple[int, int] | None
) -> None:
    assert sync._expected_next_range(20_000, stage) == expected


def test_each_load_logs_its_source_and_the_prefetch_sums_them_up_at_its_close(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows = iter(
        [
            (2000, 'stage', None, 'chunks 1..10000, 500000 rows', 40000, 1.0),
            (3000, 'operations', 'chunk_not_loaded', 'chunk 1..10000; none staged, consistent block 9000', 41000, 0.25),
            (3500, 'operations', 'past_head', 'chunk 1..10000; none staged, consistent block 3500', 20000, 0.1),
            (None, None, None, None, None, None),
        ]
    )
    db = _db(0, [])
    db.query_all.side_effect = lambda sql: [next(rows)]

    with caplog.at_level(logging.INFO, logger='hive.indexer.ops_prefetch'):
        prefetch = OpsPrefetch(db, _WORK_MEM)
        for first, last in [(1001, 2000), (2001, 3000), (3001, 4000), (4001, 5000)]:
            prefetch.start(first, last)
            prefetch.take(first, last)
        prefetch.close()

    logged = [r.getMessage() for r in caplog.records if r.getMessage().startswith('[PREFETCH-SOURCE]')]
    assert logged == [
        '[PREFETCH-SOURCE] blocks=1001-2000 loaded=1000 source=stage reason=- rows=40000 insert=1.000s'
        ' per_block=1.000ms detail=chunks 1..10000, 500000 rows',
        '[PREFETCH-SOURCE] blocks=2001-3000 loaded=1000 source=operations reason=chunk_not_loaded rows=41000'
        ' insert=0.250s per_block=0.250ms detail=chunk 1..10000; none staged, consistent block 9000',
        '[PREFETCH-SOURCE] blocks=3001-4000 loaded=500 source=operations reason=past_head rows=20000'
        ' insert=0.100s per_block=0.200ms detail=chunk 1..10000; none staged, consistent block 3500',
        '[PREFETCH-SOURCE] blocks=4001-5000 loaded=0 source=- reason=- rows=0 insert=0.000s per_block=0.000ms detail=-',
        # the load that found no block counts for no source
        '[PREFETCH-SOURCE] summary loads=3 operations=2/3 blocks=1500 per_block=0.233ms'
        ' stage=1/3 blocks=1000 per_block=1.000ms reasons=chunk_not_loaded:1,past_head:1',
    ]


def test_prefetch_ops_returns_and_logs_the_source_of_its_load(caplog: pytest.LogCaptureFixture) -> None:
    db = MagicMock()
    db.query_all.return_value = [(4510000, 'operations', 'chunk_released', 'chunk 4500001..4510000', 7, 0.5)]

    with caplog.at_level(logging.INFO, logger='hive.indexer.ops_prefetch'):
        loaded = prefetch_ops(db, 4500001, 4510000)

    assert loaded.loaded_last == 4510000
    assert loaded.blocks == 10000
    db.query_all.assert_called_once_with(f'{_PREFETCH}4500001, 4510000)')
    assert [r.getMessage() for r in caplog.records] == [
        '[PREFETCH-SOURCE] blocks=4500001-4510000 loaded=10000 source=operations reason=chunk_released rows=7'
        ' insert=0.500s per_block=0.050ms detail=chunk 4500001..4510000'
    ]


@pytest.mark.parametrize('has_stage', [True, False])
def test_join_operation_stage_reports_whether_haf_has_the_stage(has_stage: bool) -> None:
    db = MagicMock()
    db.query_one.return_value = has_stage

    assert join_operation_stage(db, 4_500_001) is has_stage
    db.query_one.assert_called_once_with('SELECT hivemind_app.join_operation_stage(4500001)')


def test_massive_sync_joins_the_operation_stage_on_its_own_connection_before_the_first_prefetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    prefetch_db = MagicMock()

    def query_one(sql: str) -> bool:
        events.append(f'main: {sql}')
        return True

    def clone(name: str) -> MagicMock:
        events.append(f'clone {name}')
        return prefetch_db

    main_db = MagicMock()
    main_db.query_one.side_effect = query_one
    main_db.clone.side_effect = clone
    monkeypatch.setattr(DbLiveContextHolder, 'is_live_context', classmethod(lambda cls: False))
    monkeypatch.setattr(Blocks, 'set_stage_b_handoff', classmethod(lambda cls, db, tables: None))
    sync = _sync()
    sync._db = main_db
    sync._conf = MagicMock()
    sync._conf.get.return_value = _WORK_MEM
    sync._ops_prefetch = None
    sync._massive_consume_blocks_thread_pool = MagicMock()

    sync._process_massive_blocks(4_500_001, 4_510_000, 'MASSIVE_WITHOUT_INDEXES')
    sync._process_massive_blocks(4_510_001, 4_520_000, 'MASSIVE_WITHOUT_INDEXES')

    assert events == ['main: SELECT hivemind_app.join_operation_stage(4500001)', 'clone OpsPrefetch']
    assert not any('join_operation_stage' in str(c) for c in prefetch_db.method_calls)
    assert sync._ops_prefetch is not None
    sync._ops_prefetch.close()
