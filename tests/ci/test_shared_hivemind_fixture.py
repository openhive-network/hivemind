import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
AIDEV = ROOT / '.aidev'
FIXTURE_PY = AIDEV / 'shared-hivemind' / 'shared_fixture.py'
PATCHLEVEL = 'hive/db/sql_scripts/upgrade/update_db_patchlevel.sql'
SKIP = 77
REV_A = 'a' * 40
REV_B = '0123456789abcdef0123456789abcdef01234567'
HAF = '2ae98b8225165ce9eebb4f1858b81e50c5a705b3'
RECIPE_A = '1' * 64
RECIPE_B = '2' * 64
UPGRADE_SCRIPTS = (
    'upgrade/upgrade_table_schema.sql',
    'upgrade/upgrade_runtime_migration.sql',
    'postgres_handle_view_changes.sql',
)
RT_COMMIT = '1d66314fc8ecd879618a3f220a80cd4671badd80'
HAFAH_COMMIT = '4eee96d7109cd8d72e7f661c122a5610ac5c2078'


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f'cannot load {path}')
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


fixture = _load('shared_fixture', FIXTURE_PY)


def _patchlevel(*revisions: str) -> str:
    values = ',\n'.join(f" (now(), '{rev}') -- merge request" for rev in revisions)
    return f'insert into hivemind_app.hive_db_patch_level (patch_date, patched_to_revision)\nselect * from (values\n{values}\n) ds;\n'


