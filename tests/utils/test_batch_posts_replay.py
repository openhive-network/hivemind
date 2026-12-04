"""A massive batch's posts phase: applied once, and reused by a replay of the batch once it has committed."""

from typing import Any
from unittest.mock import MagicMock

import psycopg2.errors
import pytest

from hive.indexer.blocks import Blocks
from hive.indexer.community import Community
from hive.indexer.posts import PostPartitions

_FIRST_BLOCK = 4500001
_PROCESS = 'process_posts_from_staging('
_SAVE = f'SELECT hivemind_app.save_batch_post_results({_FIRST_BLOCK})'
_RESTORE = f'SELECT * FROM hivemind_app.restore_batch_post_results({_FIRST_BLOCK})'


def _run(markers: dict[str, bool] | None) -> tuple[list[str], tuple[list[Any], bool]]:
    """The statements the posts phase sends, and what it returns, with _batch_queue holding `markers`."""
    statements: list[str] = []
    db = MagicMock()
    db.query_no_return.side_effect = statements.append
    rows = [MagicMock(name='row')]

    def query_all(sql: str) -> list[Any]:
        statements.append(sql)
        if '_batch_queue' in sql:
            assert sql.endswith(f'WHERE first_block = {_FIRST_BLOCK}'), 'the markers are read from the batch\'s own row'
            return [] if markers is None else [MagicMock(_mapping={'posts_prepared': False, **markers})]
        return rows

    db.query_all.side_effect = query_all
    result = Blocks._process_batch_posts(db, _FIRST_BLOCK)
    assert result[0] is rows
    return statements, result


@pytest.mark.parametrize('markers', [None, {'posts_applied': False, 'post_data_applied': False}])
def test_a_first_run_applies_the_posts_and_saves_their_results_in_the_same_transaction(
    markers: dict[str, bool] | None,
) -> None:
    statements, (_, post_data_applied) = _run(markers)

    assert statements[0] == 'START TRANSACTION'
    assert _PROCESS in statements[2]
    assert statements[3:] == [_SAVE, 'COMMIT']
    assert not any(_RESTORE in s for s in statements)
    assert post_data_applied is False


@pytest.mark.parametrize('post_data_applied', [False, True])
def test_a_replay_after_the_posts_phase_committed_reuses_its_results(post_data_applied: bool) -> None:
    statements, (_, reported) = _run({'posts_applied': True, 'post_data_applied': post_data_applied})

    assert statements[0] == 'START TRANSACTION'
    assert statements[2:] == [_RESTORE, 'COMMIT']
    assert not any(_PROCESS in s or _SAVE in s for s in statements)
    assert reported is post_data_applied


_START_BLOCK = 37500000
_STAGE = f'SELECT hivemind_app.stage_posts_partitions({_FIRST_BLOCK})'
_PREPARE = f'SELECT hivemind_app.prepare_posts_partitions({_START_BLOCK}, {_FIRST_BLOCK})'
_DRAW = f'SELECT hivemind_app.draw_posts_partitions_ids({{workers}}, {_FIRST_BLOCK})'
_FINISH = f'SELECT hivemind_app.finish_posts_partitions({_START_BLOCK}, {_FIRST_BLOCK})'
_COMMENT_OPS = 5  # what finish_posts_partitions returns


def _results(first: int, last: int) -> str:
    return f'SELECT * FROM hivemind_app.post_staging_results({first}, {last})'


def _apply(part: int) -> str:
    return f'SELECT hivemind_app.apply_posts_partition({_FIRST_BLOCK}, {part})'


def _resolve(part: int, parts: int) -> str:
    return f'SELECT hivemind_app.resolve_post_keys_partition({_FIRST_BLOCK}, {part}, {parts})'


class _Conn:
    """A post worker connection recording its statements into a shared log; raises a deadlock once for each of `fail`."""

    def __init__(self, name: str, log: list[tuple[str, str]], fail: set[str]) -> None:
        self.name = name
        self._log = log
        self._fail = fail

    def query_no_return(self, sql: str, **kwargs: Any) -> None:
        self._log.append((self.name, sql))

    def query_all_raw(self, sql: str) -> list[tuple[int]]:
        self._log.append((self.name, sql))
        if sql in self._fail:
            self._fail.discard(sql)
            raise psycopg2.errors.DeadlockDetected('deadlock detected')
        return [(1,)]

    def query_all(self, sql: str) -> list[tuple[str, str]]:
        """One row naming the connection and the statement that read it."""
        self._log.append((self.name, sql))
        return [(self.name, sql)]


