# hivemind under AIDEV

AIDEV verifies changes to this repository through the slots in `project.yaml`,
integrates them into `aidev/integration`, and people merge that into `develop`
through merge requests (as in hive/HAfAH and hive/haf). GitLab CI doesn't run for
AIDEV branches (`ai/*`, `session/*`, pushes to `aidev/integration`); see
`.gitlab-ci.yml` `workflow:`.

## Suites

`.aidev/run-checks.sh <suite> <step>...` runs the named steps and writes
`test-results/<suite>/junit.xml`, one test case per step, with the step's log tail as
the failure body. `unit` also writes one case per test (`unit.xml`), `api-smoke` one
per call (`api-smoke.xml`), `tavern` one report per tavern group (`tavern-<group>.xml`),
`finalization-small` and `finalization` one case per test (`finalization-small.xml`,
`finalization.xml`).
A step that exits 77 is recorded as skipped, with the last line it printed as the reason:
its precondition belongs to the host environment, not to the change. Which cases skip
is each step's own: `tavern` skips without a fixture of the tree's schema revision,
`finalization` only without a shared hivemind provider (see
[The finalization equality test](#the-finalization-equality-test)).

| Step | What |
|---|---|
| `unit` | pytest on `tests/utils` and `tests/steem`, those that exist (the Makefile's `test-utils` / `test-steem`), run from a scratch directory with `hive` imported from the checkout |
| `ruff` | `ruff check` and `ruff format --check` on `hive/`, `tests/` and `scripts/` with `pyproject.toml`'s configuration (ruff pinned in the image), excluding the `tests/tests_api` submodule |
| `install` | into the stack's HAF database as `haf_admin`, the way the hivemind image's `setup --with-apps` does it: `scripts/setup_postgres.sh`, the `reputation_tracker` and `hafah` submodules' `install_app.sh`, `scripts/install_app.sh`, then `hive build_schema` from this checkout; passes when `hivemind_endpoints` has functions, none of them VOLATILE (PostgREST would run a call to one read-write), and `home()` answers as `hivemind_user` inside `BEGIN READ ONLY` (`.aidev/endpoint_volatility_check.sql`), and, on a HAF with hive/haf#348, the `hivemind` role holds no `TRUNCATE`, `REFERENCES` or `TRIGGER` on HAF's control tables (`.aidev/haf_control_table_privileges_check.sql`; skipped with a printed reason on an older HAF, whose `hive_applications_group` still holds `TRUNCATE` on `hafd.contexts`); and, on a HAF with the application registry (hive/haf#341), that hivemind is registered as `hivemind` (its lock name) and not as `hivemind_app` (`.aidev/app_registry_check.sql`), that a re-run of `hive build_schema` keeps a paused registration paused, and that with a planted `hivemind_app` row holding its context `hive build_schema` exits non-zero naming the row and leaves it unchanged |
| `reinstall` | `scripts/uninstall_app.sh`, then the hivemind half of `install` again |
| `mock-wrapper` | `.aidev/app_next_block_wrapper_check.sql`: applies `scripts/ci/wrapper_for_app_next_block.sql` (which `scripts/ci/add-mocks-to-db.sh` applies in CI's `sync` and the shared hivemind's seed) twice to the stack's HAF, in a transaction it rolls back, and checks that the 3-argument `hive.app_next_block` delegates to `app_next_block_haf`, that re-applying changes nothing, the 4999979 cap with HAF's range stubbed, and that `hive.get_estimated_hive_head_block` returns `hive.get_irreversible_head_block()` with HAF's original kept as `get_estimated_hive_head_block_haf` and its EXECUTE grants matched |
| `api-smoke` | `.aidev/hivemind_smoke.py`: PostgREST over the installed schema (as `scripts/start_postgrest.sh` starts it), then JSON-RPC calls to `/rpc/home` (`hive`, `condenser_api`, `follow_api`, `tags_api`, `bridge`, unknown API / method) and `GET /rpc/get_sync_status`, each checked against the shape an empty chain answers with, then the psql scripts of its `SQL_TESTS`; a script still running after `SQL_TEST_TIMEOUT_S` fails with what its backend waited on and who blocked it, and is terminated. A failing script's case carries its psql output and how psql ended (its exit code, or the signal that killed it and whether the container's memory cgroup did) as its failure text (`sql/<script>.log`). Each case's line in `api-smoke.log` and row in `api-smoke.tsv` is flushed as it completes, and a script's `run` line before it starts, so a killed run names the case it was in |
| `tavern` | `.aidev/hivemind_tavern.py`: CI's tavern API suite against a per-run clone of the shared synced hivemind, with this tree's PostgREST SQL reloaded into it; see [The `tavern` step](#the-tavern-step) |
| `finalization-small` | `tests/finalization/test_finalization_equality.py` on the small fixture it builds in the stack's installed hivemind; see [The finalization equality test](#the-finalization-equality-test) |
| `finalization` | `.aidev/hivemind_finalization.py`: the same test on a per-run clone of the shared hivemind of its own, only for a change to the finalization; see [The finalization equality test](#the-finalization-equality-test) |
| `catch-up` | `.aidev/hivemind_catchup.py`: MASSIVE_WITH_INDEXES batches on a finalized hivemind, compared with a direct sync, on clones of the shared hivemind, only for a change to the synced data; see [The catch-up sync check](#the-catch-up-sync-check) |

The install steps copy `scripts/`, `reputation_tracker/` and `hafah/` to a scratch
directory and write the submodules' `scripts/set_version_in_sql.pgsql` there
(`git rev-parse HEAD`, or `aidev` when the checkout has no usable git), because a
workflow checkout may have no `.git`. When the checkout has no `hive/_version.py`
(generated by versioningit at `pip install` time, gitignored) the checks write one.

An empty HAF has never seen hived, so the install steps first call
`hive.initialize_extension_data()`, which is what hived does when it first connects. It
fills `hafd.events_queue` and `hafd.hive_state`. Without `events_queue`,
`hive.is_instance_ready()` is false and hivemind's API refuses with "HAF instance is not ready"
(`get_sync_status`, which the smoke test waits on). A HAF older than hive/haf#354 also
needed `hive_state` filled, or `hive.app_register_table` skipped `hive_rowid` and
reputation_tracker's install failed with `child table is missing column "hive_rowid"`; the
pinned `bd170b60` includes #354, so only the `events_queue` reason remains.

| Slot | Steps | HAF stack |
|---|---|---|
| quick | unit, ruff | no |
| coverage | unit | no |
| full | `checks`: unit, ruff, install, reinstall, mock-wrapper, api-smoke, finalization-small, tavern; beside it `finalization`: finalization and `catch_up`: catch-up; then `db_shape` (see [The mainnet shape](#the-mainnet-shape-performanceshape-performancequeries)) | yes, and the shared hivemind |
| canary | unit, ruff, install, reinstall, mock-wrapper, api-smoke | yes |
| baseline | install, reinstall, api-smoke | yes |

`static` and `system` are unbound: AIDEV runs neither for a project.

`full`'s `checks` and `finalization` suites each declare their `timeout`, sized for a
loaded host, rather than taking the load-scaled default. A suite after `checks` gets
only what the `run_full_tests` activity has left (at most 2100 s for all of them), so
`finalization` is `concurrent: true`: it starts with the slot and runs beside `checks`
under a wall of its own. `checks` declares 1800 s: on session24 its tavern groups
alone outran a 15-minute wall (`rest_api_equivalence`, 43 s on steem-3, was at 79 %
after 6 minutes). `finalization` declares the 2100 s ceiling: on the 5M fixture with
four tests the module took 1517 s on its own on session24 (setup and serial run 460 s,
the parallel run and comparison 640 s, the planted defects 417 s), and ran past 19
minutes beside the tavern groups on steem-3; with the planted defects on the shared
setup, 1147 s (469 s, 579 s and 99 s). Counting the seed wait, `run_full_tests` took
up to about an hour more with it (1952–3685 s for #546 and #547), so it runs only for a
change to the finalization; `finalization-small`, in `checks`, takes seconds. With the
stop-and-rerun and rescore hand-over tests the module grew to 2114 s on steem-13 (#564),
and timed out at 2100 s once. Those tests check logic the small fixture covers, so at 5M
they are skipped, which leaves about 1390 s (setup and serial run 433 s, the two parallel
runs 437 s and 435 s, the planted defects 84 s): 66 % of the wall, and with the 240 s
seed wait under 80 % of it. While the module runs, `finalization-progress.xml` holds a
case for each test that has ended and the running one as an error
(`.aidev/junit_progress.py`), so a run the wall cuts reports where it was; pytest
removes it when the run ends on its own, `finalization.xml` then holding every case.

Not covered yet: the python API client tests and the benchmarks. They stay in GitLab CI.

## Re-runs and the quarantine ledger

aidev reads every `.xml` under a suite's `artifacts:`, so a failing test is reported
once, under its own id: a step that exits 1 and whose per-test report (`unit.xml`,
`api-smoke.xml`, `tavern-*.xml`) records the failure is written *skipped* in
`junit.xml`, pointing at that report (`.aidev/junit_cases.py`). Exit 1 is how those
steps say every failure is in their report, so `hivemind_tavern.py` exits 1 only
when each failing group ran its tests (its runner exited 1) and recorded the failures.
Anything else exits 2: a group that crashed, failed to collect (its report then holds
one `<error>` case, no test of the group having run) or recorded nothing, a setup
error, the provider refusing, an uncaught exception. A step that fails any other
way, or writes no report, still fails as itself and blocks, as do `ruff` and the
install steps.

The ids are the junit's: `tests/utils/test_x.py::test_y` (unit),
`bridge_api_patterns.get_post.foo.tavern.yaml::Hivemind` (tavern: pytest's dotted
classname and the file's `test_name`), `rest_api_paging/test_paging.py::test_z`
(the plain Python tavern groups), `api-smoke::<call>`,
`tests/finalization/test_finalization_equality.py::test_z` (finalization-small in `checks`,
finalization in `finalization`: the same ids in two suites). The suites declare
`honor_quarantine: true`, so an id in `.aidev/known_failures.txt` (`aidev test
quarantine <id> --reason "see #N"`) is pardoned with its tracking issue named.

`rerun:` lets aidev's isolation re-run, same-SHA flake detector, causality check and
repeat-new-tests re-run failing ids through the wrapper:

    .aidev/run-checks.sh full unit tavern --rerun <id-or-file>...

It runs only the named tests, through the listed steps owning them (a `.py` under
`tests/utils`, `tests/steem` or `tests/ci` is `unit`'s, an `api-smoke::<call>` id
`api-smoke`'s, anything under `tests/finalization/` `finalization-small`'s when the
suite lists it, else `finalization`'s, anything else `tavern`'s), and reports to
`test-results/<suite>/rerun/<n>/`, leaving the run's own reports intact. An
`api-smoke` re-run makes only the named calls (`hivemind_smoke.py OUT CALL...`,
named as `hivemind_smoke.py --list` prints them), and a `finalization-small` re-run
runs only the named tests, after the `install` step, when the suite lists it, puts the
schema in the stack's database; it runs once for both.
A tavern id re-runs its whole file: titles repeat across files (`Hivemind`). The
wrapper maps the dotted classname back to the file by matching it against the
tree's files rather than turning dots into slashes, because a file name may hold a
dot (`get_following/ignore/bing.com.tavern.yaml`). A tavern re-run takes its own
clone of the shared hivemind. It exits 0 only when every named test ran and passed:
an id no listed step owns, a tavern file no SMOKETESTS group holds, or an owning
step that skips (no fixture, search-api without `pg_search`) fails it. A file whose
tests `-m "not postgrest_ignore"` all deselects has nothing to re-run and passes.
aidev's causality check reads a re-run report that does not name the id as the id
being absent on base, so new. An id naming no test of the tree is that verdict, the
way a test the change adds shows up on base: a unit node id pytest does not collect
(exit 4 or 5 on `--collect-only`) or an api-smoke call `--list` does not name is
not run and fails the re-run as the `rerun-absent` case of `junit.xml` (so does a
`finalization-small` node id pytest does not collect), and a
tavern selector no SMOKETESTS group holds
fails it as the `rerun-ids` case of `tavern-rerun-ids.xml`, written before the
provider is asked for anything; a finalization selector naming no file under
`tests/finalization/` does the same in `finalization-rerun-ids.xml`. An owning step exiting other than 0 or 1 (a skip,
a crash, a setup or collection error; for `api-smoke`, PostgREST not serving or
`install` failing first) reached no verdict: its own reports and `junit.xml` are
renamed `<name>.xml.no-verdict`, so with no report the non-zero exit reads as the
id failing on base. Another owning step's reports are kept.

Each rule's `file_pattern` accepts only what that slot's steps run, as ids and as
the changed files repeat-new-tests repeats: `quick` and `canary` the unit tests,
`full`'s `checks` also the tavern files under `tests/api_tests/hivemind/tavern/` (not
`tavern_full_sync/`) and the `rest_api_*` modules and, through `finalization-small`,
the modules of `tests/finalization/`; `full`'s `finalization` only the latter
(`.aidev/run-checks.sh full-finalization finalization --rerun <node id>`, on the 5M
fixture, never repeated as a new test). `full`'s `checks`, `canary` and
`baseline`, which run `api-smoke`, also re-run its ids; an `api-smoke` id names a
call rather than a file, so that rule declares no `files:` and repeat-new-tests
repeats no changed file through it. A failing step (`install`, `ruff`, a crash)
has no rule and blocks unless quarantined.

## The `tavern` step

`full` runs CI's tavern API suite (`tests/api_tests/hivemind/tavern/`) against the
[shared synced hivemind](#the-shared-synced-hivemind-sandboxsharedhivemind), which
`sandbox.external` names `hivemind` (`AIDEV_EXTERNAL_HIVEMIND_HOST` / `_PORT`).
`.aidev/hivemind_tavern.py`:

1. reads the tree's key (`shared-hivemind/shared_fixture.py`):
   - its **schema revision**: the last quoted 40-hex hash in
     `hive/db/sql_scripts/upgrade/update_db_patchlevel.sql`, the key CI's
     POSTGREST_ONLY path greps;
   - its **sync recipe**: a SHA-256 over the git blob ids of the tracked files that
     decide what a seed syncs besides the schema, as they are on disk
     (`scripts/ci/add-mocks-to-db.sh`, `scripts/ci/wrapper_for_app_next_block.sql`,
     `mock_data/`, `hive/indexer/`, `hive/utils/`, `hive/db/`,
     `scripts/install_app.sh` / `.sql`, `scripts/setup_postgres.sh`,
     `.aidev/shared-hivemind/seed.sh`), the `reputation_tracker` and `hafah`
     commits the tree pins, and `HAF_FIXTURE_COMMIT` from `project.yaml`.
     `hive/db/sql_scripts/postgrest/` and `endpoints/` (CI's
     `POSTGREST_ONLY_PATTERNS`) are left out: step 3 reloads them;
2. skips by name when the provider's clone API predates sync recipes (`serve.sh`
   installs `admin.sql` only when the service starts), else lists the provider's
   templates (`hivemind_shared.health()`, newest first) and
   takes the one seeded for both. **On a recipe miss** (the mocks, the indexer or an
   app moved without a patch-level bump) it calls
   `hivemind_shared.request_seed(<revision>, <recipe>, <HEAD commit>)` and uses the
   newest template of the revision instead, printing
   `advisory: no hivemind fixture for sync recipe <recipe> of schema revision <rev>;
   using <template>, synced by recipe <other>; seeding requested`. Its data is
   schema-compatible, so the run goes on, but a pattern that depends on what the
   recipe changed may disagree with CI's. **On a revision miss** (a schema or
   indexer change that bumped the patch level) it requests the seed the same way and
   skips with `no hivemind fixture for schema revision <rev>; seeding requested`.
   Either request is sent only when HEAD's committed tree yields the same revision
   and recipe as the working tree; with uncommitted edits to the schema or a recipe
   file the step prints that no seed was requested, the miss line ends
   `seeding not requested (the tree's schema or sync recipe is uncommitted)`, and the
   fixture is seeded once the change is committed and its gate runs.
   A missing fixture never fails the `tavern` step (the `finalization` step, which
   is required when it runs, handles it otherwise; see below). The next run after the seed finishes
   (about 15–20 minutes) has it. The seed fetches that commit from GitLab, so it
   succeeds only for a pushed commit whose patch level yields the revision and whose
   recipe is the requested one; otherwise the request is marked `failed` in
   `hivemind_shared.seed_requests`;
3. clones it (`clone_run_database('tavern-<UTC time>-<random>', <revision>, <its recipe>)`) and
   reloads the tree's PostgREST SQL into the clone as `hivemind` with
   `scripts/ci/reload-postgrest-functions.sh` (what CI's POSTGREST_ONLY path does),
   so query changes are tested without a re-sync; any script that fails to load fails
   the step. The reload skips the admin-level scripts (`--skip-admin-scripts`;
   `schema.py`'s `_setup_admin_runtime_code`, plpython3u), since only a superuser may
   create them. The step then installs the tree's copy through the provider,
   `install_admin_script('<run id>', <script>)`, which runs it as `haf_admin` in that
   run's database. On a provider whose clone API predates it, the step says so and
   runs without them and skips search-api;
4. serves the clone with PostgREST as `scripts/start_postgrest.sh` does, with
   `PGRST_DB_ROOT_SPEC=home` standing in for the postgrest-rewriter's `/` → `/rpc/home`,
   and puts `.aidev/hivemind_rewriter.py` in front of it for `rest_api_rewriter`
   (`HIVEMIND_REWRITER_ADDRESS`/`PORT`). The runtime image has no nginx, so that module
   interprets `rewrite_rules.conf` as the rewriter image's nginx applies it (rules in
   file order, first match, `break`), after stripping the `/hivemind-api` prefix the API
   node strips, and sends a GET of a `/rpc/` function on as the form-encoded POST the
   template's `rewrite_by_lua_block` makes of it, PostgREST's reserved parameters
   (`limit`, `offset`, `order`, `select`, ...) left in its query string; CI's `e2e_benchmark_on_postgrest` runs the rewriter image itself;
5. runs every group of `.gitlab-ci.yml`'s `SMOKETESTS` list (read from that file,
   in its order) as `scripts/ci/start-api-smoketest.sh` does in
   `e2e_benchmark_on_postgrest`: `-m "not postgrest_ignore" --dist loadfile`, with
   `HIVEMIND_TAVERN_WORKERS` workers (default 4), on the runtime image's pytest and
   tavern, the versions CI's docker-builder runs. As in CI, `search-api_patterns` counts like
   every other group when the clone has the `pg_search` extension, and is not run,
   printing `skip search-api_patterns (<reason naming pg_search>)`, when it has none;
   the other groups then get that reason as `HIVEMIND_SKIP_SEARCH` and skip their
   own search-api tests;
6. moves the `.out.json` files tavern writes next to the patterns to
   `test-results/full/tavern-out/` and drops the clone, also when the run fails. A
   clone a killed run leaves behind is reaped after 6 hours.

### The finalization equality test

`tests/finalization/test_finalization_equality.py` puts the finalization's inputs of
the database it is given back to their pre-finalization state, runs the post-sync
finalization serially (CLUSTER, the one-range recompute, BM25 after it) and as
`DbState` runs it now (the index phase CLUSTERing and vacuuming hive_votes beside the
BM25 build, the recompute over post id ranges on 4 connections), and requires the same
hive_posts, hive_votes and its ordering mark, feed cache, notifications and valid
indexes. Planted defects (one recompute with a range dropped and another applied
twice, the hive_votes ordering without its CLUSTER, a BM25 index built before the
batch, the reputation rescore handed over to live sync) share the one setup and serial
run and must be caught. It rewrites hive_votes, hive_posts and the caches, so each
step gives it a database nobody else reads. Two steps run it:

- **`finalization-small`**, in `full`'s `checks` after `api-smoke`, for every change.
  The test builds `tests/finalization/small_fixture.sql` in the hivemind `install`
  and `reinstall` left in the stack's HAF testnet (`HIVEMIND_FINALIZATION_SMALL_DB_URL`
  names it): 3,000 posts, about 6,000 votes, the replies' notifications, reblogs,
  mutes and reputations, derived from the post id so every run builds the same rows,
  and made to cover what the test guards (every recompute range starting and ending
  on a stale post, replies across ranges, votes in an order unrelated to post order,
  the last batch's new and replaced bodies, scores to rescore and to cut). The module
  takes about 4 s and writes `finalization-small.xml`. It needs no shared hivemind,
  so it runs on every host the stack runs on. Without an installed hivemind it fails
  as itself.
- **`finalization`**, `full`'s suite of its own (`.aidev/run-checks.sh
  full-finalization finalization`, reports in `test-results/full-finalization/`), on
  the 5M fixture, through `.aidev/hivemind_finalization.py`: a clone of its own of the
  template the `tavern` step would take (steps 1–3 above, run id `finalization-…`,
  without the PostgREST reload, which the test reads nothing of), dropped when the
  run ends, also when it fails. `finalization-tests.log` ends with pytest's
  `--durations` table. A re-run takes its node ids
  (`tests/finalization/<module>.py[::<test>]`).

The 5M run adds the scale, which only a change to the finalization can move. So the
`finalization` step runs it only for a change touching one of `FINALIZATION_INPUTS`,
defined in `.aidev/run-checks.sh` and nowhere else: `hive/db/db_state.py`,
`hive/indexer/sync.py`, `hive/db/schema.py`, the finalization SQL
(`update_posts_rshares.sql`, `reputation_notification_scores.sql`,
`update_feed_cache.sql`, `clear_muted_notifications.sql`,
`schema/register_indexes.sql`), `tests/finalization/` and
`.aidev/hivemind_finalization.py`. It reads the change from what the gate gives
every suite: `AIDEV_BASE_REF` and the list `AIDEV_CHANGED_FILES_FILE` names (a
deleted path counts). For any other change it runs nothing and passes as the case
`finalization-not-applicable` of `junit.xml`, its output naming the base and how many
paths changed: not a skip, and no case `finalization`. Without that context (a run by
hand, a gate that could not list the change) and in a re-run, it runs.

When it runs the step is required, so unlike the `tavern` step it does not skip without a
template of the tree's schema revision: the change most likely to break the
finalization is the one that bumps the revision, which has no seed yet. After
requesting the seed (step 2 above) it:

1. waits for it: it polls `hivemind_shared.health()` every 30 s, printing
   `waiting for the seed of schema revision <rev> (<request state>, <n>s left)`, for up
   to `HIVEMIND_FINALIZATION_SEED_WAIT` seconds (default 240: the test takes
   about 1390 s of the 2100 s wall), and runs on the template once it is listed. It
   stops waiting when the request is marked `failed`, and does not wait when no seed
   was requested (uncommitted schema or recipe edits). A seed takes 15–20 minutes, so
   the wait mostly helps a seed already under way;
2. else takes the newest template of a revision the tree's patch level lists before
   its own (`shared_fixture.upgradable_template`; another branch's revision never
   stands in), printing `advisory: no hivemind fixture for schema revision <rev>; using
   <template> of schema revision <old>, upgraded with the tree's upgrade scripts`, and
   upgrades the clone as `hive upgrade_schema` does: `install_app.sql`'s database
   settings (a clone does not copy them), then `upgrade_table_schema.sql`,
   `upgrade_runtime_migration.sql` and `postgres_handle_view_changes.sql`, each run as
   `haf_admin` through `install_admin_script`. Only the tables are upgraded: the test
   loads the finalization SQL it tests from the tree. When a script refuses (a change
   that needs a resync, such as the account renumbering), the suite fails with `the
   schema difference from <old> does not allow running on <template>: …`;
3. else fails with `no hivemind fixture to run the finalization equality test on: …`,
   naming whether the seed was requested.

Each of these failures exits 2, so the gate counts the suite failed, never passed with
no test run. A provider whose clone API predates sync recipes fails it the same way.
The one skip (77) is where the test cannot apply on the host at all: no shared
hivemind provider configured (`AIDEV_EXTERNAL_HIVEMIND_HOST`/`PORT` unset).

**Adding or refreshing a pattern.** Write the `.tavern.yaml` and a first
`.pat.json` (or change the SQL), run `aidev test run --slot full`, and read the
actual response from `test-results/full/tavern-out/<group>/…/<test>.out.json`. When
it is right, copy it over the `.pat.json`. Run the slot again: the group's
`tavern-<group>.xml` must pass. The clone holds CI's data (5M blocks, the mocks,
sync to 5000024), so patterns produced this way match CI's `e2e_benchmark_on_postgrest`.
A change that alters synced data gets a fixture only once the commit bumping the
patch level is pushed. Until then the `tavern` step skips by name, and CI's sync job is the check.

### Positive tavern patterns

A worker can't produce the values of a new positive pattern: they come from CI's
mock-data database. It commits the new `*.tavern.yaml` with a `{}` placeholder
`.pat.json` and names those tests in its summary. After the workflow, an operator with
`GITLAB_TOKEN` and push access runs `scripts/ci/generate_patterns.py` (see `CLAUDE.md`,
"Tests that need real data"): it pushes the commit to a scratch branch
`patterns/<shortsha>` with `-o ci.skip` (AIDEV's `ai/*` and `session/*` branches run no
pipeline), runs a pipeline on a cached sync (`POSTGREST_ONLY_CHANGE=true`,
`AUTO_SKIP_SYNC=false`), copies the `.out.json` files of `e2e_benchmark_on_postgrest`'s
artifacts to the placeholders, prints a summary per test, and deletes the branch.
`--dry-run` prints the branch, variables and tests without pushing. Check the values
against independent data before committing them. If the operator step isn't available,
the worker files a follow-up issue for the patterns.

### The catch-up sync check

An initial sync (no massive sync completed yet) runs MASSIVE_WITHOUT_INDEXES down to 101
blocks from the head, then live, and every sync of the other steps, and of the
fixture's seed, is one. So none of them runs a MASSIVE_WITH_INDEXES batch: not the
hive_votes indexes the switch builds, not the votes lane's incremental rshares update
(`Blocks._run_votes_and_payouts`), which a catch-up's finalization does not redo.
Production runs them on every catch-up of 101 blocks to 2M blocks.

The `catch-up` step, `full`'s suite `catch_up` (`.aidev/run-checks.sh full-catch-up
catch-up`, reports in `test-results/full-catch-up/`), runs them through
`.aidev/hivemind_catchup.py`:

1. it takes two clones of the template the `tavern` step would take (run ids
   `catch-up-reference-…` and `catch-up-…`; with no template of the tree's schema
   revision, the newest template, as only its HAF replay and reputation tracker are
   used). In each it removes hivemind's context and schema, as `scripts/ci/hive-sync.sh`
   does, and sets the schema up again from the tree as `hive build_schema` does, its
   `plpython3u` functions as `haf_admin` through `install_admin_script` (a clone admits
   no `haf_admin` session);
2. it syncs the reference straight to block 3020000 and then the catch-up to
   3010000: initial syncs, which `--test-max-block` finalizes, giving the catch-up's
   context the catch-up stages. The step's syncs run one at a time, with small pools
   (`SYNC_POOL_FLAGS`): one sync holds at most about 42 connections, at its index
   restore, so the step fits the fixture server's 97 non-superuser slots beside the
   other `concurrent` suites (the script's docstring counts them); two side by side
   with the default pools held about 96 and ran out of slots;
3. it syncs the catch-up on to 3020000. HAF's head, 5000024, is less than 2M blocks
   ahead, so the catch-up stages give it MASSIVE_WITH_INDEXES: 10 batches of 1000
   blocks, then the catch-up's finalization. HAF analyzes a context's stages again only
   when the range its last analysis covered ends (`hive.is_stages_analyze_required`),
   and the initial sync's covered up to the head, past where `--test-max-block` stopped
   it. So the step first ends that range at the context's last batch (`update
   hafd.contexts set loop.end_block_range = (loop).current_batch_end`, as the context's
   owner); without it the catch-up carries on in MASSIVE_WITHOUT_INDEXES. The stages
   themselves are the ones sync sets: nothing in the conf or the stages is lowered for
   the check. Its log must show batches in MASSIVE_WITH_INDEXES (`[PHASE-SUMMARY]`
   lines after `Switched to \`MASSIVE_WITH_INDEXES\` mode`);
4. it compares each post's (author, permlink, counter_deleted) rshares, votes, hot and
   trending scores, `children` and payout columns (`COMPARED`) in both clones, by
   digests of 256 buckets, and prints the first differing posts and columns. Two
   exceptions, where only one path maintains a column and no reader reads it
   (`_EXPRESSIONS`): a deleted version's (`counter_deleted > 0`) vote aggregates and
   scores stay as they were at its deletion, which a catch-up computed before it and
   an initial sync's recompute, skipping deleted versions, never does; and a paid-out
   post's hot and trending scores stay as its last rshares update wrote them, as the
   payouts phase sets `is_paidout` without zeroing them, while the direct sync's
   recompute zeroes them. Deleted versions are hidden, and the ranked lists read only
   posts not paid out.

The blocks are the lowest the stages allow: the syncs from scratch are most of the
step's time, and the 2016 chain grows heavy from 3.1M. They hold about 8 hours of the
chain's votes and payouts, none of the mocks (from 4998000) and no live block. The
syncs from scratch take 100000-block batches (`--massive-sync-batch-blocks`, which
changes no synced data): a batch pays its round trips to the provider whatever its
size, about 7.7 s from session24 to steem-3 across the sites' VPN.

The syncs' output is in `catch-up-reference.log`, `catch-up-first.log` and
`catch-up-catch-up.log`. A difference or no MASSIVE_WITH_INDEXES batch exits 1; a sync
that fails or stops short, the provider refusing or a crash exits 2; no provider
configured skips (77). One case in `junit.xml`, `catch-up`.

It costs two syncs from scratch to 3M, so like `finalization` it runs only for a
change touching one of `CATCH_UP_INPUTS` (`.aidev/run-checks.sh`): `hive/db/` less the reloaded
`sql_scripts/postgrest/` and `sql_scripts/endpoints/`, `hive/indexer/`, `hive/utils/`,
`mock_data/`, the install scripts, the mocks' scripts and `.aidev/hivemind_catchup.py`.
For any other it passes as the case `catch-up-not-applicable`; without the gate's change
context it runs.

## Quality evaluation

AIDEV's quality evaluation runs its own collectors except where `project.yaml`'s
`quality:` section declares the project's command for a stage. `typecheck` is declared:
`.aidev/mypy_sarif.py hive` runs mypy at its default strictness (unannotated functions
aren't checked, imports without stubs are ignored) and prints SARIF, because AIDEV's own
collector runs `mypy --strict` on every changed file, which no change to untyped code here
could pass. Findings on lines a change doesn't touch are advisory.

## Production-traffic replay (`performance.replay`)

`project.yaml`'s `performance.replay` declares what `aidev replay` (aidev
`docs/operations/traffic-replay.md`) replays of captured api.hive.blog traffic against a
synced mainnet haf_api_node: the capture, the methods hivemind serves (every one
`hive/db/sql_scripts/postgrest/utilities/get_api_method.sql` dispatches, plus
`rest:/hivemind-api/*`), the budgets, and the differences between builds that are intended
(`expected`, `rules`). It is in AIDEV's protected `performance` class: a change to it is
pending until approved.

The capture is the 2026-10-16 one taken between drone and haproxy on the hivemind backend
(`8d7e6cb7…`): 173,075 calls, of which the declared methods select all but one
(`condenser_api.get_discussions_by_promoted`, which hivemind doesn't dispatch). The 2025-11-22 haproxy capture (`583b0d0d…`) has no hivemind calls.
To see what the declared methods select from a capture:

```bash
aidev replay profile <capture digest> --methods "$(python3 -c 'import yaml; print(",".join(yaml.safe_load(open(".aidev/project.yaml"))["performance"]["replay"]["methods"]))')"
```

The target node isn't in this repository. Copy the `replay:` mapping into a file outside
it, add a `target:`, and pass the file with `--profile`. For steem-20:

```yaml
performance:
  replay:
    # … the mapping from .aidev/project.yaml, unchanged …
    target:
      host: steem-20.syncad.com
      compose_dir: /haf-pool/syncad/haf_api_node
      build_env: HIVEMIND_VERSION        # selects the hivemind, hivemind-install and rewriter images
      endpoint: http://127.0.0.1:17002   # hivemind-postgrest-rewriter, as seen from steem-20
      services: [hivemind-install, hivemind-block-processing, hivemind-postgrest-server, hivemind-postgrest-rewriter]
      freeze: {service: haf, env: ARGUMENTS, value: "--skip-hived"}
      database:
        container: haf-haf-1
        name: haf_block_log
        user: haf_admin
        schemas: [hivemind_app, hivemind_endpoints, hivemind_postgrest_utilities]
      rest_prefix: /hivemind-api         # only valid under target:
```

A correctness pass of `develop` against `aidev/integration`, one request per distinct call:

```bash
aidev replay ab --base <develop sha> --candidate <aidev/integration sha> --unique --profile <target file>
```

Both builds must be published as `registry.gitlab.syncad.com/hive/hivemind:<sha>` and
`…/hivemind/postgrest-rewriter:<sha>`: steem-20's `.env` sets
`HIVE_API_NODE_REGISTRY=registry.gitlab.syncad.com/hive`. `replay ab` refuses a node whose running images differ from
what `.env` recreates. On 2026-10-23 steem-20 ran `b2468ef2` while its `.env` said
`HIVEMIND_VERSION=b64e31e4`. Freezing recreates HAF, so every app on the node loses its
database twice and stops advancing until the restore has caught up.

### REST against JSON-RPC (`pairs`)

`performance.replay.pairs` maps each REST endpoint that wraps a JSON-RPC method to that
method, as `MAPPINGS` in `tests/api_tests/hivemind/tavern/rest_checks/equivalence.py` does.
`aidev replay pairs` sends every captured call of those methods to one node twice, as
JSON-RPC and as the REST GET, and reports the calls whose two answers differ. The node must
run a hivemind build that has the REST endpoints. It doesn't need freezing, but an idle or
frozen node gives fewer spurious differences:

```bash
aidev replay pairs --unique --profile <target file>
```

The report has one line per pair: calls compared, equal, differing and skipped. Each pair's
skip reasons follow its line. `unmapped:0` is a call in a params form the pair doesn't
map, such as a positional `bridge.get_post`. `missing:…` is a call without a value the REST
path needs. `unmapped:<argument>` is an argument with no REST parameter. Up to three
samples per pair follow, each showing both answers at their first difference.

A list method's `null` result is a REST `[]` (no rows) by design (#383). So every pair whose
endpoint returns rows (`SETOF JSONB` through `rest_json_rpc_rows`) declares
`empty_equivalents: [null, []]`, and such a call counts as equal. It is reported apart, as an
`equal N (of which M by empty_equivalents)` line under the pair. The single-object pairs
(`post`, `account-profile`, `community`) declare none, so `null` against `[]` still differs
there, as does `null` or `[]` against a non-empty answer. Any difference the report lists is a
defect: file it as an issue. Exit 0 means no call differs, 1 that
some do, and 2 that the check couldn't run.

On the pinned capture, `--unique` selects 66,883 calls. The pairs map 66,746 of them, and
the rest (positional `bridge.get_post` calls, `[{…}]`-wrapped `bridge.get_profile` and
`bridge.get_ranked_posts` calls, and `bridge.get_post` calls without an author) are skipped.
The capture has no `find_text` calls, so `search-posts` compares none.

## The mainnet shape (`performance.shape`, `performance.queries`)

The test databases are an empty HAF testnet and the 5M-block fixture; neither shows how a
statement plans against mainnet's 137M `hive_posts` rows or 130 GB `hive_votes`. aidev's
`aidev db shape` (aidev `docs/operations/db-shape.md`) loads a full-scale database's schema,
sizes and statistics, captured read-only, into an empty Postgres, so `EXPLAIN` picks the
production plan. Nothing is executed for its result: the shape's heaps are empty.

`performance.shape` pins one, captured from steem-20's `haf-haf-1` / `haf_block_log` at
block 111,151,349 on 2026-10-27, right after a full replay from an empty database: 629
relations, 5,032 GiB, `hivemind_app` and `reptracker_app` included, on HAF `17c8606f`. It
loads on `performance.shape.image`, the HAF image steem-20 runs (see "The shape's image"
below). `performance` is AIDEV's protected
class, so a change to the section is pending until approved, and every command below reads the
*approved* section.

**The check.** `full`'s `db_shape` suite runs `aidev db shape check` host-side (it drives
the host's Docker; the shape server is a container of its own) and writes
`test-results/db-shape-report.json`. For each declared query it installs the base tree's
code on one sparse copy of the shape and the candidate's on another, plans the query on both,
and reports the cost ratio and the plan diff. The suite is advisory and the section is
`mode: observe`: nothing blocks. The check runs only when the diff touches
`.aidev/project.yaml` or a path in `performance.inputs`, otherwise it reports `not
applicable` within seconds. With the shape already loaded it took 100–210 s on steem-13,
most of it the two copies and installs.

**Installing a tree's code** (`performance.shape.apply`): `.aidev/shape_apply.py` puts the
tree's SQL on the copy the way `hive upgrade_schema` puts it on an installed database:
`scripts/install_app.sql`, `perform_db_upgrade`'s scripts and the admin-level ones, then
`setup_runtime_code`'s as the `hivemind` role (`python3 .aidev/shape_apply.py --list` prints
them). It reads those lists from `hive/db/schema.py` and `postgrest/load_order.sql`, so a
script added there is applied too. The shape server has no network, so `hive build_schema`
can't connect: each script goes to `$AIDEV_DB_SHAPE_PSQL`. Before the scripts, the copy gets
back the source's owners, which a shape doesn't keep. Without them the scripts that
`SET ROLE hivemind` can't replace hivemind's objects or read `reptracker_app`. Then it gets
the one row of HAF's data the scripts read: `hivemind_app`'s `hafd.contexts` row (the
source's id, owner, base table and stages; its fork and event references left NULL, since
those rows aren't on a shape). `upgrade_table_schema.sql` registers indexes with
`hive.app_register_index_dependency('hivemind_app', …)`, which looks the context up by name
and raises without it. The HAF functions run unchanged, as in production. Left out, and
none of them changes a plan:

- `scripts/setup_postgres.sh` and `install_app.sh`'s role grants: they're cluster-wide, and
  the shape's roles and memberships are the source's.
- The `reputation_tracker` and `hafah` installs: they're other applications' code, and the
  shape has them at the versions steem-20 runs.
- The rows `setup_runtime_code` writes: the patch level (`upgrade/update_db_patchlevel.sql`)
  and `hive_state`. Also the HAF application registration. A shape's indexes hold their
  columns' extreme keys, so an insert there collides.

`aidev db shape apply` runs the install on a throwaway copy, in about 16 s plus the copy.

**When a compare can't install a tree** (`performance.shape.apply` fails for the base or the
candidate), the change's database analysis records the failure, with the failing script and
its error, and plans read-only against the shape instead (`aidev db shape plan`, `hypo`). Long
`EXPLAIN ANALYZE` runs on the production HAF host are no substitute: that host is shared, and
a heavy statement there competes with the HAF node and the applications it serves.
`payout_stats_view`, which `payout_stats_view.sql` recreates, plans as empty on the copies.

**The declared queries** come in two groups:

- The hottest API methods of the replay capture `performance.replay` names, by call
  frequency (`aidev replay profile`). There are 11 of them, 94% of its calls, and
  `get_account_posts` and `get_ranked_posts` are split by their two main sorts. Each is
  called through its `hivemind_endpoints` entry function with its most frequent real
  arguments, as a `nested` query, so every statement the call runs is compared. A shape has
  no rows, so a call would stop at its first guard (`Account … does not exist`). Each
  query's `setup` therefore inserts the rows its guards look up, with the source's ids, so
  the statements after the guard plan for real values. `session_replication_role = replica`
  skips the foreign keys, and the setup is rolled back after the call.
- Two reads of the initial-sync finalization (`recalculate_all_posts_votes_and_children`):
  the child-count `SELECT` it runs per depth level, and the `hive_votes` per-post
  aggregation its `UPDATE` reads.

`parameters` name the skewed columns: the thread for `get_discussion`, the author for
`get_account_posts`, the depth level. A parameter has to appear in the query's SQL, so the
call reads its argument from the stub row the value keys:
`(SELECT name FROM hivemind_app.hive_accounts WHERE id = ${account})`. The pinned capture
was taken without `--queries`, so it holds no value catalog. Until the next capture, each
query is planned once, at its `value`, and the check warns about it.

**While implementing**, `aidev db shape plan --sql … [--nested --setup …] [--candidate]`
shows a statement's plan at mainnet size, `compare` compares the base tree's plan with the
worktree's, `hypo --index "CREATE INDEX …"` tries an index without building it, and `apply`
checks that the tree's code installs. `explain --source` and `calibrate` run the queries on
steem-20 itself (`workflow_access`): read-only, at most two sessions at once.

**Re-capturing.** Run this on a host with ssh access to steem-20. It catalogues the declared
parameters' troublesome values and publishes the shape to the fleet store:

```bash
aidev db shape capture --host steem-20.syncad.com \
  --source-container haf-haf-1 --database haf_block_log --user haf_admin \
  --marker block_num="SELECT hive.app_get_irreversible_block()" \
  --queries .aidev/project.yaml
```

Pin the printed digest as `performance.shape.artifact`. Confirm it with
`aidev db shape load <digest> --image <performance.shape.image>`, which must print no
`PARTIAL` line, then with `aidev db shape apply`. Update the capture's description in the
comment above it.

**When to move the pin:**

- A change that adds or drops hivemind tables or indexes (`hive/db/sql_scripts/schema/`,
  `register_indexes.sql`, `upgrade/`) once it runs on steem-20. Until then the shape plans
  with the old set. `check` sizes a candidate's new indexes itself, so the change can be
  judged before the pin moves.
- A HAF version move on steem-20. Re-capture, and set `performance.shape.image` to a copy of
  the image `docker inspect haf-haf-1` names there (below).
- A replay or resync that changes the data's skew a lot.

**The shape's image** is a copy in hivemind's registry, like the HAF test stack's pins
(next section): hive/haf's expiration policy deleted the `hive/haf:17c8606f` image the shape
was captured on (#543), and with it the pinned digest. A shape server already built from it
kept working, but any host building one anew could not pull it. Today's pin is
`hive/hivemind/haf:v-haf-f0c7ace7@sha256:979b2faa…`, a byte-for-byte copy of
`hive/haf:f0c7ace7`, the HAF steem-20 ran then. The shape was not re-captured for it; the
db_shape suite shows whether it loads completely (no `PARTIAL` line). To move it, with
`<commit>` the image's 8-character HAF commit tag and its digest read from the registry or
from `docker inspect haf-haf-1` on steem-20:

```bash
GITLAB_TOKEN=... .aidev/copy_haf_image.py hive/haf <digest> hive/hivemind/haf v-haf-<commit>
```

and set `performance.shape.image` to the line it prints. Copy while hive/haf still has the
tag: after about a week of newer HAF images it is gone.

## The HAF test stack (`test-stack.compose.yml`)

One service, `haf`: the HAF testnet image for HAF commit `bd170b60`
(`bd170b6051b17d5f0feb805b0559f31b353eb3bb`, the tree HAF `develop` merged as `9659fdd3`),
started empty with the `sleep_infinity` maintenance script. The checks reach it as `haf`
on the stack's network. CI's `find_haf_image` tracks HAF `develop` (the
common-ci-configuration template's default `UPSTREAM_BRANCH`; hivemind no longer
overrides it), so the commit it resolves moves with HAF.

**Both HAF pins are copies in hivemind's own registry**, not hive/haf's images.
hive/haf's container expiration policy (`keep_n 5`, `older_than 7d`) keeps only tags
matching `(?:instance-v.+|haf_api_node|v.+|1\..+|master-.+|develop-.+|.*ubuntu.*)`, so a
commit tag such as `testnet:bd170b60` is deleted about a week after newer HAF images
exist, and with it the pinned digest: the full gate then failed to start its stack
(`manifest unknown`, #542). HAF has no release tag with a fixture-5m image, and the
policy is HAF's to set. So `copy_haf_image.py` copies each pinned image, byte for byte
(same digest, layers cross-repository mounted, nothing downloaded), to:

| Pin | Copied from | Copy |
|---|---|---|
| `test-stack.compose.yml` `haf` | `hive/haf/testnet:bd170b60` | `hive/hivemind/haf-testnet:v-haf-bd170b60@sha256:b4e243d6…` |
| `HAF_FIXTURE_COMMIT` / `_DIGEST` | `hive/haf/fixture-5m:bd170b6051b17d5f0feb805b0559f31b353eb3bb` | `hive/hivemind/haf-fixture-5m:v-haf-<HAF_FIXTURE_COMMIT>@<HAF_FIXTURE_DIGEST>` |

hive/hivemind's policy is the same shape (`keep_n 5`, `older_than 7d`, keep
`(instance-v.+|v.+|1\..+|master-.+|develop-.+|.*ubuntu.*|haf_api_node)`): a copy
survives only because its `v-haf-…` tag matches `v.+` (GitLab anchors the pattern to
the whole tag). Keep that prefix; `copy_haf_image.py` refuses a tag without it. The
fixture is pinned by the **full** commit: `shared-hivemind.compose.yml` builds the tag
from `HAF_FIXTURE_COMMIT`, and `cluster.sh` and the fixture recipe read it as 40 hex.
The full-commit fixture tag is an image index (`sha256:a6b0aac0…`) over the manifest
the short tag `fixture-5m:bd170b60` names (`sha256:be5ce62c…`); `HAF_FIXTURE_DIGEST`
is the index's.

**Re-pinning** (when CI's resolved HAF commit moves, or to take a HAF fix), both pins
together, to the same commit, which must still have both images in hive/haf:

1. Read the digests from the registry: `testnet:<commit, 8 chars>` and
   `fixture-5m:<full commit>`.
2. Copy both, with a token that can push to hive/hivemind's registry:

   ```bash
   GITLAB_TOKEN=... .aidev/copy_haf_image.py hive/haf/testnet <testnet digest> \
       hive/hivemind/haf-testnet v-haf-<commit, 8 chars>
   GITLAB_TOKEN=... .aidev/copy_haf_image.py hive/haf/fixture-5m <fixture digest> \
       hive/hivemind/haf-fixture-5m v-haf-<full commit>
   ```
3. Set the `haf` image here to the first line's output, and `HAF_FIXTURE_COMMIT` /
   `HAF_FIXTURE_DIGEST` in `project.yaml` to the second's commit and digest (see
   "Changing the HAF version" under the shared synced hivemind below).

The old commit's copies can stay: they cost only their tags.

To run the stack checks by hand (with the submodules checked out):

```bash
docker compose -p hivemind-checks -f .aidev/test-stack.compose.yml up -d --wait
docker run --rm --user "$(id -u):$(id -g)" --network hivemind-checks_default -v "$PWD:/w" -w /w \
    "$(grep -o 'registry[^"]*aidev-tests@sha256:[0-9a-f]*' .aidev/project.yaml)" \
    .aidev/run-checks.sh full unit install reinstall api-smoke
docker compose -p hivemind-checks -f .aidev/test-stack.compose.yml down -v
```

## The shared synced hivemind (`sandbox.shared.hivemind`)

A persistent PostgreSQL that holds HAF's 5M replay with hivemind installed, mocked
and synced the way CI's `sync` job does it. It keeps frozen templates keyed by
(hivemind schema revision, sync recipe) (see [The `tavern` step](#the-tavern-step))
and gives each test run, from any session, its own copy-on-write clone of one. It is declared under `sandbox.shared.hivemind` in `project.yaml`,
defined in `shared-hivemind.compose.yml` and implemented in `shared-hivemind/`,
modelled on hive/haf's `shared-haf` service. A dedicated session hosts it:

```bash
aidev session create hivemind-shared --host steem-13 --remote git@gitlab.syncad.com:hive/hivemind.git \
    --target-branch aidev/integration --shared-service hivemind
```

**Create it as soon as this declaration lands.** While no session serves
`hivemind/hivemind`, AIDEV refuses this project's slots that start a stack (`full`,
`canary`, `baseline`) as `service_stack_unavailable`, naming the provider. That is
never a failed test, but it is no verdict either. A remotely executed run reads the
declaration for every slot, so it refuses there too.

Consumers declare `sandbox.external: [{name: hivemind, provider: "hivemind/hivemind"}]`,
connect to `$AIDEV_EXTERNAL_HIVEMIND_HOST:$AIDEV_EXTERNAL_HIVEMIND_PORT` as
`hivemind_shared_consumer` (no password, no secret), and per run:

```sql
-- in database hivemind_shared
select * from hivemind_shared.health();  -- revision, recipe, template, HAF and hivemind commits, head block, live clones
select hivemind_shared.clone_run_database('<run id>', '<revision>', '<recipe>');
    -- returns run_<run id>, cloned from the newest template matching both; null = any
select hivemind_shared.install_admin_script('<run id>', '<script>');
    -- runs an admin-level script (plpython3u) as haf_admin in run_<run id>; refuses any other database
select hivemind_shared.drop_run_database('<run id>');                 -- when done
select hivemind_shared.request_seed('<revision>', '<recipe>', '<40-hex commit>');
    -- seeded | pending | seeding | done | failed
select * from hivemind_shared.seed_requests;                          -- what the seeder is doing, failures' log tails
```

A run id is 1-48 of `[a-z0-9_-]`, a recipe 64 hex digits
(`shared_fixture.py recipe tree <checkout> <HAF commit>`). `clone_run_database`
raises `no_data_found` when no template matches. A template seeded before the recipe
joined the key is listed with recipe `unrecorded`, which no tree matches. Inside `run_<id>` a run connects as `hivemind`, the role that
owns hivemind's schemas, to reload SQL and serve PostgREST.

**Access.** Over TCP only from the fleet's LAN, without a password, as on the shared
HAF: `hivemind_shared_consumer` reaches only `hivemind_shared` and `run_*` databases,
and `hivemind` only `run_*` databases. Consumers are trusted by source address: the
site LANs `192.168.3.0/24`, `192.168.5.0/24` and `192.168.6.0/24`; the inter-site VPN
`100.64.0.0/10`, which carries only fleet traffic between site gateways, so a consumer at
a site with no provider (PL) reaches one at another site (PL's hosts arrive as their
gateway's rewritten source, `100.64.0.10`); and `172.16.0.0/12` for connections
through docker's NAT. A consumer on the provider's own host reaches the published port
through docker's hairpin NAT and arrives as the gateway of the provider's compose
network, whose subnet is whatever the daemon's address pool gave it when the network was
created (steem-18's is `192.168.16.0/20`). So `start.sh` reads that gateway from the
container's default route on every start and trusts it as a `/32`
(`PG_ACCESS_HOST_GATEWAY`), rather than pinning the network's subnet, which would collide
between two providers on one host. hive/haf's shared HAF keeps its
own copy of the static list; change both together. The data is public chain data plus CI's mocks. `127.0.0.1` (trusted for
every role) is the `hivemind` container's own network namespace, shared only with
`seeder`. PostgreSQL's `pg_hba.conf` is written from `PG_ACCESS` and the gateway each
time the `hivemind` container starts, but `PG_ACCESS` is fixed when it is created, so a changed list reaches a provider only when it is recreated:
the hosting session does that when its tip moves a commit that changes this compose
file, but a worker that restarts adopts the container it finds running as it is. To
apply the checkout's list at once, stop the container on the provider's host
(`docker stop <compose project>-hivemind-1`, the project named by `docker ps`); the
session's next liveness tick, within a minute, brings it up again on the session tip.
That also moves the provider to the HAF commit the tip pins, which a first start
copies and freezes (up to 30 minutes) before templates are seeded again.

**How it works.** Three services:

- `cluster` (one-shot, the `hive/haf/fixture-5m:<commit>` image, as copied to
  `hive/hivemind/haf-fixture-5m:v-haf-<commit>`, for the HAF commit the test stack pins) refuses a data root that is not ZFS. On the first start of a
  HAF commit it copies the image's replayed cluster to
  `$HIVEMIND_SHARED_DATA_ROOT/<commit>/haf_db_store`, as hive/haf's `seed.sh` does.
- `hivemind` (same image) bind-mounts that directory at the image's own
  `haf_db_store` path. `start.sh` sets `file_copy_method = clone`. `serve.sh` installs
  the clone API (`admin.sql`) into `hivemind_shared` and, once per HAF commit, freezes
  `haf_template` from `haf_block_log`. It then reaps run databases older than
  `HIVEMIND_SHARED_RUN_TTL` (6 hours) every 5 minutes, along with `run_*` databases no
  run is registered for.
- `seeder` (this project's runtime image, which has hivemind's Python dependencies,
  psql and git) shares `hivemind`'s network namespace. `seeder.sh` takes pending
  `seed_requests` one at a time. Every 30 minutes it also requests a seed for the tips
  of `HIVEMIND_SHARED_SEED_REFS` (`develop aidev/integration`) by their revision and
  recipe (`shared_fixture.py recipe commit`), so they are seeded before anyone asks,
  also when only the recipe moved. `seed.sh <revision> <recipe> <commit>`:
  1. fetches that commit, with the `reputation_tracker` and `hafah` submodules, from
     `HIVEMIND_SHARED_REMOTE` (gitlab.syncad.com/hive/hivemind) and checks its patch
     level yields the revision and its recipe on `HAF_FIXTURE_COMMIT` is the recipe;
  2. clones `haf_template` into `seed_<revision>_<recipe, 12 hex>`;
  3. runs what CI's `sync` job runs (`docker/docker-compose-sync.yml`):
     `setup_postgres.sh`, the submodules' `install_app.sh`, `scripts/install_app.sh`,
     `scripts/ci/add-mocks-to-db.sh`, `hive build_schema`, then reputation_tracker's
     `process_blocks.sh` alongside
     `hive sync --test-max-block=5000024 --community-start-block 4998000 …`,
     with the same flags, from the fetched source;
  4. checks hivemind reached block 5000024, renames the database
     `hivemind_<revision>_<recipe, 12 hex>`, freezes it (`is_template`, no
     connections) and records it.

  CI's `ALTER SYSTEM` tuning (`fsync = off`, …) is left out: it would apply to a
  cluster serving live clones, and it changes no synced data. A failed seed is marked
  `failed` with its log tail and is retried only when a different commit is requested.

  **Retention.** Whenever it is idle, the seeder keeps the newest
  `HIVEMIND_SHARED_KEEP_TEMPLATES` (3) templates of each revision and drops the older
  ones that no registered run was cloned from (`shared_fixture.py retire`,
  `hivemind_shared.drop_template`); one still cloned from goes once its runs are
  dropped or reaped. A request whose template was retired is queued again by the next
  `request_seed` for it.

As for the shared HAF, the `shared-hivemind/` bind reads the checkout through
`${AIDEV_HOST_CHECKOUT}`, because compose runs in the session worker against the
host's daemon.

**Host setup (once, on steem-13).** The data root must be a dataset on a pool with
`feature@block_cloning` (ZFS 2.4+). No credential is provisioned.

```bash
sudo zfs create haf-pool/aidev-shared-hivemind       # mounted at /haf-pool/aidev-shared-hivemind
```

**Changing the HAF version.** Set `HAF_FIXTURE_COMMIT` and `HAF_FIXTURE_DIGEST` in
`sandbox.shared.hivemind.env` to the `hive/haf/fixture-5m` image of the commit
`test-stack.compose.yml` pins, copied to hivemind's registry first (see "The HAF test
stack") (hivemind's own HAF, which may differ from what hive/haf's
`sandbox.shared.haf` pins). The next
start copies that commit's cluster, and the seeder re-seeds the refs' revisions in it.
The old commit's directory under the data root can then be destroyed. **The seeder's
image** (`HIVEMIND_RUNTIME_IMAGE`) is a build of `runtime/Dockerfile`; see the next section.

## The test runtime image (`runtime/`)

The checks run in a container with your uid, built from `runtime/Dockerfile` on
common-ci-configuration's `python-test-tools:develop` (`environment.base` in
`project.yaml`, `follow: true`). That base is the image CI's tools come from: Python
3.14 on Ubuntu 26.04, `psql`, `postgrest` and every test and lint tool (pytest,
pytest-xdist, tavern, deepdiff, jsondiff, ruff, mypy, ...) at the versions of
common-ci-configuration's `docker-bake.hcl`. The Dockerfile adds only
`create_haf_app_role.sh` / `common.sh` from common-ci-configuration's develop (where
`scripts/setup_postgres.sh` looks before it downloads them) and `setup.cfg`'s
`install_requires`. Nothing in hivemind pins a tool version
(`tests/ci/test_tool_versions_unpinned.py`): when the base's tag moves, or the
Dockerfile or `setup.cfg` changes, AIDEV rebuilds the runtime on its next run, with no
commit here. `environment.image` is only the seed pin AIDEV reads before a slot
resolves, and never has to move.

The shared hivemind's seeder still runs a pinned build
(`sandbox.shared.hivemind.env.HIVEMIND_RUNTIME_IMAGE`); it uses hivemind's
dependencies, `psql` and `git`, no test tool. To refresh it:

```bash
.aidev/runtime/build.sh --push   # registry digest if aidev-<input hash> exists, else build + push
# put the printed repo@sha256:<digest> into sandbox.shared.hivemind.env.HIVEMIND_RUNTIME_IMAGE
```

To build through a pull-through registry cache near the build host, set
`AIDEV_IMAGE_CACHE_BY_REGION` to `region=host:port` pairs, e.g.
`eu=cache.example.org:5001,*=cache2.example.org:5001`: a pair applies when its region is
a label of the host's FQDN, and `*` applies to any other host. Unset, the image is built
straight from `registry.gitlab.syncad.com`.