def test_revision_of_the_tree_is_what_ci_greps() -> None:
    ci = subprocess.run(
        ['bash', '-c', f"grep -oP \"'\\K[a-f0-9]{{40}}(?=')\" {ROOT / PATCHLEVEL} | tail -1"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    assert re.fullmatch(r'[0-9a-f]{40}', ci)
    assert fixture.revision((ROOT / PATCHLEVEL).read_text()) == ci


def test_revision_is_the_last_quoted_hash() -> None:
    assert fixture.revision(_patchlevel(REV_A, REV_B)) == REV_B


@pytest.mark.parametrize(
    'text',
    ['', "values (now(), 'abc123')", f'values (now(), {REV_A})', f"values (now(), '{REV_A.upper()}')", f"'{REV_A}0'"],
)
def test_revision_is_none_without_a_quoted_40_hex_hash(text: str) -> None:
    assert fixture.revision(text) is None


def test_revision_cli_reads_stdin_and_refuses_a_file_without_one(tmp_path: Path) -> None:
    ok = subprocess.run(
        [sys.executable, str(FIXTURE_PY), 'revision', '-'], input=_patchlevel(REV_B), capture_output=True, text=True
    )
    empty = tmp_path / 'empty.sql'
    empty.write_text('select 1;\n')
    missing = subprocess.run([sys.executable, str(FIXTURE_PY), 'revision', str(empty)], capture_output=True, text=True)

    assert (ok.returncode, ok.stdout.strip()) == (0, REV_B)
    assert missing.returncode == 1
    assert missing.stdout == ''


def _template(rev: str, recipe: str) -> Any:
    return fixture.Template(rev, recipe, f'hivemind_{rev}_{recipe[:12]}')


def test_select_template_prefers_the_exact_recipe_over_a_newer_one() -> None:
    templates = [_template(REV_B, RECIPE_B), _template(REV_B, RECIPE_A), _template(REV_A, RECIPE_A)]

    assert fixture.select_template(templates, REV_B, RECIPE_A) == _template(REV_B, RECIPE_A)
    assert fixture.select_template(templates, REV_A, RECIPE_A) == _template(REV_A, RECIPE_A)


def test_select_template_falls_back_to_the_newest_of_the_revision_only() -> None:
    templates = [_template(REV_A, RECIPE_B), _template(REV_B, RECIPE_B), _template(REV_B, 'unrecorded')]

    assert fixture.select_template(templates, REV_B, RECIPE_A) == _template(REV_B, RECIPE_B)
    assert fixture.select_template(templates, 'c' * 40, RECIPE_B) is None
    assert fixture.select_template([], REV_A, RECIPE_A) is None


def test_upgradable_template_is_the_newest_of_a_revision_the_tree_lists_before_its_own() -> None:
    rev_c = 'c' * 40
    patchlevel = _patchlevel(REV_A, REV_B, rev_c)
    templates = [_template('d' * 40, RECIPE_A), _template(rev_c, RECIPE_A), _template(REV_A, RECIPE_B)]
    templates += [_template(REV_B, RECIPE_A)]

    assert fixture.earlier_revisions(patchlevel) == [REV_A, REV_B]
    assert fixture.upgradable_template(templates, patchlevel) == _template(REV_A, RECIPE_B)
    assert fixture.upgradable_template(templates[:2], patchlevel) is None
    assert fixture.upgradable_template(templates, _patchlevel(REV_A)) is None


def test_fallback_message_names_both_recipes_and_the_request() -> None:
    message = fixture.fallback_message(_template(REV_B, RECIPE_B), RECIPE_A, requested=True)

    assert message.startswith('advisory: ')
    assert RECIPE_A[:12] in message and RECIPE_B[:12] in message and REV_B in message
    assert f'hivemind_{REV_B}_{RECIPE_B[:12]}' in message
    assert message.endswith('seeding requested')
    assert 'seeding not requested' in fixture.fallback_message(_template(REV_B, RECIPE_B), RECIPE_A, requested=False)


def test_retire_keeps_the_newest_per_revision_and_any_template_in_use() -> None:
    a = [_template(REV_A, str(i) * 64) for i in range(5)]
    b = [_template(REV_B, str(i) * 64) for i in range(2)]
    listed = [(a[0], 0), (b[0], 0), (a[1], 2), (a[2], 0), (b[1], 0), (a[3], 1), (a[4], 0)]

    assert fixture.retire(listed, keep=3) == [a[4]]
    assert fixture.retire(listed, keep=1) == [a[2], b[1], a[4]]
    assert fixture.retire(listed, keep=5) == []
    with pytest.raises(ValueError):
        fixture.retire(listed, keep=0)


def test_retire_cli_reads_health_rows_and_prints_template_names() -> None:
    rows = ''.join(f'{REV_A} {str(i) * 64} hivemind_{REV_A}_{i} {live}\n' for i, live in enumerate([0, 0, 0, 1, 0]))

    proc = subprocess.run(
        [sys.executable, str(FIXTURE_PY), 'retire', '3'], input=rows, capture_output=True, text=True, check=True
    )

    assert proc.stdout.split() == [f'hivemind_{REV_A}_4']


def test_haf_fixture_commit_is_the_shared_hivemind_pin() -> None:
    project = (AIDEV / 'project.yaml').read_text()

    assert fixture.haf_fixture_commit(project) == re.search(r'HAF_FIXTURE_COMMIT: "([0-9a-f]{40})"', project).group(1)
    assert fixture.haf_fixture_commit('env:\n  HAF_FIXTURE_DIGEST: "sha256:00"\n') is None


def _git(root: Path, *args: str) -> str:
    return subprocess.run(['git', '-C', str(root), *args], check=True, capture_output=True, text=True).stdout.strip()


def _git_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for role in ('AUTHOR', 'COMMITTER'):
        monkeypatch.setenv(f'GIT_{role}_NAME', 'test')
        monkeypatch.setenv(f'GIT_{role}_EMAIL', 'test@example.com')


# One tracked file under each of the recipe's inputs.
_RECIPE_FILES = [
    'scripts/ci/add-mocks-to-db.sh',
    'scripts/ci/wrapper_for_app_next_block.sql',
    'scripts/install_app.sh',
    'scripts/install_app.sql',
    'scripts/setup_postgres.sh',
    'mock_data/block_data/follow_op/mock_block_data_follow.json',
    'hive/indexer/blocks.py',
    'hive/indexer/mocking/populate_haf_with_mocked_data.py',
    'hive/utils/normalize.py',
    'hive/db/schema.py',
    'hive/db/sql_scripts/massive_sync.sql',
    'hive/db/sql_scripts/schema/tables.sql',
    PATCHLEVEL,
    '.aidev/shared-hivemind/seed.sh',
]
_UNRELATED_FILES = [
    'README.md',
    'hive/server/serve.py',
    'hive/db/sql_scripts/postgrest/bridge_api/get_post.sql',
    'hive/db/sql_scripts/endpoints/endpoint.sql',
    'scripts/ci/start-api-smoketest.sh',
    'tests/api_tests/hivemind/tavern/bridge_api_patterns/get_post/x.pat.json',
    '.aidev/shared-hivemind/seeder.sh',
]


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git_identity(monkeypatch)
    root = tmp_path / 'checkout'
    for name in _RECIPE_FILES + _UNRELATED_FILES:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(f'{name}\n')
    _git(root, 'init', '-q')
    _git(root, 'add', '-A')
    for path, sha in (('reputation_tracker', RT_COMMIT), ('hafah', HAFAH_COMMIT)):
        _git(root, 'update-index', '--add', '--cacheinfo', f'160000,{sha},{path}')
    _git(root, 'commit', '-q', '-m', 'checkout')
    return root


def _commit(root: Path, *paths: str) -> None:
    # Not `add -A`: the submodules are gitlinks without a checkout, which it would stage as deleted.
    _git(root, 'add', '--', *paths)
    _git(root, 'commit', '-q', '-m', 'change')


def test_recipe_of_a_clean_checkout_is_its_head_commits(checkout: Path) -> None:
    tree = fixture.recipe_of_tree(str(checkout), HAF)

    assert fixture.RECIPE_RE.match(tree)
    assert tree == fixture.recipe_of_commit(str(checkout / '.git'), _git(checkout, 'rev-parse', 'HEAD'), HAF)


@pytest.mark.parametrize('name', _RECIPE_FILES)
def test_recipe_changes_with_each_input_file(checkout: Path, name: str) -> None:
    before = fixture.recipe_of_tree(str(checkout), HAF)
    (checkout / name).write_text('changed\n')
    dirty = fixture.recipe_of_tree(str(checkout), HAF)
    _commit(checkout, name)

    assert dirty != before
    assert fixture.recipe_of_commit(str(checkout / '.git'), 'HEAD', HAF) == dirty


@pytest.mark.parametrize('path', ['reputation_tracker', 'hafah'])
def test_recipe_changes_with_each_submodule_commit(checkout: Path, path: str) -> None:
    before = fixture.recipe_of_tree(str(checkout), HAF)
    _git(checkout, 'update-index', '--cacheinfo', f'160000,{"f" * 40},{path}')
    _git(checkout, 'commit', '-q', '-m', 'bump')

    assert fixture.recipe_of_tree(str(checkout), HAF) != before
    assert fixture.recipe_of_commit(str(checkout / '.git'), 'HEAD', HAF) != before


def test_recipe_changes_with_the_haf_commit(checkout: Path) -> None:
    assert fixture.recipe_of_tree(str(checkout), HAF) != fixture.recipe_of_tree(str(checkout), 'e' * 40)
    with pytest.raises(ValueError):
        fixture.recipe_of_tree(str(checkout), 'develop')


def test_recipe_ignores_unrelated_and_untracked_files(checkout: Path) -> None:
    before = fixture.recipe_of_tree(str(checkout), HAF)
    for name in _UNRELATED_FILES:
        (checkout / name).write_text('changed\n')
    (checkout / 'hive/indexer/__pycache__').mkdir()
    (checkout / 'hive/indexer/__pycache__/blocks.cpython-314.pyc').write_bytes(b'\0')
    (checkout / 'mock_data/new.json').write_text('{}\n')

    assert fixture.recipe_of_tree(str(checkout), HAF) == before
    _commit(checkout, *_UNRELATED_FILES)
    assert fixture.recipe_of_commit(str(checkout / '.git'), 'HEAD', HAF) == before


def test_recipe_cli_reads_a_shallow_bare_fetch_as_the_seeder_does(checkout: Path, tmp_path: Path) -> None:
    head = _git(checkout, 'rev-parse', 'HEAD')
    bare = tmp_path / 'refs.git'
    subprocess.run(['git', 'init', '-q', '--bare', str(bare)], check=True)
    subprocess.run(
        ['git', '--git-dir', str(bare), 'fetch', '-q', '--depth', '1', f'file://{checkout}', head], check=True
    )

    cli = [sys.executable, str(FIXTURE_PY), 'recipe']
    from_commit = subprocess.run([*cli, 'commit', str(bare), head, HAF], capture_output=True, text=True, check=True)
    from_tree = subprocess.run([*cli, 'tree', str(checkout), HAF], capture_output=True, text=True, check=True)
    refused = subprocess.run([*cli, 'commit', str(bare), 'f' * 40, HAF], capture_output=True, text=True)

    assert from_commit.stdout.strip() == from_tree.stdout.strip() == fixture.recipe_of_tree(str(checkout), HAF)
    assert refused.returncode == 1
    assert refused.stdout == ''


def test_miss_message_names_the_revision_and_the_request() -> None:
    assert fixture.miss_message(REV_A, requested=True) == (
        f'no hivemind fixture for schema revision {REV_A}; seeding requested'
    )
    assert 'seeding not requested' in fixture.miss_message(REV_A, requested=False)


def test_run_ids_are_accepted_by_the_clone_api_and_unique() -> None:
    now = datetime(2026, 10, 10, 6, 17, 5, tzinfo=UTC)
    ids = {fixture.new_run_id('tavern', now) for _ in range(200)}
    admin_sql = (AIDEV / 'shared-hivemind' / 'admin.sql').read_text()

    assert "'^[a-z0-9][a-z0-9_-]{0,47}$'" in admin_sql
    assert "'^[0-9a-f]{64}$'" in admin_sql
    assert fixture.RECIPE_RE.pattern == '^[0-9a-f]{64}$'
    assert len(ids) == 200
    for run_id in ids:
        assert re.fullmatch(r'tavern-20261010t061705-[0-9a-f]{8}', run_id)
        assert re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,47}', run_id)


@pytest.mark.parametrize('prefix', ['Tavern', '-x', 'x' * 30])
def test_run_id_refuses_a_prefix_the_clone_api_would(prefix: str) -> None:
    with pytest.raises(ValueError, match='refuses'):
        fixture.new_run_id(prefix)


def _load_tavern() -> ModuleType:
    sys.path.insert(0, str(AIDEV))
    try:
        return _load('hivemind_tavern', AIDEV / 'hivemind_tavern.py')
    finally:
        sys.path.remove(str(AIDEV))


def test_smoketest_groups_are_the_ci_list() -> None:
    tavern = _load_tavern()
    groups = tavern.smoketest_groups((ROOT / '.gitlab-ci.yml').read_text())

    assert groups[:2] == ['condenser_api_patterns', 'condenser_api_negative']
    assert {'bridge_api_patterns', 'postgrest_negative', 'mock_tests'} <= set(groups)
    assert all((ROOT / 'tests/api_tests/hivemind/tavern' / group).is_dir() for group in groups)
    with pytest.raises(ValueError):
        tavern.smoketest_groups('script: []\n')


# A psql stand-in: records each call's variables and SQL, answers the clone API.
_FAKE_PSQL = r'''#!/usr/bin/env python3
import json, os, sys
args, variables = sys.argv[1:], {}
for i, arg in enumerate(args):
    if args[i - 1] == '-v' and '=' in arg and not arg.startswith('ON_ERROR_STOP'):
        key, value = arg.split('=', 1)
        variables[key] = value
sql = sys.stdin.read()
with open(os.environ['FAKE_PSQL_LOG'], 'a') as log:
    log.write(json.dumps({'sql': sql, 'vars': variables}) + '\n')
if 'health()' in sql:
    # FAKE_SEED_TEMPLATE is listed first from the FAKE_SEED_READY_AT-th health() call on.
    with open(os.environ['FAKE_PSQL_LOG']) as log:
        health_calls = sum('health()' in json.loads(line)['sql'] for line in log)
    entries = os.environ.get('FAKE_TEMPLATES', '').split()
    if os.environ.get('FAKE_SEED_TEMPLATE') and health_calls >= int(os.environ['FAKE_SEED_READY_AT']):
        entries.insert(0, os.environ['FAKE_SEED_TEMPLATE'])
    for entry in entries:
        rev, recipe = entry.split(':')
        print(f'{rev} {recipe} hivemind_{rev}_{recipe[:12]}')
elif 'from hivemind_shared.seed_requests' in sql:
    print(os.environ.get('FAKE_SEED_STATE', 'pending'))
elif 'to_regprocedure' in sql:
    print('f' if os.environ.get('FAKE_OLD_API') else 't')
elif 'install_admin_script' in sql and os.environ.get('FAKE_ADMIN_REFUSES', '\0') in variables['script']:
    sys.exit('ERROR:  a full resync is required')
elif 'request_seed' in sql:
    print('pending')
elif 'clone_run_database' in sql:
    print('run_' + variables['run'])
elif 'pg_extension' in sql:
    print(os.environ.get('FAKE_PG_SEARCH', 'f'))
'''


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git_identity(monkeypatch)
    root = tmp_path / 'tree'
    (root / '.aidev' / 'shared-hivemind').mkdir(parents=True)
    for name in (
        'hivemind_tavern.py',
        'hivemind_finalization.py',
        'hivemind_smoke.py',
        'hivemind_rewriter.py',
        'junit_cases.py',
        'junit_progress.py',
    ):
        shutil.copy(AIDEV / name, root / '.aidev' / name)
    shutil.copy(FIXTURE_PY, root / '.aidev' / 'shared-hivemind' / 'shared_fixture.py')
    (root / PATCHLEVEL).parent.mkdir(parents=True)
    (root / PATCHLEVEL).write_text(_patchlevel(REV_A, REV_B))
    for script in UPGRADE_SCRIPTS:
        (root / 'hive/db/sql_scripts' / script).write_text(f'-- {script}\n')
    (root / '.aidev' / 'project.yaml').write_text(f'      env:\n        HAF_FIXTURE_COMMIT: "{HAF}"\n')
    (root / '.gitlab-ci.yml').write_text('  SMOKETESTS=(\n    "bridge_api_patterns:api_smoketest_bridge.xml"\n  )\n')
    reload = root / 'scripts' / 'ci' / 'reload-postgrest-functions.sh'
    reload.parent.mkdir(parents=True)
    reload.write_text('#!/bin/sh\necho "reload refused: $*"\nexit 3\n')
    reload.chmod(0o755)
    subprocess.run(['git', '-C', str(root), 'init', '-q'], check=True)
    subprocess.run(['git', '-C', str(root), 'add', '-A'], check=True)
    subprocess.run(['git', '-C', str(root), 'commit', '-q', '-m', 'tree'], check=True)
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'psql').write_text(_FAKE_PSQL)
    (bin_dir / 'psql').chmod(0o755)
    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')
    monkeypatch.setenv('FAKE_PSQL_LOG', str(tmp_path / 'psql.jsonl'))
    monkeypatch.setenv('AIDEV_EXTERNAL_HIVEMIND_HOST', 'hivemind')
    monkeypatch.setenv('AIDEV_EXTERNAL_HIVEMIND_PORT', '5432')
    return root


