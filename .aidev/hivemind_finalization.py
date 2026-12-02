#!/usr/bin/env python3
"""Run the finalization equality test on a clone of the shared synced hivemind of its own.

    hivemind_finalization.py OUT_DIR [SELECTOR...]

tests/finalization/test_finalization_equality.py runs the post-sync finalization
serially and in parallel on the database HIVEMIND_FINALIZATION_DB_URL names and
compares the data, rewriting hive_votes, hive_posts and the caches as it goes. So
it gets a clone nobody else reads: the step takes one of the template the tavern
step would take (hivemind_tavern.clone_fixture: the tree's schema revision and
sync recipe, a seed request on a miss), runs the test there, writing
OUT_DIR/finalization.xml and pytest's output, its --durations table last, to
OUT_DIR/finalization-tests.log, and drops the clone, also
when the run fails. While pytest runs, OUT_DIR/finalization-progress.xml holds a
case per test that has ended and the running test as an error (.aidev/junit_progress.py),
so a run the suite's timeout kills still reports what it finished and where it was;
pytest removes it when it ends on its own. The PostgREST SQL is not reloaded: the test reads none of it,
and loads the finalization SQL it tests from this tree itself. .aidev/run-checks.sh
runs this step only for a change to the finalization (FINALIZATION_INPUTS); its
finalization-small step runs the test on the small fixture for every change.

With SELECTORs only the tests they name run (a re-run, .aidev/run-checks.sh
--rerun): each is a node id `tests/finalization/<module>.py[::<test>]`, run as
given. A selector naming no file under tests/finalization names no test of this
tree: that is a verdict, reached before the provider is asked for anything, so
it is recorded as the failing case `rerun-ids` of
OUT_DIR/finalization-rerun-ids.xml, which does not name it, and fails the run
(exit 1).

The suite is required, so a missing fixture does not skip it. With no template
of the tree's schema revision the step:

1. waits for the seed it requested, polling the provider every
   SEED_POLL seconds for up to HIVEMIND_FINALIZATION_SEED_WAIT seconds (default
   SEED_WAIT, which leaves the test its run time inside the suite's 2100 s wall),
   and runs on the template once it is listed; it stops waiting when the request
   is marked failed, and does not wait when no seed was requested;
2. else clones the newest template of a revision the tree's patch level lists
   before its own (shared_fixture.upgradable_template) and upgrades the clone with
   the tree's upgrade scripts, as `hive upgrade_schema` does (UPGRADE_SCRIPTS, run
   as haf_admin through the provider), printing an advisory naming both revisions;
   a script that refuses fails the step: the schema difference does not allow it;
3. else fails, naming why.

Exits as hivemind_tavern.py does: 0 when the tests pass; 1 only when pytest ran
the tests (exit 1), finalization.xml records each failure and every selector
naming no test is recorded; 2 for any other failure (a crash, a collection error,
the provider refusing, no fixture to run on, a provider whose clone API predates
sync recipes); SKIP (77) only when the host has no shared hivemind provider
configured. The last line printed is the reason.
"""

import os
import subprocess
import sys
import time
import traceback
from typing import Any

import hivemind_tavern
from junit_cases import recorded_failures

PATCHLEVEL_SQL = hivemind_tavern.shared_fixture.PATCHLEVEL_SQL

STEP = "finalization"
TESTS = os.path.join("tests", "finalization")
# At 5M the equality test takes about 1390 s on a steem host (2114 s on steem-13 for #564, less the 725 s of
# its small-fixture-only tests): with this wait, the clone and an upgrade it stays inside 80 % of the 2100 s wall.
SEED_WAIT = 240
SEED_POLL = 30
PROGRESS_REPORT = f"{STEP}-progress.xml"
# hive/db/schema.py's perform_db_upgrade, in its order.
UPGRADE_SCRIPTS = (
    "upgrade/upgrade_table_schema.sql",
    "upgrade/upgrade_runtime_migration.sql",
    "postgres_handle_view_changes.sql",
)
# scripts/install_app.sql's database settings, which upgrade_table_schema.sql asserts: a clone of a template does
# not copy them.
_DATABASE_SETTINGS = """do $$
begin
    execute format('alter database %I set join_collapse_limit to 16', current_database());
    execute format('alter database %I set from_collapse_limit to 16', current_database());
    execute format('alter database %I set jit to false', current_database());
end
$$;"""


