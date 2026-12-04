"""versioningit's `vcs` step for hivemind: git in a checkout, a fixed tag in a tree exported without `.git`.

An AIDEV publish builds the image from a `git archive` export, which has no history to describe. There
the version is `archive-tag` and the revision is versioningit's own no-commit placeholder (forty zeros,
epoch dates): the image is reused across commits that do not change its inputs, so the published commit
reaches the image as HIVEMIND_GIT_REVISION / HIVEMIND_GIT_DATE (`stamp_env`, read by hive/version.py).
"""

from pathlib import Path
from typing import Any

from versioningit import VCSDescription
from versioningit.errors import NotVCSError
from versioningit.git import DEFAULT_DATE, describe_git
from versioningit.util import get_build_date


def describe(*, project_dir: str | Path, params: dict[str, Any]) -> VCSDescription:
    git_params = dict(params)
    archive_tag = git_params.pop('archive-tag')
    try:
        return describe_git(project_dir=project_dir, params=git_params)
    except NotVCSError:
        return VCSDescription(
            tag=archive_tag,
            state='exact',
            branch=None,
            fields={
                'distance': 0,
                'rev': '0' * 7,
                'revision': '0' * 40,
                'author_date': DEFAULT_DATE,
                'committer_date': DEFAULT_DATE,
                'build_date': get_build_date(),
                'vcs': 'g',
                'vcs_name': 'git',
            },
        )