@pytest.fixture
def partitions(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Installs `workers` recording post worker connections; returns the function installing them and the log."""
    log: list[tuple[str, str]] = []
    monkeypatch.setattr(Blocks, '_kill_point', None)
    monkeypatch.setattr(Blocks, '_deadlocks', {'A': 0, 'B': 0})
    monkeypatch.setattr(Community, 'start_block', _START_BLOCK)
    monkeypatch.setattr('hive.indexer.blocks.sleep', lambda _: None)

    def install(workers: int, fail: set[str] | None = None) -> list[tuple[str, str]]:
        dbs = [_Conn(f'part{i}', log, set() if fail is None else fail) for i in range(workers)]
        monkeypatch.setattr(Blocks, '_post_workers', workers)
        monkeypatch.setattr(PostPartitions, 'db', dbs[0])
        monkeypatch.setattr(PostPartitions, '_worker_dbs', dbs[1:])
        return log

    return install


def _stage_a_db(
    log: list[tuple[str, str]], parts: int, prepared: bool = False, comment_ops: int = _COMMENT_OPS
) -> MagicMock:
    """Stage A's connection, whose prepare_posts_partitions returns `parts` and finish_posts_partitions `comment_ops`.

    `prepared`: the batch's _batch_queue row says an earlier run prepared it in partitions.
    """
    db = MagicMock()
    db.query_no_return.side_effect = lambda sql: log.append(('stage_a', sql))

    def query_one(sql: str) -> int:
        log.append(('stage_a', sql))
        return comment_ops if sql == _FINISH else parts

    def query_all(sql: str) -> list[Any]:
        log.append(('stage_a', sql))
        assert '_batch_queue' in sql, f'Stage A\'s connection reads no result rows: {sql}'
        return [MagicMock(_mapping={'posts_applied': False, 'post_data_applied': False, 'posts_prepared': prepared})]

    def query_all_raw(sql: str) -> list[tuple[None]]:
        log.append(('stage_a', sql))
        return [(None,)]

    db.query_one.side_effect = query_one
    db.query_all.side_effect = query_all
    db.query_all_raw.side_effect = query_all_raw
    return db


def _process_in_partitions(db: MagicMock) -> tuple[list[Any], bool]:
    """The posts phase's result rows, which the recording post worker connections return as tuples, and its flag."""
    rows, post_data_applied = Blocks._process_batch_posts(db, _FIRST_BLOCK)
    return list(rows), post_data_applied


def _ran(log: list[tuple[str, str]], conn: str) -> list[str]:
    return [sql for name, sql in log if name == conn]


def test_with_several_post_workers_the_lookups_and_the_partitions_run_between_the_serial_steps(
    partitions: Any,
) -> None:
    log = partitions(3)
    db = _stage_a_db(log, 3)
    # 5 comment ops in shares of 2, one per connection in order
    fetched = [_results(1, 2), _results(3, 4), _results(5, 5)]

    assert _process_in_partitions(db) == (
        [(f'part{part}', sql) for part, sql in enumerate(fetched)],
        False,
    )

    stage_a = _ran(log, 'stage_a')
    assert stage_a[0] == 'START TRANSACTION'
    assert stage_a[2:4] == [_STAGE, 'COMMIT'], 'the staged comment ops commit before any lookup'
    assert stage_a[4:7] == ['START TRANSACTION', _DRAW.format(workers=3), 'COMMIT'], (
        'the ids are drawn in a transaction of their own, beside the lookups'
    )
    assert stage_a[7:10] == ['START TRANSACTION', _PREPARE, 'COMMIT'], 'the prepared batch commits before any partition'
    assert stage_a[10:] == ['START TRANSACTION', _FINISH, _SAVE, 'COMMIT']
    assert log.index(('stage_a', _STAGE)) < log.index(('stage_a', _DRAW.format(workers=3)))
    assert log.index(('stage_a', _DRAW.format(workers=3))) < log.index(('stage_a', _PREPARE)), (
        'the prepare reads the drawn ids'
    )
    assert not any(_PROCESS in sql for sql in stage_a), 'process_posts_from_staging is the one-worker path'
    for part in range(3):
        assert _ran(log, f'part{part}') == [
            'START TRANSACTION',
            _resolve(part, 3),
            'COMMIT',
            'START TRANSACTION',
            _apply(part),
            'COMMIT',
            fetched[part],
        ]
        assert log.index(('stage_a', _STAGE)) < log.index((f'part{part}', _resolve(part, 3)))
        assert log.index((f'part{part}', _resolve(part, 3))) < log.index(('stage_a', _PREPARE)), (
            'the prepare reads every share of the lookups'
        )
        assert log.index((f'part{part}', 'COMMIT')) < log.index(('stage_a', _FINISH)), 'the last step reads them all'
        assert log.index((f'part{part}', fetched[part])) > len(log) - 1 - log[::-1].index(('stage_a', 'COMMIT')), (
            'the result rows are read once the last step has committed'
        )


def test_a_replay_with_fewer_workers_than_prepared_partitions_applies_them_all_in_rounds(partitions: Any) -> None:
    log = partitions(2)
    db = _stage_a_db(log, 5)  # prepared with 5 workers before the restart

    Blocks._process_batch_posts(db, _FIRST_BLOCK)

    assert [sql for sql in _ran(log, 'part0') if 'apply' in sql] == [_apply(0), _apply(2), _apply(4)]
    assert [sql for sql in _ran(log, 'part1') if 'apply' in sql] == [_apply(1), _apply(3)]
    assert log.index(('part0', _apply(2))) > log.index(('part1', _apply(1))), 'a round starts once the last one ended'
    assert log.index(('part0', _apply(4))) > log.index(('part1', _apply(3)))


def test_a_deadlocked_partition_runs_every_partition_again_counted_for_stage_a(partitions: Any) -> None:
    log = partitions(2, fail={_apply(1)})
    db = _stage_a_db(log, 2)

    assert _process_in_partitions(db) == (
        [('part0', _results(1, 3)), ('part1', _results(4, 5))],
        False,
    )

    # apply_posts_partition returns at once for a partition whose commit it recorded
    assert [sql for sql in _ran(log, 'part0') if 'apply' in sql] == [_apply(0), _apply(0)]
    assert [sql for sql in _ran(log, 'part1') if 'apply' in sql] == [_apply(1), _apply(1)]
    assert Blocks._deadlocks == {'A': 1, 'B': 0}


@pytest.mark.parametrize(
    ('point', 'applied', 'prepared'),
    [
        ('post_keys_resolved', [], False),
        ('posts_prepared', [], True),
        ('posts_partitioned', [_apply(0), _apply(1)], True),
    ],
)
def test_the_posts_kill_points_exit_between_the_commits_of_the_partitions(
    monkeypatch: pytest.MonkeyPatch, partitions: Any, point: str, applied: list[str], prepared: bool
) -> None:
    class _Exited(Exception):
        pass

    def exit_(code: int) -> None:
        raise _Exited(code)

    log = partitions(2)
    monkeypatch.setattr(Blocks, '_kill_point', (point, _FIRST_BLOCK))
    monkeypatch.setattr('hive.indexer.blocks.os._exit', exit_)
    db = _stage_a_db(log, 2)

    with pytest.raises(_Exited):
        Blocks._process_batch_posts(db, _FIRST_BLOCK)

    assert sorted(sql for _, sql in log if 'apply' in sql) == applied
    assert sorted(sql for _, sql in log if 'resolve_post_keys' in sql) == [_resolve(0, 2), _resolve(1, 2)]
    assert _FINISH not in _ran(log, 'stage_a')
    assert not any('post_staging_results' in sql for _, sql in log)
    assert _DRAW.format(workers=2) in _ran(log, 'stage_a'), 'the ids are drawn beside the lookups'
    assert (_PREPARE in _ran(log, 'stage_a')) is prepared
    assert _ran(log, 'stage_a')[-1] == 'COMMIT', 'the last serial step committed'


def test_a_batch_prepared_in_partitions_is_finished_in_them_after_a_restart_with_one_post_worker(
    partitions: Any,
) -> None:
    log = partitions(1)
    db = _stage_a_db(log, 3, prepared=True)  # prepared with 3 workers before the restart

    assert _process_in_partitions(db) == ([('part0', _results(1, _COMMENT_OPS))], False)

    stage_a = _ran(log, 'stage_a')
    assert stage_a[2] == _STAGE
    assert stage_a[5] == _DRAW.format(workers=1), 'draw_posts_partitions_ids keeps the partitions it saved'
    assert stage_a[8] == _PREPARE
    assert not any(_PROCESS in sql for sql in stage_a), 'process_posts_from_staging would reserve other post ids'
    assert [sql for sql in _ran(log, 'part0') if 'resolve_post_keys' in sql] == [_resolve(0, 1)]
    assert [sql for sql in _ran(log, 'part0') if 'apply' in sql] == [_apply(0), _apply(1), _apply(2)]
    assert stage_a[-3:] == [_FINISH, _SAVE, 'COMMIT']


def test_a_batch_without_comment_ops_reads_no_result_rows(partitions: Any) -> None:
    log = partitions(2)
    db = _stage_a_db(log, 2, comment_ops=0)

    assert _process_in_partitions(db) == ([], False)
    assert not any('post_staging_results' in sql for _, sql in log)
