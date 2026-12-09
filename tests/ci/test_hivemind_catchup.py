import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
AIDEV = ROOT / '.aidev'


def _load_catchup() -> ModuleType:
    sys.path.insert(0, str(AIDEV))
    try:
        spec = importlib.util.spec_from_file_location('hivemind_catchup', AIDEV / 'hivemind_catchup.py')
        if spec is None or spec.loader is None:
            raise ImportError('cannot load hivemind_catchup.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(AIDEV))


catchup = _load_catchup()

_SYNC_LOG = '''\
INFO - hive.indexer.sync:217 - Switched to `MASSIVE_WITHOUT_INDEXES` mode | block: 4979000 | processing time: 1s
INFO - hive.indexer.blocks:862 - [PHASE-SUMMARY] blocks=4979001-4980000 total=1.000s load=0.1s
INFO - hive.indexer.sync:217 - Switched to `MASSIVE_WITH_INDEXES` mode | block: 4980000 | processing time: 2s
INFO - hive.indexer.blocks:862 - [PHASE-SUMMARY] blocks=4980001-4981000 total=1.000s rshares_incr=0.1s
INFO - hive.indexer.blocks:862 - [PHASE-SUMMARY] blocks=4981001-4982000 total=1.000s rshares_incr=0.1s
INFO - hive.indexer.sync:217 - Switched to `live` mode | block: 4999923 | processing time: 30s
INFO - hive.indexer.blocks:862 - [PHASE-SUMMARY] blocks=4999924-4999924 total=0.100s
'''


def test_only_the_batches_logged_in_the_massive_with_indexes_stage_count() -> None:
    assert catchup.massive_with_indexes_batches(_SYNC_LOG) == [(4980001, 4981000), (4981001, 4982000)]


def test_a_sync_that_never_switched_to_massive_with_indexes_has_no_such_batch() -> None:
    initial = '\n'.join(line for line in _SYNC_LOG.splitlines() if 'MASSIVE_WITH_INDEXES' not in line)

    assert catchup.massive_with_indexes_batches(initial) == []


def _post(**changed: str) -> list[str]:
    values = dict.fromkeys(catchup.COMPARED, '0')
    values.update(changed)
    return [values[column] for column in catchup.COMPARED]


def test_differences_name_each_differing_column_and_each_post_one_side_lacks() -> None:
    reference = {
        'alice/a/0': _post(vote_rshares='10', children='2'),
        'bob/b/0': _post(),
        'carol/c/0': _post(),
    }
    catch_up = {
        'alice/a/0': _post(vote_rshares='7', children='2'),
        'bob/b/0': _post(),
        'dave/d/0': _post(),
    }

    assert catchup.differences(reference, catch_up) == [
        'alice/a/0: vote_rshares 10 != 7',
        'carol/c/0: only in the direct sync',
        'dave/d/0: only in the catch-up',
    ]


class _FakeSync:
    """A `hive sync` that completes its --test-max-block at once, counting the syncs running together."""

    running = 0
    peak = 0
    commands: list[list[str]] = []
    completed: dict[str, int] = {}

    def __init__(self, args: list[str], **_: object) -> None:
        _FakeSync.running += 1
        _FakeSync.peak = max(_FakeSync.peak, _FakeSync.running)
        _FakeSync.commands.append(args)
        options = dict(arg.split('=', 1) for arg in args if arg.startswith('--') and '=' in arg)
        self._url = options['--database-url']
        self._max_block = int(options['--test-max-block'])
        self._done = False

    def wait(self) -> int:
        if not self._done:
            self._done = True
            _FakeSync.running -= 1
            _FakeSync.completed[self._url] = self._max_block
        return 0

    def poll(self) -> int | None:
        return 0 if self._done else None


def test_the_syncs_run_one_at_a_time_with_bounded_pools(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_FakeSync, 'commands', [])
    monkeypatch.setattr(_FakeSync, 'completed', {})
    monkeypatch.setattr(catchup.subprocess, 'Popen', _FakeSync)
    monkeypatch.setattr(catchup, '_psql', lambda url, sql: str(_FakeSync.completed[url]))
    for step in ('_reinstall_hivemind', '_end_analyzed_stage_range', '_check_catch_up_log'):
        monkeypatch.setattr(catchup, step, lambda *args: None)
    monkeypatch.setattr(catchup, '_compare', lambda *args: None)
    reference = SimpleNamespace(url='postgresql://hivemind@fixture/run_reference')
    catch_up = SimpleNamespace(url='postgresql://hivemind@fixture/run_catch_up')

    catchup._run(str(tmp_path), reference, catch_up)

    assert _FakeSync.peak == 1
    assert [
        (next(a for a in args if a.startswith('--database-url=')), next(a for a in args if a.startswith('--test-max')))
        for args in _FakeSync.commands
    ] == [
        (f'--database-url={reference.url}', f'--test-max-block={catchup.CATCH_UP_END}'),
        (f'--database-url={catch_up.url}', f'--test-max-block={catchup.CATCH_UP_START}'),
        (f'--database-url={catch_up.url}', f'--test-max-block={catchup.CATCH_UP_END}'),
    ]
    for args in _FakeSync.commands:
        assert set(catchup.SYNC_POOL_FLAGS) <= set(args)
