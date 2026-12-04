#! /bin/bash

set -euo pipefail 

SCRIPTDIR="$( cd -- "$(dirname "$0")" >/dev/null 2>&1 ; pwd -P )"
SRCROOT="$SCRIPTDIR/../../"

python3 -m venv .hivemind-venv
source .hivemind-venv/bin/activate

python3 -m pip install -U pip setuptools wheel build
pip3 install pyyaml

# The git dir a submodule's version SQL is generated from. In a tree exported without .git (AIDEV's
# publish), a stub whose HEAD is the commit .aidev-submodules records for the path, which is all
# `git rev-parse HEAD` in the submodules' generate_version_sql scripts reads.
submodule_git_dir() {
  local path=$1 commit stub
  if [ -d "$SRCROOT/.git/modules/$path" ]; then
    echo "$SRCROOT/.git/modules/$path"
  elif [ -e "$SRCROOT/$path/.git" ]; then
    echo "$SRCROOT/$path/.git"
  elif [ -f "$SRCROOT/.aidev-submodules" ]; then
    commit=$(awk -v path="$path" '$1 == path { print $2 }' "$SRCROOT/.aidev-submodules")
    if [ -z "$commit" ]; then
      echo "ERROR: .aidev-submodules names no commit for $path" >&2
      return 1
    fi
    stub=$(mktemp -d)
    mkdir "$stub/objects" "$stub/refs"
    echo "$commit" > "$stub/HEAD"
    echo "$stub"
  else
    echo "ERROR: cannot find the git dir of submodule $path" >&2
    return 1
  fi
}

reptracker_git_dir=$(submodule_git_dir reputation_tracker)
pushd "$SRCROOT/reputation_tracker"
./scripts/generate_version_sql.sh "$SRCROOT/reputation_tracker" "$reptracker_git_dir"
popd

hafah_git_dir=$(submodule_git_dir hafah)
pushd "$SRCROOT/hafah"
./scripts/generate_version_sql.bash "$SRCROOT/hafah" "$hafah_git_dir"
popd

# Do actual installation in the source directory
pushd "$SRCROOT"
if [ -e .git ]; then
  git status
fi
# versioningit imports scripts/versioningit_vcs.py; leave no __pycache__ of it for the image to copy.
export PYTHONDONTWRITEBYTECODE=1
pip3 install .

# verify hivemind signals module loads correctly (uses stdlib threading, no compilation needed)
python3 -c 'from hive.signals import AtomicCounter'

python3 -m build --wheel

popd 