def resolve_selectors(selectors: list[str]) -> tuple[list[str], list[str]]:
    """The node ids of `selectors` naming a file under tests/finalization, and the selectors naming none."""
    targets = [
        selector
        for selector in selectors
        if selector.startswith(TESTS + os.sep)
        and selector.partition("::")[0].endswith(".py")
        and os.path.isfile(os.path.join(hivemind_tavern.ROOT, selector.partition("::")[0]))
    ]
    return targets, [selector for selector in selectors if selector not in targets]


def _seed_wait() -> int:
    """HIVEMIND_FINALIZATION_SEED_WAIT in seconds, SEED_WAIT when unset. Raises ValueError when it is no
    non-negative integer."""
    value = os.environ.get("HIVEMIND_FINALIZATION_SEED_WAIT", str(SEED_WAIT))
    if not value.isdigit():
        raise ValueError(f"HIVEMIND_FINALIZATION_SEED_WAIT must be a whole number of seconds, got {value!r}")
    return int(value)


def _wait_for_seed(miss: hivemind_tavern.RevisionMiss, wait: int) -> Any | None:
    """The template of `miss`'s revision once the provider lists it within `wait` seconds, else None."""
    deadline = time.monotonic() + wait
    while True:
        templates = hivemind_tavern.list_templates(miss.api_url)
        template = hivemind_tavern.shared_fixture.select_template(templates, miss.revision, miss.recipe)
        if template is not None:
            print(f"the seed of schema revision {miss.revision} is ready: {template.database}")
            return template
        state = hivemind_tavern.seed_state(miss.api_url, miss.revision, miss.recipe)
        left = deadline - time.monotonic()
        if state == "failed":
            print(f"the seed of schema revision {miss.revision} failed (hivemind_shared.seed_requests)")
            return None
        if left <= 0:
            print(f"the seed of schema revision {miss.revision} was not ready within {wait}s (it is {state})")
            return None
        print(f"waiting for the seed of schema revision {miss.revision} ({state}, {left:.0f}s left)", flush=True)
        time.sleep(min(SEED_POLL, left))


def _on_revision_miss(miss: hivemind_tavern.RevisionMiss, wait: int, patchlevel_sql: str) -> Any | int:
    """The template to run on when the provider has none of the tree's schema revision: the requested
    seed once it is ready within `wait` seconds, else the newest template the tree's upgrade scripts
    upgrade, else UNREPORTED, the reason printed."""
    if miss.requested:
        template = _wait_for_seed(miss, wait)
        if template is not None:
            return template
    templates = hivemind_tavern.list_templates(miss.api_url)
    template = hivemind_tavern.shared_fixture.upgradable_template(templates, patchlevel_sql)
    if template is None:
        seed = "the seed it requested was not ready" if miss.requested else "no seed was requested"
        print(
            f"no hivemind fixture to run the finalization equality test on: none of schema revision "
            f"{miss.revision} or of a revision its upgrade scripts upgrade from, and {seed}"
        )
        return hivemind_tavern.UNREPORTED
    print(
        f"advisory: no hivemind fixture for schema revision {miss.revision}; using {template.database} of "
        f"schema revision {template.revision}, upgraded with the tree's upgrade scripts"
    )
    return template


def _upgrade_clone(clone: hivemind_tavern.Clone) -> str | None:
    """Upgrade `clone`'s schema with the tree's UPGRADE_SCRIPTS; why it could not, None when it did."""
    if not clone.can_install_admin:
        return (
            f"the shared hivemind service's clone API predates install_admin_script, so {clone.database} "
            f"(of {clone.template.database}) cannot be upgraded to the tree's schema"
        )
    try:
        hivemind_tavern.run_admin_script(clone, _DATABASE_SETTINGS)
        for script in UPGRADE_SCRIPTS:
            with open(os.path.join(hivemind_tavern.SQL_SCRIPTS_DIR, script), encoding="utf-8") as handle:
                hivemind_tavern.run_admin_script(clone, handle.read())
            print(f"ran {script} in the clone")
    except hivemind_tavern.ProviderError as err:
        return (
            f"the schema difference from {clone.template.revision} does not allow running on "
            f"{clone.template.database}: upgrading the clone failed: {err}"
        )
    return None