def _run_step(
    tree: Path, out: Path, *selectors: str, step: str = 'hivemind_tavern.py'
) -> tuple[int, list[str], list[dict[str, Any]]]:
    proc = subprocess.run(
        [sys.executable, str(tree / '.aidev' / step), str(out), *selectors],
        capture_output=True,
        text=True,
    )
    log = Path(os.environ['FAKE_PSQL_LOG'])
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return proc.returncode, proc.stdout.strip().splitlines(), calls


def test_revision_miss_requests_a_seed_and_skips(tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recipe = fixture.recipe_of_tree(str(tree), HAF)
    monkeypatch.setenv('FAKE_TEMPLATES', f'{REV_A}:{recipe}')

    rc, lines, calls = _run_step(tree, tmp_path / 'out')

    assert rc == SKIP
    assert lines[-1] == f'no hivemind fixture for schema revision {REV_B}; seeding requested'
    seeds = [call['vars'] for call in calls if "request_seed(:" in call['sql']]
    assert seeds == [{'rev': REV_B, 'recipe': recipe, 'commit': _git(tree, 'rev-parse', 'HEAD')}]
    assert not any('clone_run_database' in call['sql'] for call in calls)


@pytest.mark.parametrize(
    ('committed', 'requested'),
    [((REV_B, RECIPE_A), True), ((REV_A, RECIPE_A), False), ((REV_B, RECIPE_B), False), ((None, RECIPE_A), False)],
)
def test_a_seed_is_requested_only_when_heads_committed_tree_yields_the_trees_revision_and_recipe(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], committed: tuple[Any, str], requested: bool
) -> None:
    tavern = _load_tavern()
    head = 'c' * 40
    keys: list[tuple[str, str]] = []
    seeds: list[dict[str, str]] = []

    def committed_fixture_key(commit: str, haf: str) -> tuple[Any, str]:
        keys.append((commit, haf))
        return committed

    def psql(url: str, sql: str, **variables: str) -> str:
        seeds.append(variables)
        return 'pending'

    monkeypatch.setattr(tavern, '_head_commit', lambda: head)
    monkeypatch.setattr(tavern, '_committed_fixture_key', committed_fixture_key)
    monkeypatch.setattr(tavern, '_psql', psql)

    unrequested = tavern._request_seed('postgresql://provider', REV_B, RECIPE_A, HAF)

    out = capsys.readouterr().out
    assert keys == [(head, HAF)]
    if requested:
        assert unrequested is None
        assert seeds == [{'rev': REV_B, 'recipe': RECIPE_A, 'commit': head}]
        assert 'uncommitted' not in out
    else:
        assert unrequested == "the tree's schema or sync recipe is uncommitted"
        assert seeds == []
        assert 'the tree has uncommitted changes to the schema or sync recipe' in out
        assert 'seeded when the change is committed and its gate runs' in out


