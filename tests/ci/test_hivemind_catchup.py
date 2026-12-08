import importlib.util
import sys
from pathlib import Path
from types import ModuleType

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