def _run_tests(run_url: str, targets: list[str], out: str) -> int:
    """pytest's exit status for `targets` run on the clone `run_url`."""
    env = dict(
        os.environ,
        HIVEMIND_FINALIZATION_DB_URL=run_url,
        PYTHONPATH=os.pathsep.join((hivemind_tavern.ROOT, os.path.dirname(os.path.abspath(__file__)))),
        PYTHONFAULTHANDLER="1",
        PYTHONUNBUFFERED="1",
    )
    args = [
        sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--rootdir", hivemind_tavern.ROOT,
        "-v", "--tb=short", "--log-level=INFO", "--durations=0",
        f"--junitxml={os.path.join(out, f'{STEP}.xml')}",
        "-p", "junit_progress", f"--junit-progress={os.path.join(out, PROGRESS_REPORT)}",
        *targets,
    ]  # fmt: skip
    t0 = time.monotonic()
    # OUT_DIR/finalization.log is run-checks.sh's log of the step itself.
    with open(os.path.join(out, f"{STEP}-tests.log"), "w") as log:
        rc = subprocess.run(args, cwd=hivemind_tavern.ROOT, env=env, stdout=log, stderr=subprocess.STDOUT).returncode
    print(f"{'ok  ' if rc == 0 else 'FAIL'} {STEP} ({time.monotonic() - t0:.0f}s, exit {rc})", flush=True)
    return rc


def run_status(out: str, rc: int, unresolved: list[str]) -> int:
    """The step's exit status for pytest's `rc` (the module docstring's 0, 1 or 2), printing why."""
    if rc != 0 and (rc != hivemind_tavern.TESTS_FAILED or not recorded_failures(os.path.join(out, f"{STEP}.xml"))):
        print(f"the finalization equality test failed without running its tests and recording each failure (exit {rc})")
        return hivemind_tavern.UNREPORTED
    if rc != 0 or unresolved:
        return hivemind_tavern.TESTS_FAILED
    return 0


def main(out: str, selectors: list[str]) -> int:
    os.makedirs(out, exist_ok=True)
    if selectors:
        targets, unresolved = resolve_selectors(selectors)
        if unresolved:
            print(f"selectors naming no test of {TESTS}: {' '.join(unresolved)}")
            hivemind_tavern.write_unresolved_report(out, unresolved, STEP, TESTS)
        if not targets:
            return hivemind_tavern.TESTS_FAILED
    else:
        targets, unresolved = [TESTS], []
    if hivemind_tavern.provider_address() is None:
        print(hivemind_tavern.NO_PROVIDER)
        return hivemind_tavern.SKIP
    try:
        wait = _seed_wait()
    except ValueError as err:
        print(err)
        return hivemind_tavern.UNREPORTED
    with open(os.path.join(hivemind_tavern.ROOT, PATCHLEVEL_SQL), encoding="utf-8") as handle:
        patchlevel_sql = handle.read()
    clone = hivemind_tavern.clone_fixture(STEP, lambda miss: _on_revision_miss(miss, wait, patchlevel_sql))
    if isinstance(clone, int):
        if clone == hivemind_tavern.SKIP:
            print("the finalization suite is required, so a shared hivemind that cannot serve it fails it (see above)")
            return hivemind_tavern.UNREPORTED
        return clone
    upgrade_refused = None
    try:
        if clone.template.revision != hivemind_tavern.shared_fixture.revision(patchlevel_sql):
            upgrade_refused = _upgrade_clone(clone)
        if upgrade_refused is None:
            rc = _run_tests(clone.url, targets, out)
    finally:
        hivemind_tavern.drop_clone(clone)
    if upgrade_refused is not None:
        print(upgrade_refused)
        return hivemind_tavern.UNREPORTED
    status = run_status(out, rc, unresolved)
    if status == 0:
        print(f"the finalization equality test passed against {clone.template.database}")
    return status


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(f"usage: {sys.argv[0]} OUT_DIR [SELECTOR...]")
    try:
        sys.exit(main(sys.argv[1], sys.argv[2:]))
    except hivemind_tavern.ProviderError as err:
        print(f"shared hivemind service: {err}")
        sys.exit(hivemind_tavern.UNREPORTED)
    except Exception:
        traceback.print_exc(file=sys.stdout)
        print("finalization step crashed; see the traceback above")
        sys.exit(hivemind_tavern.UNREPORTED)