def test_an_uncommitted_revision_change_skips_without_a_seed_request_and_requests_it_once_committed(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rev_c = 'c' * 40
    (tree / PATCHLEVEL).write_text(_patchlevel(REV_A, REV_B, rev_c))
    recipe = fixture.recipe_of_tree(str(tree), HAF)
    monkeypatch.setenv('FAKE_TEMPLATES', f'{REV_B}:{recipe}')

    rc, lines, calls = _run_step(tree, tmp_path / 'out')

    assert rc == SKIP
    assert any(line.startswith('the tree has uncommitted changes to the schema or sync recipe') for line in lines)
    assert lines[-1] == (
        f"no hivemind fixture for schema revision {rev_c}; seeding not requested "
        "(the tree's schema or sync recipe is uncommitted)"
    )
    assert not any('request_seed(:' in call['sql'] for call in calls)

    _commit(tree, PATCHLEVEL)
    Path(os.environ['FAKE_PSQL_LOG']).unlink()

    rc, lines, calls = _run_step(tree, tmp_path / 'out')

    assert rc == SKIP
    assert lines[-1] == f'no hivemind fixture for schema revision {rev_c}; seeding requested'
    seeds = [call['vars'] for call in calls if 'request_seed(:' in call['sql']]
    assert seeds == [{'rev': rev_c, 'recipe': recipe, 'commit': _git(tree, 'rev-parse', 'HEAD')}]


def test_an_uncommitted_recipe_change_falls_back_without_a_seed_request(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tree / PATCHLEVEL).write_text(_patchlevel(REV_A, REV_B) + '-- an edit\n')
    recipe = fixture.recipe_of_tree(str(tree), HAF)
    monkeypatch.setenv('FAKE_TEMPLATES', f'{REV_B}:{RECIPE_B}')

    rc, lines, calls = _run_step(tree, tmp_path / 'out')

    unrequested = "the tree's schema or sync recipe is uncommitted"
    assert fixture.fallback_message(_template(REV_B, RECIPE_B), recipe, requested=False, why_not=unrequested) in lines
    assert not any('request_seed(:' in call['sql'] for call in calls)
    assert rc == 2


def test_a_recipe_miss_clones_the_newest_of_the_revision_with_an_advisory_and_requests_the_exact_seed(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = fixture.recipe_of_tree(str(tree), HAF)
    monkeypatch.setenv('FAKE_TEMPLATES', f'{REV_B}:{RECIPE_B} {REV_B}:{RECIPE_A} {REV_A}:{recipe}')

    rc, lines, calls = _run_step(tree, tmp_path / 'out')

    seeds = [call['vars'] for call in calls if "request_seed(:" in call['sql']]
    clones = [call['vars'] for call in calls if 'clone_run_database' in call['sql']]
    assert seeds == [{'rev': REV_B, 'recipe': recipe, 'commit': _git(tree, 'rev-parse', 'HEAD')}]
    assert fixture.fallback_message(_template(REV_B, RECIPE_B), recipe, requested=True) in lines
    assert [(clone['rev'], clone['recipe']) for clone in clones] == [(REV_B, RECIPE_B)]
    assert rc == 2
    assert 'reloading the tree' in lines[-1]


def test_a_provider_with_the_old_clone_api_skips_by_name(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv('FAKE_OLD_API', '1')
    monkeypatch.setenv('FAKE_TEMPLATES', f'{REV_B}:{RECIPE_A}')

    rc, lines, calls = _run_step(tree, tmp_path / 'out')

    assert rc == SKIP
    assert 'predates sync recipes' in lines[-1]
    assert len(calls) == 1 and 'to_regprocedure' in calls[0]['sql']


def test_without_a_provider_the_step_skips_by_name(tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('AIDEV_EXTERNAL_HIVEMIND_HOST')

    rc, lines, calls = _run_step(tree, tmp_path / 'out')

    assert rc == SKIP
    assert 'AIDEV_EXTERNAL_HIVEMIND_HOST' in lines[-1]
    assert calls == []


def test_an_exact_hit_clones_that_template_without_a_seed_request_and_drops_the_clone_when_the_run_fails(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = fixture.recipe_of_tree(str(tree), HAF)
    monkeypatch.setenv('FAKE_TEMPLATES', f'{REV_B}:{RECIPE_A} {REV_A}:{recipe} {REV_B}:{recipe}')

    rc, lines, calls = _run_step(tree, tmp_path / 'out')

    clones = [call['vars'] for call in calls if 'clone_run_database' in call['sql']]
    drops = [call['vars'] for call in calls if 'drop_run_database' in call['sql']]
    assert rc == 2
    assert 'reloading the tree' in lines[-1]
    assert not any('advisory' in line for line in lines)
    assert not any("request_seed(:" in call['sql'] for call in calls)
    assert len(clones) == 1
    assert (clones[0]['rev'], clones[0]['recipe']) == (REV_B, recipe)
    assert re.fullmatch(r'tavern-\d{8}t\d{6}-[0-9a-f]{8}', clones[0]['run'])
    assert drops == [{'run': clones[0]['run']}]
    assert (
        'reload refused: --postgres-url=postgresql://hivemind@hivemind:5432/run_tavern-'
        in (tmp_path / 'out' / 'tavern-reload.log').read_text()
    )


def test_the_finalization_step_clones_a_database_of_its_own_and_drops_it_when_the_run_fails(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = fixture.recipe_of_tree(str(tree), HAF)
    monkeypatch.setenv('FAKE_TEMPLATES', f'{REV_B}:{recipe}')

    rc, lines, calls = _run_step(tree, tmp_path / 'out', step='hivemind_finalization.py')

    clones = [call['vars'] for call in calls if 'clone_run_database' in call['sql']]
    drops = [call['vars'] for call in calls if 'drop_run_database' in call['sql']]
    assert len(clones) == 1
    assert (clones[0]['rev'], clones[0]['recipe']) == (REV_B, recipe)
    assert re.fullmatch(r'finalization-\d{8}t\d{6}-[0-9a-f]{8}', clones[0]['run'])
    assert drops == [{'run': clones[0]['run']}]
    assert not (tmp_path / 'out' / 'tavern-reload.log').exists()
    # The tree holds no tests/finalization, so pytest runs no test: no verdict, not a test failure.
    assert rc == 2
    assert (
        lines[-1]
        == 'the finalization equality test failed without running its tests and recording each failure (exit 4)'
    )


def _progress_cases(report: Path) -> list[tuple[str, str, str]]:
    """Each case of the junit at `report`: (classname, name, its outcome's tag or 'passed')."""
    return [
        (case.get('classname', ''), case.get('name', ''), next((child.tag for child in case), 'passed'))
        for case in ET.parse(report).getroot().iter('testcase')
    ]


def test_a_finalization_run_stopped_from_outside_leaves_the_tests_it_ended_and_the_one_it_was_in(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = fixture.recipe_of_tree(str(tree), HAF)
    monkeypatch.setenv('FAKE_TEMPLATES', f'{REV_B}:{recipe}')
    (tree / 'tests' / 'finalization').mkdir(parents=True)
    (tree / 'tests' / 'finalization' / 'test_sample.py').write_text(
        'import os\nimport signal\n\nimport pytest\n\n\n'
        'def test_a():\n    pass\n\n\n'
        'def test_f():\n    assert 1 == 2\n\n\n'
        "@pytest.mark.skip(reason='not here')\ndef test_s():\n    pass\n\n\n"
        # The suite's timeout kills the step and pytest under it.
        "@pytest.mark.parametrize('n', [1])\ndef test_b(n):\n    os.kill(os.getppid(), signal.SIGKILL)\n"
        '    os.kill(os.getpid(), signal.SIGKILL)\n\n\n'
        'def test_never():\n    pass\n'
    )
    out = tmp_path / 'out'

    rc, _, _ = _run_step(tree, out, step='hivemind_finalization.py')

    assert rc == -9
    assert not (out / 'finalization.xml').exists()
    classname = 'tests.finalization.test_sample'
    assert _progress_cases(out / 'finalization-progress.xml') == [
        (classname, 'test_a', 'passed'),
        (classname, 'test_f', 'failure'),
        (classname, 'test_s', 'skipped'),
        (classname, 'test_b[1]', 'error'),
    ]


def test_a_finalization_run_ending_on_its_own_leaves_only_pytests_report(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = fixture.recipe_of_tree(str(tree), HAF)
    monkeypatch.setenv('FAKE_TEMPLATES', f'{REV_B}:{recipe}')
    (tree / 'tests' / 'finalization').mkdir(parents=True)
    (tree / 'tests' / 'finalization' / 'test_sample.py').write_text(
        'import pytest\n\n\ndef test_a():\n    pass\n\n\n'
        "def test_b():\n    assert 1 == 2\n\n\n@pytest.mark.skip(reason='not here')\ndef test_c():\n    pass\n"
    )
    out = tmp_path / 'out'

    rc, _, _ = _run_step(tree, out, step='hivemind_finalization.py')

    assert rc == 1
    assert sorted(path.name for path in out.glob('*.xml')) == ['finalization.xml']
    classname = 'tests.finalization.test_sample'
    assert _progress_cases(out / 'finalization.xml') == [
        (classname, 'test_a', 'passed'),
        (classname, 'test_b', 'failure'),
        (classname, 'test_c', 'skipped'),
    ]


def _admin_scripts(calls: list[dict[str, Any]]) -> list[str]:
    return [call['vars']['script'] for call in calls if "install_admin_script(:'run'" in call['sql']]


def test_the_finalization_step_without_a_fixture_waits_for_the_requested_seed_and_runs_on_it(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = fixture.recipe_of_tree(str(tree), HAF)
    monkeypatch.setenv('FAKE_TEMPLATES', f'{REV_A}:{RECIPE_A}')
    monkeypatch.setenv('FAKE_SEED_TEMPLATE', f'{REV_B}:{recipe}')
    monkeypatch.setenv('FAKE_SEED_READY_AT', '3')
    monkeypatch.setenv('FAKE_SEED_STATE', 'seeding')
    monkeypatch.setenv('HIVEMIND_FINALIZATION_SEED_WAIT', '1')

    rc, lines, calls = _run_step(tree, tmp_path / 'out', step='hivemind_finalization.py')

    clones = [call['vars'] for call in calls if 'clone_run_database' in call['sql']]
    assert f'no hivemind fixture for schema revision {REV_B}; seeding requested' in lines
    assert any(line.startswith(f'waiting for the seed of schema revision {REV_B} (seeding') for line in lines)
    assert f'the seed of schema revision {REV_B} is ready: hivemind_{REV_B}_{recipe[:12]}' in lines
    assert [(clone['rev'], clone['recipe']) for clone in clones] == [(REV_B, recipe)]
    assert _admin_scripts(calls) == []
    # The tree holds no tests/finalization: the step ran pytest on the clone, which found no test.
    assert rc == 2
    assert lines[-1].endswith('(exit 4)')


@pytest.mark.parametrize('seed_state', ['failed', 'pending'])
def test_the_finalization_step_without_the_seed_runs_on_an_earlier_revision_upgraded_by_the_tree(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed_state: str
) -> None:
    monkeypatch.setenv('FAKE_TEMPLATES', f'{"d" * 40}:{RECIPE_A} {REV_A}:{RECIPE_B} {REV_A}:{RECIPE_A}')
    monkeypatch.setenv('FAKE_SEED_STATE', seed_state)
    monkeypatch.setenv('HIVEMIND_FINALIZATION_SEED_WAIT', '0')

    rc, lines, calls = _run_step(tree, tmp_path / 'out', step='hivemind_finalization.py')

    clones = [call['vars'] for call in calls if 'clone_run_database' in call['sql']]
    drops = [call['vars'] for call in calls if 'drop_run_database' in call['sql']]
    if seed_state == 'failed':
        assert f'the seed of schema revision {REV_B} failed (hivemind_shared.seed_requests)' in lines
    else:
        assert f'the seed of schema revision {REV_B} was not ready within 0s (it is pending)' in lines
    assert (
        f'advisory: no hivemind fixture for schema revision {REV_B}; using hivemind_{REV_A}_{RECIPE_B[:12]} of '
        f"schema revision {REV_A}, upgraded with the tree's upgrade scripts"
    ) in lines
    assert [(clone['rev'], clone['recipe']) for clone in clones] == [(REV_A, RECIPE_B)]
    scripts = _admin_scripts(calls)
    assert 'set jit to false' in scripts[0]
    assert scripts[1:] == [f'-- {script}\n' for script in UPGRADE_SCRIPTS]
    assert drops == [{'run': clones[0]['run']}]
    assert rc == 2
    assert lines[-1].endswith('(exit 4)')


def test_the_finalization_step_fails_naming_why_when_the_upgrade_refuses_the_earlier_revision(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv('FAKE_TEMPLATES', f'{REV_A}:{RECIPE_A}')
    monkeypatch.setenv('FAKE_ADMIN_REFUSES', 'upgrade_table_schema')
    monkeypatch.setenv('HIVEMIND_FINALIZATION_SEED_WAIT', '0')

    rc, lines, calls = _run_step(tree, tmp_path / 'out', step='hivemind_finalization.py')

    clones = [call['vars'] for call in calls if 'clone_run_database' in call['sql']]
    drops = [call['vars'] for call in calls if 'drop_run_database' in call['sql']]
    assert rc == 2
    assert f'dropped run_{clones[0]["run"]}' in lines
    assert lines[-1] == (
        f'the schema difference from {REV_A} does not allow running on hivemind_{REV_A}_{RECIPE_A[:12]}: '
        'upgrading the clone failed: hivemind:5432/hivemind_shared: ERROR:  a full resync is required'
    )
    assert drops == [{'run': clones[0]['run']}]
    assert not (tmp_path / 'out' / 'finalization-tests.log').exists()


@pytest.mark.parametrize(
    ('templates', 'committed', 'seed'),
    [
        # Another branch's revision, which the tree's patch level does not list, never stands in.
        (f'{"d" * 40}:{RECIPE_A}', True, 'the seed it requested was not ready'),
        ('', False, 'no seed was requested'),
    ],
)
def test_the_finalization_step_fails_naming_why_without_a_fixture_it_can_run_on(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, templates: str, committed: bool, seed: str
) -> None:
    if not committed:
        (tree / PATCHLEVEL).write_text(_patchlevel(REV_A, REV_B) + '-- an edit\n')
    monkeypatch.setenv('FAKE_TEMPLATES', templates)
    monkeypatch.setenv('HIVEMIND_FINALIZATION_SEED_WAIT', '1')

    rc, lines, calls = _run_step(tree, tmp_path / 'out', step='hivemind_finalization.py')

    assert rc == 2
    assert lines[-1] == (
        f'no hivemind fixture to run the finalization equality test on: none of schema revision {REV_B} '
        f'or of a revision its upgrade scripts upgrade from, and {seed}'
    )
    assert any(line.startswith('waiting for the seed') for line in lines) == committed
    assert not any('clone_run_database' in call['sql'] for call in calls)


def test_the_finalization_step_fails_on_a_provider_with_the_old_clone_api(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv('FAKE_OLD_API', '1')

    rc, lines, _ = _run_step(tree, tmp_path / 'out', step='hivemind_finalization.py')

    assert rc == 2
    assert 'predates sync recipes' in lines[-2]
    assert lines[-1].startswith('the finalization suite is required')


def test_the_finalization_step_skips_by_name_only_without_a_provider(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv('AIDEV_EXTERNAL_HIVEMIND_PORT')

    rc, lines, calls = _run_step(tree, tmp_path / 'out', step='hivemind_finalization.py')

    assert rc == SKIP
    assert 'AIDEV_EXTERNAL_HIVEMIND_HOST/PORT unset' in lines[-1]
    assert calls == []


def test_the_finalization_step_refuses_a_seed_wait_that_is_no_number_of_seconds(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv('HIVEMIND_FINALIZATION_SEED_WAIT', '5m')

    rc, lines, calls = _run_step(tree, tmp_path / 'out', step='hivemind_finalization.py')

    assert rc == 2
    assert lines[-1] == "HIVEMIND_FINALIZATION_SEED_WAIT must be a whole number of seconds, got '5m'"
    assert calls == []


@pytest.mark.parametrize(
    ('pg_search', 'can_install_admin', 'reason'),
    [
        ('t', True, None),
        ('f', True, 'pg_search'),
        ('t', False, 'admin-level scripts'),
    ],
)
def test_search_api_runs_only_where_its_precondition_holds(
    tree: Path, monkeypatch: pytest.MonkeyPatch, pg_search: str, can_install_admin: bool, reason: str | None
) -> None:
    monkeypatch.setenv('FAKE_PG_SEARCH', pg_search)
    tavern = _load_tavern()
    groups = tavern.smoketest_groups((ROOT / '.gitlab-ci.yml').read_text())

    skips = tavern.precondition_skips('postgresql://hivemind@hivemind:5432/run_x', groups, can_install_admin)

    if reason is None:
        assert skips == {}
    else:
        assert list(skips) == ['search-api_patterns']
        assert reason in skips['search-api_patterns']


def test_without_search_api_no_precondition_is_queried(tree: Path) -> None:
    tavern = _load_tavern()

    assert tavern.precondition_skips('postgresql://hivemind@hivemind:5432/run_x', ['bridge_api_patterns'], False) == {}
    assert not Path(os.environ['FAKE_PSQL_LOG']).exists()


def test_selectors_resolve_to_the_files_and_node_ids_of_ci_groups() -> None:
    tavern = _load_tavern()
    groups = tavern.smoketest_groups((ROOT / '.gitlab-ci.yml').read_text())

    selected, unresolved = tavern.resolve_selectors(
        [
            # The junit's dotted classname, for a file whose name holds a dot.
            'condenser_api_patterns.get_following.ignore.bing.com.tavern.yaml::Hivemind',
            'condenser_api_patterns.get_following.ignore.bing.com.tavern.yaml',
            'tests/api_tests/hivemind/tavern/bridge_api_patterns/get_post/gtg.tavern.yaml',
            'rest_api_paging/test_paging.py::test_x[a::b]',
            'tests/api_tests/hivemind/tavern/rest_api_paging/test_paging.py',
            'bridge_api_patterns.get_post.no_such_file.tavern.yaml::Hivemind',
            'tests/api_tests/hivemind/tavern_full_sync/bridge_api_negative/get_post_header/deleted.tavern.yaml',
            'rest_checks/equivalence.py',
        ],
        groups,
    )

    assert selected == {
        'condenser_api_patterns': ['condenser_api_patterns/get_following/ignore/bing.com.tavern.yaml'],
        'bridge_api_patterns': ['bridge_api_patterns/get_post/gtg.tavern.yaml'],
        'rest_api_paging': ['rest_api_paging/test_paging.py::test_x[a::b]', 'rest_api_paging/test_paging.py'],
    }
    assert list(selected) == [group for group in groups if group in selected]
    assert unresolved == [
        'bridge_api_patterns.get_post.no_such_file.tavern.yaml::Hivemind',
        'tests/api_tests/hivemind/tavern_full_sync/bridge_api_negative/get_post_header/deleted.tavern.yaml',
        'rest_checks/equivalence.py',
    ]


def test_a_selector_naming_no_test_is_recorded_and_fails_the_step_before_cloning(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = fixture.recipe_of_tree(str(tree), HAF)
    monkeypatch.setenv('FAKE_TEMPLATES', f'{REV_B}:{recipe}')

    rc, lines, calls = _run_step(tree, tmp_path / 'out', 'bridge_api_patterns.nothing.tavern.yaml::Hivemind')

    assert rc == 1
    assert lines[-1] == 'selectors naming no test of a tavern group: bridge_api_patterns.nothing.tavern.yaml::Hivemind'
    assert calls == []
    report = ET.parse(tmp_path / 'out' / 'tavern-rerun-ids.xml').getroot()
    assert [(case.get('classname'), case.get('name')) for case in report.iter('testcase')] == [('tavern', 'rerun-ids')]
    assert report.find('testcase/failure') is not None


def test_an_unresolved_selector_beside_failures_recorded_per_test_exits_1(tmp_path: Path) -> None:
    tavern = _load_tavern()
    (tmp_path / 'tavern-g.xml').write_text(_FAILED_REPORT)

    assert tavern.run_status(str(tmp_path), {'g': ['g/']}, {}, {'g': 1}, True, ['x.tavern.yaml']) == 1
    assert tavern.run_status(str(tmp_path), {'g': ['g/']}, {}, {'g': 0}, True, ['x.tavern.yaml']) == 1


def test_a_step_that_crashes_before_any_group_exits_unreported(tree: Path, tmp_path: Path) -> None:
    (tree / '.gitlab-ci.yml').unlink()

    rc, lines, calls = _run_step(tree, tmp_path / 'out')

    assert rc == 2
    assert lines[-1] == 'tavern step crashed; see the traceback above'
    assert any('FileNotFoundError' in line for line in lines)
    assert calls == []


_FAILED_REPORT = '<testsuite><testcase classname="g.a.tavern.yaml" name="Hivemind"><failure/></testcase></testsuite>'
_COLLECTION_ERROR_REPORT = (
    '<testsuite><testcase classname="" name="g"><error message="collection failure"/></testcase></testsuite>'
)


@pytest.mark.parametrize(
    ('rc', 'report', 'status'),
    [
        (0, None, 0),
        (1, _FAILED_REPORT, 1),
        (1, None, 2),
        (2, _COLLECTION_ERROR_REPORT, 2),
        (2, _FAILED_REPORT, 2),
        (3, _FAILED_REPORT, 2),
        (-9, _FAILED_REPORT, 2),
    ],
)
def test_only_a_group_that_ran_its_tests_and_recorded_its_failures_exits_1(
    tmp_path: Path, rc: int, report: str | None, status: int
) -> None:
    tavern = _load_tavern()
    if report is not None:
        (tmp_path / 'tavern-g.xml').write_text(report)

    assert tavern.run_status(str(tmp_path), {'g': ['g/']}, {}, {'g': rc}, False, []) == status


def test_a_failing_group_recorded_per_test_does_not_hide_a_later_crashed_one(tmp_path: Path) -> None:
    tavern = _load_tavern()
    (tmp_path / 'tavern-a.xml').write_text(_FAILED_REPORT)
    (tmp_path / 'tavern-b.xml').write_text(_COLLECTION_ERROR_REPORT)

    assert tavern.run_status(str(tmp_path), {'a': ['a/'], 'b': ['b/']}, {}, {'a': 1, 'b': 2}, False, []) == 2
