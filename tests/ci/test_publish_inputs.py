"""Each image .aidev/project.yaml publishes declares as `inputs` every tree path it is built from.

A promote that changes none of an image's inputs re-tags the previous digest instead of building it,
so a path the image copies but its inputs leave out would ship stale in every reused image.
"""

import configparser
import fnmatch
import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
_APP = '/home/hivemind/app/'
# Built in the builder stage from the package rather than copied from the tree.
_BUILT = {'dist'}


def _images() -> dict[str, dict[str, Any]]:
    profile = yaml.safe_load((ROOT / '.aidev/project.yaml').read_text())
    return {image['name']: image for image in profile['publish']['images']}


def _covered(path: str, inputs: list[str]) -> bool:
    return any(path == glob or path.startswith(glob + '/') or fnmatch.fnmatch(path, glob) for glob in inputs)


def _copy_sources(dockerfile: str, *, stage_from: str | None) -> list[str]:
    """The sources of the Dockerfile's COPY lines: from the context, or from stage `stage_from`."""
    sources = []
    for line in (ROOT / dockerfile).read_text().splitlines():
        words = line.split()
        if not words or words[0] != 'COPY':
            continue
        flags = [w for w in words[1:] if w.startswith('--')]
        args = [w for w in words[1:] if not w.startswith('--')]
        if (f'--from={stage_from}' in flags) if stage_from else not any(f.startswith('--from=') for f in flags):
            sources.extend(args[:-1])
    return sources


def _package_files() -> list[str]:
    setup = configparser.ConfigParser(interpolation=None)
    setup.read(ROOT / 'setup.cfg')
    description = setup['metadata']['long_description']
    return ['hive', 'setup.cfg', 'pyproject.toml', *re.findall(r'[\w.]+', description.removeprefix('file:'))]


def _dockerignored() -> list[str]:
    lines = (ROOT / '.dockerignore').read_text().splitlines()
    return [line.strip('/') for line in lines if line.strip() and not line.startswith(('#', '!'))]


def test_instance_inputs_cover_what_its_final_stage_copies_from_the_tree() -> None:
    inputs = _images()['hivemind']['inputs']
    copied = [s.removeprefix(_APP) for s in _copy_sources('Dockerfile', stage_from='builder') if s.startswith(_APP)]
    tree_paths = [p for p in copied if p not in _BUILT]

    assert tree_paths, 'the instance stage copies nothing from the builder tree'
    assert [p for p in tree_paths if not _covered(p, inputs)] == []
    assert [p for p in _package_files() if not _covered(p, inputs)] == []


def test_instance_inputs_cover_the_build_and_its_version_step() -> None:
    inputs = _images()['hivemind']['inputs']

    assert _covered('scripts/ci/build.sh', inputs)
    assert _covered('scripts/versioningit_vcs.py', inputs)


def test_rewriter_inputs_cover_what_its_dockerfile_copies() -> None:
    image = _images()['postgrest-rewriter']
    copied = _copy_sources(image['dockerfile'], stage_from=None)

    assert copied, f'{image["dockerfile"]} copies nothing from the context'
    assert [p for p in copied if not _covered(p, image['inputs'])] == []


def test_no_input_is_left_out_of_the_build_context() -> None:
    ignored = _dockerignored()
    for name, image in _images().items():
        excluded = [glob for glob in image['inputs'] if any(fnmatch.fnmatch(glob, pattern) for pattern in ignored)]
        assert excluded == [], name
