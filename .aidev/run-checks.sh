#!/usr/bin/env bash
# The step functions are called indirectly, through `step`.
# shellcheck disable=SC2317,SC2329
# The checks AIDEV's verification slots run (.aidev/project.yaml), as one junit
# report per suite: each named step is a test case, its log the failure body.
#
#   .aidev/run-checks.sh <suite> <step>... [--rerun <id>...]
#
#   - unit       pytest on tests/utils, tests/steem and tests/ci, those that exist (the
#                Makefile's test-utils / test-steem); one junit case per test in unit.xml
#   - ruff       `ruff check` and `ruff format --check` on hive/, tests/ and
#                scripts/, with the pyproject.toml configuration
#   - install    into the stack's HAF database (HIVEMIND_TEST_DB_HOST, default `haf`),
#                as the hivemind image's `setup --with-apps` does it:
#                scripts/setup_postgres.sh, the reputation_tracker and HAfAH
#                submodules' install_app.sh, scripts/install_app.sh, then
#                `hive build_schema` from this checkout, then checks hivemind's block
#                processing during an emulated keep-monotonic replay, in a transaction
#                rolled back: .aidev/early_block_processing_check.sql; that the prefetch of the
#                next massive batch stages what load_ops_staging stages, up to HAF's
#                consistent block: .aidev/ops_prefetch_check.sql; that 12 blocks as one
#                massive batch, as 3-block batches and one at a time give the same post ids
#                and notifications, mutes changing inside the batch:
#                .aidev/batch_order_check.sql; that massive sync, sequential or pipelined
#                and however its batches start, resolves follows to the accounts that exist
#                at the end of each action's block: .aidev/pipelined_follow_accounts_check.sql;
#                that registered accounts take HAF's account ids
#                and the pending-rewards endpoints read each account's own posts and votes:
#                .aidev/account_keyspace_check.sql; that pipelined massive sync's Stage A
#                (posts, community post ops) and Stage B (payouts, rshares) lock hive_posts
#                rows in id order and do not deadlock on shared posts, and that Stage B's
#                payouts defer a post Stage A holds instead of waiting for it and apply it
#                later to the same columns: .aidev/stage_lock_order_check.py; that two hivemind
#                processes loading the runtime code together both succeed, one waiting for the
#                other's lock, that two sessions running the grant script together both succeed,
#                and that the runtime code retries a GRANT conflicting with a session outside
#                hivemind: .aidev/runtime_code_race_check.py; that no function
#                in hivemind_endpoints is VOLATILE: .aidev/endpoint_volatility_check.sql; and that the
#                hivemind role holds no TRUNCATE, REFERENCES or TRIGGER on HAF's control
#                tables: .aidev/haf_control_table_privileges_check.sql; and that it is
#                registered in HAF's application registry as 'hivemind', refuses a row of its
#                context under the old name 'hivemind_app' and keeps a paused registration
#                over a re-install: .aidev/app_registry_check.sql; and, on a HAF with hive/haf#454,
#                that a held hivemind lock skips the install while its registry row is there and
#                not once the row is gone: check_unregistered_lock_reinstall; and, on the schema before
#                follows.follower_name, that sync refuses to start, an install locked out by a
#                lock holder fails naming it, and build_schema applies the table upgrade:
#                check_table_schema_upgrade; and that it refuses to upgrade a database of the
#                old account keyspace (hive_accounts.haf_id) and changes nothing:
#                check_account_keyspace_upgrade
#   - reinstall  scripts/uninstall_app.sh, then the hivemind half of install again
#   - mock-wrapper  scripts/ci/wrapper_for_app_next_block.sql applied twice to the
#                stack's HAF and checked, in a transaction rolled back:
#                .aidev/app_next_block_wrapper_check.sql
#   - api-smoke  PostgREST over the installed schema, JSON-RPC calls checked by
#                .aidev/hivemind_smoke.py; one junit case per call
#   - tavern     CI's tavern API suite against a clone of the shared synced hivemind
#                (sandbox.external hivemind), with this tree's PostgREST SQL reloaded
#                into it: .aidev/hivemind_tavern.py; one junit report per group
#   - finalization-small  the parallel post-sync finalization against the serial one on
#                the small fixture (tests/finalization/small_fixture.sql) the test builds in
#                the stack's installed hivemind, so after install or reinstall:
#                tests/finalization/test_finalization_equality.py; one junit case per test
#                in finalization-small.xml
#   - finalization  the same test on a clone of the shared synced hivemind of its own, run
#                by .aidev/hivemind_finalization.py; one junit case per test in
#                finalization.xml. Only for a change to FINALIZATION_INPUTS: for any other
#                change it runs nothing and passes as the case finalization-not-applicable,
#                which names why. Without the gate's change context (AIDEV_BASE_REF and
#                AIDEV_CHANGED_FILES_FILE, as in a run by hand) and in a re-run it runs.
#   - catch-up   on clones of the shared synced hivemind, a resync of this tree to block
#                3010000, finalized, then on to 3020000 through MASSIVE_WITH_INDEXES batches,
#                which an initial sync never runs, compared with a direct sync's posts'
#                rshares, children and payout columns: .aidev/hivemind_catchup.py. Only for
#                a change to CATCH_UP_INPUTS, else it passes as the case catch-up-not-applicable,
#                as finalization does.
#
# install, reinstall, mock-wrapper, api-smoke and finalization-small need the HAF stack
# (.aidev/test-stack.compose.yml), tavern, finalization and catch-up the shared hivemind service. A step exiting 77 is
# skipped, not failed: its precondition is the host environment's (tavern: no fixture for this tree's
# schema revision yet; tavern, finalization, catch-up: no shared hivemind provider configured);
# the last line it printed is the reason.
# Reports go to test-results/<suite>/: junit.xml (one case per step) plus
# unit.xml, api-smoke.xml, tavern-<group>.xml, finalization-small.xml and finalization.xml, one case per test. A step that
# exits 1 with failures recorded there is reported skipped in junit.xml, pointing
# at them (.aidev/junit_cases.py), so each failure is reported once, under the
# test's own id, where .aidev/known_failures.txt or a re-run can name it. Exit 1 is
# how unit, api-smoke, tavern and both finalization steps say their failures are recorded per test; a step
# failing any other way (a crash, a group that wrote no report) fails as itself.
#
# --rerun runs only the named tests, through the listed steps that own them, and
# reports to test-results/<suite>/rerun/<n>/, leaving the run it re-runs intact.
# That is under the slot's declared artifacts path, so aidev's causality check
# reads a re-run on the base tree as a verdict: an id its report does not name is
# absent on base. aidev reads and keeps a run's own reports before re-running any
# of its failures, so a re-run's report never joins them; the next run's rm -rf
# removes it. Each argument is a test id as the junit reports name it, or a file:
#   - `<path>.py[::<test>]` under one of UNIT_DIRS: unit, the node id as given;
#   - `api-smoke::<call>`: api-smoke, only those calls (`hivemind_smoke.py --list`);
#   - `tests/finalization/<module>.py[::<test>]`: finalization-small when it is listed (after
#     install when that is listed too), else finalization; the node id as given;
#   - anything else: tavern, as .aidev/hivemind_tavern.py's selectors — a tavern id
#     (`<dotted.path>.tavern.yaml::<title>`, which re-runs its whole file), a tavern
#     file, or a rest_api_* test (`<group>/<module>.py::<test>`).
# unit runs from the checkout, tavern and finalization each on a clone of its own; api-smoke's calls and
# finalization-small's tests need the schema, so install runs first when it is listed. The exit status is 0 only
# when every named test ran and passed: an argument no listed step owns, or an
# owning step that skips, fails the re-run, since a test that never ran must not
# read as passing. An id naming no test of this tree (a unit node id pytest does
# not collect, an api-smoke call hivemind_smoke.py does not make, a tavern selector
# no group holds, a finalization selector naming no file under tests/finalization, a finalization-small node id the
# collection does not find) is a verdict, not here: the re-run fails with a case for it that
# does not name it, so aidev reads the id as absent. An owning step exiting other
# than 0 or 1 (a skip, a crash, a setup or collection error), or api-smoke's
# install failing, reached no verdict, and a report naming other tests would read
# as one, the named id absent: the re-run then keeps that step's reports and
# junit.xml as <name>.xml.no-verdict, so with no report of its own aidev reads the
# id as failing, not as absent.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
root="$PWD"

suite="${1:?usage: $0 <suite> <step>... [--rerun <id>...]}"; shift
steps=()
while [ $# -gt 0 ] && [ "$1" != --rerun ]; do steps+=("$1"); shift; done
rerun=()
if [ $# -gt 0 ]; then
    shift
    rerun=("$@")
    [ ${#rerun[@]} -gt 0 ] || { echo "--rerun needs at least one test id" >&2; exit 2; }
fi
for s in "${steps[@]}"; do
    case "$s" in
        unit|ruff|install|reinstall|mock-wrapper|api-smoke|tavern|finalization-small|finalization|catch-up) ;;
        *) echo "unknown step: $s" >&2; exit 2 ;;
    esac
done
for s in "${rerun[@]}"; do
    # The arguments reach the test runners' argv: none may pass as an option.
    [[ "$s" != -* ]] || { echo "--rerun: not a test id: $s" >&2; exit 2; }
done

if [ ${#rerun[@]} -eq 0 ]; then
    out="$root/test-results/$suite"
    rm -rf "$out"; mkdir -p "$out"
else
    mkdir -p "$root/test-results/$suite/rerun"
    n=1
    until mkdir "$root/test-results/$suite/rerun/$n" 2>/dev/null; do n=$((n + 1)); done
    out="$root/test-results/$suite/rerun/$n"
fi
cases="$out/cases.tsv"; : > "$cases"

DB_HOST="${HIVEMIND_TEST_DB_HOST:-haf}"
ADMIN_URL="postgresql://haf_admin@$DB_HOST/haf_block_log"
export HIVEMIND_TEST_USER_URL="postgresql://hivemind@$DB_HOST/haf_block_log"
REPTRACKER_SCHEMA=reptracker_app

status=0
no_verdict=()
no_verdict_reports=()
SKIP_RC=77
# record CASES_FILE NAME RC SECONDS LOG [TESTS_JUNIT]
record() {
    if [ "$3" -eq 0 ]; then
        printf 'case\t%s\tpass\t%s\t\n' "$2" "$4" >> "$1"
    elif [ "$3" -eq "$SKIP_RC" ]; then
        printf 'case\t%s\tskip\t%s\t%s\n' "$2" "$4" "$(grep -v '^[[:space:]]*$' "$5" | tail -1 | tr '\t' ' ')" >> "$1"
    else
        printf 'case\t%s\tfail\t%s\texit %s\t%s\t%s\n' "$2" "$4" "$3" "$5" "${6:-}" >> "$1"
    fi
}

step() {  # NAME TESTS_JUNIT COMMAND...  (TESTS_JUNIT: the per-test junit it writes, a path or glob, or "")
    local name="$1" tests_junit="$2"; shift 2
    local log="$out/$name.log" t0=$SECONDS rc=0
    echo "== $name" >&2
    "$@" > "$log" 2>&1 < /dev/null || rc=$?
    if [ "$rc" -eq "$SKIP_RC" ]; then
        echo "skipped: $(grep -v '^[[:space:]]*$' "$log" | tail -1)" >&2
        [ ${#rerun[@]} -eq 0 ] || status=1
    elif [ "$rc" -ne 0 ]; then
        status=1; tail -40 "$log" >&2
    fi
    if [ "$rc" -ne 0 ] && [ "$rc" -ne 1 ]; then
        no_verdict+=("$name")
        [ -z "$tests_junit" ] || no_verdict_reports+=("${tests_junit#"$out/"}")
    fi
    [ "$rc" -eq 1 ] || tests_junit=""
    record "$cases" "$name" "$rc" "$((SECONDS - t0))" "$log" "$tests_junit"
    return "$rc"
}

# hive/_version.py is generated by versioningit at `pip install` time and gitignored;
# `hive` runs from this checkout here, so write it when the checkout has none. The
# `full` slot's suites run beside each other in one checkout, so it is renamed into
# place: another suite importing `hive` never reads it half written.
ensure_version() {
    [ -f hive/_version.py ] && return 0
    local rev
    rev="$(git rev-parse HEAD 2>/dev/null || echo aidev)"
    printf "__version__ = '0.0.0+aidev'\n__git_revision__ = '%s'\n__git_revision_date__ = '%s'\n" \
        "$rev" "$(date -u +%Y-%m-%dT%H:%M:%S)" > "hive/_version.py.$$"
    mv -f "hive/_version.py.$$" hive/_version.py
}

# The tests write scratch files (e.g. .tmp.test-prof) relative to the working
# directory: run them from a scratch one so the checkout stays clean. A directory
# of UNIT_DIRS that doesn't exist is skipped, so removing one doesn't break the step.
UNIT_DIRS=(tests/utils tests/private tests/steem tests/ci)
unit() {  # [NODE_ID...]  (repository-relative; default: every test under UNIT_DIRS)
    ensure_version
    local scratch dir id rc=0
    local -a targets=()
    if [ $# -gt 0 ]; then
        for id in "$@"; do targets+=("$root/$id"); done
    else
        for dir in "${UNIT_DIRS[@]}"; do
            [ -d "$dir" ] && targets+=("$root/$dir")
        done
        [ "${#targets[@]}" -gt 0 ] || { echo "none of ${UNIT_DIRS[*]} exists"; return 1; }
    fi
    scratch="$(mktemp -d)"
    (cd "$scratch" && PYTHONPATH="$root" python3 -m pytest -p no:cacheprovider --rootdir="$root" \
        --junitxml="$out/unit.xml" -o junit_suite_name=unit "${targets[@]}") || rc=$?
    rm -rf "$scratch"
    return "$rc"
}

run_ruff() {
    ruff --version
    local rc=0
    ruff check --no-cache hive tests scripts || rc=1
    ruff format --no-cache --check hive tests scripts || rc=1
    return "$rc"
}

# The install scripts write their logs next to themselves and the submodules'
# version files come from git, which a workflow checkout may not have: stage them
# in a scratch directory and write the version files there.
stage=""
stage_sources() {
    [ -n "$stage" ] && return 0
    stage="$(mktemp -d)"
    cp -r scripts reputation_tracker hafah "$stage/"
    local rt ha
    rt="$(git -C reputation_tracker rev-parse HEAD 2>/dev/null || echo aidev)"
    ha="$(git -C hafah rev-parse HEAD 2>/dev/null || echo aidev)"
    printf "TRUNCATE TABLE version; INSERT INTO version(git_hash) VALUES ('%s');\n" \
        "$rt" > "$stage/reputation_tracker/scripts/set_version_in_sql.pgsql"
    printf "TRUNCATE TABLE hafah_backend.version; INSERT INTO hafah_backend.version(git_hash) VALUES ('%s');\n" \
        "$ha" > "$stage/hafah/scripts/set_version_in_sql.pgsql"
}

wait_for_db() {
    local i
    for i in $(seq 60); do
        psql "$ADMIN_URL" -Atc "select 1" >/dev/null 2>&1 && break
        echo "waiting for $ADMIN_URL ($i)"
        sleep 5
    done
    # This database has never seen hived. hived calls hive.initialize_extension_data()
    # when it first connects; it fills hafd.events_queue and hafd.hive_state. Without
    # events_queue, hive.is_instance_ready() is false and hivemind's API refuses
    # ("HAF instance is not ready", e.g. get_sync_status). (A HAF older than
    # hive/haf#354 also needed hive_state, or app_register_table skipped hive_rowid.)
    # Stand in for hived connecting.
    psql "$ADMIN_URL" -v ON_ERROR_STOP=on -Atc "select hive.initialize_extension_data()"
}

install_hivemind() {
    (cd "$stage" && bash scripts/setup_postgres.sh --postgres-url="$ADMIN_URL") || return 1
    (cd "$stage" && bash scripts/install_app.sh --postgres-url="$ADMIN_URL" \
        --reptracker-schema-name="$REPTRACKER_SCHEMA") || return 1
    ensure_version
    build_schema || return 1
    psql "$ADMIN_URL" -v ON_ERROR_STOP=on -Atc \
        "select count(*) from pg_proc p join pg_namespace n on n.oid = p.pronamespace where n.nspname = 'hivemind_endpoints'" \
        | awk '{ print "hivemind_endpoints functions: " $1; exit ($1 > 0 ? 0 : 1) }' || return 1
    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=1 -f .aidev/endpoint_volatility_check.sql || return 1
    check_control_table_privileges || return 1
    check_app_registry || return 1
    check_unregistered_lock_reinstall || return 1
    check_table_schema_upgrade || return 1
    check_account_keyspace_upgrade || return 1
    check_massive_sync_stages || return 1
    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=1 -f .aidev/ops_prefetch_check.sql || return 1
    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=1 -f .aidev/batch_order_check.sql || return 1
    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=1 -f .aidev/pipelined_follow_accounts_check.sql || return 1
    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=1 -f .aidev/account_keyspace_check.sql || return 1
    python3 .aidev/stage_lock_order_check.py "$HIVEMIND_TEST_USER_URL" || return 1
    PYTHONPATH="$root" python3 .aidev/runtime_code_race_check.py "$HIVEMIND_TEST_USER_URL" "$REPTRACKER_SCHEMA" || return 1
    if [ "$(psql "$ADMIN_URL" -Atc "select to_regprocedure('hive.app_context_set_early_block_processing(hive.contexts_group, boolean)') is null")" = t ]; then
        echo "early block processing check skipped: this HAF predates hive/haf#379"
        return 0
    fi
    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=1 -f .aidev/early_block_processing_check.sql
}

# hive/haf#348 added no function to probe for; what it changed is HAF's own grant, so
# the probe is that grant: a HAF still giving hive_applications_group TRUNCATE on
# hafd.contexts predates it.
check_control_table_privileges() {
    local before
    before="$(psql "$ADMIN_URL" -X -v ON_ERROR_STOP=on -Atc \
        "select has_table_privilege('hive_applications_group', 'hafd.contexts', 'TRUNCATE')")" || return 1
    if [ "$before" = t ]; then
        echo "HAF control table privilege check skipped: this HAF predates hive/haf#348" \
            "(hive_applications_group holds TRUNCATE on hafd.contexts)"
        return 0
    fi
    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=1 -f .aidev/haf_control_table_privileges_check.sql
}

build_schema() {
    PYTHONPATH="$root" python3 -m hive.cli build_schema --database-url="$ADMIN_URL"
}

registry_row() {  # NAME: the row's contexts, owner and paused flag, or nothing
    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=on -Atc \
        "select contexts::text || ' ' || owner || ' ' || paused from hafd.applications where name = '$1'"
}

# hivemind registers under its lock name 'hivemind'; an install refuses a row of its
# context under another name (an older hivemind's 'hivemind_app') and leaves it, and a
# re-install over its own row keeps the row's paused flag.
check_app_registry() {
    if [ "$(psql "$ADMIN_URL" -Atc "select not exists (select 1 from pg_proc p join pg_namespace n on n.oid = p.pronamespace
        where n.nspname = 'hive' and p.proname = 'app_register')")" = t ]; then
        echo "HAF application registry check skipped: this HAF predates hive/haf#341"
        return 0
    fi
    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=1 -f .aidev/app_registry_check.sql || return 1

    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=on -Atc "select hive.app_pause('hivemind')" || return 1
    build_schema || { echo "re-install over the hivemind registration failed"; return 1; }
    [ "$(psql "$ADMIN_URL" -Atc "select paused from hafd.applications where name = 'hivemind'")" = t ] \
        || { echo "re-install did not keep the hivemind registration paused"; return 1; }
    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=on -Atc "select hive.app_resume('hivemind')" || return 1
    echo "re-install over the hivemind registration kept it paused"

    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=on -Atc "select hive.app_unregister('hivemind'); \
        select hive.app_register('hivemind_app', ARRAY['hivemind_app']::hive.contexts_group, NULL, 'hivemind_app.completed_block_num')" || return 1
    local planted refused
    planted="$(registry_row hivemind_app)" || return 1
    refused="$(mktemp)"
    if build_schema > "$refused" 2>&1; then
        cat "$refused"; echo "install over a hivemind_app registration did not fail"; return 1
    fi
    grep -F "registered in the HAF application registry as 'hivemind_app'" "$refused" \
        && grep -qF "SELECT hive.app_unregister('hivemind_app');" "$refused" \
        || { cat "$refused"; echo "install over a hivemind_app registration failed without naming the row"; return 1; }
    [ "$(registry_row hivemind_app)" = "$planted" ] && [ -z "$(registry_row hivemind)" ] \
        || { echo "the refused install changed the registry: hivemind_app $(registry_row hivemind_app), hivemind $(registry_row hivemind)"; return 1; }
    echo "install over a hivemind_app registration refused, row left as $planted"

    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=on -Atc "select hive.app_unregister('hivemind_app')" || return 1
    build_schema || return 1
    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=1 -f .aidev/app_registry_check.sql
}

# A held hivemind lock with no registry row (a partial uninstall's leftover, held by a dependent's block processor)
# no longer keeps the install out (hive/haf#454): while the row is there build_schema skips as before, and with the
# row gone it proceeds after HAF's ~10 s holder wait and registers hivemind again. Its log lines go to the step's log.
# hive/haf#454 added hafd.applications.health_function in the same commit (dbb3ecbc): that column is the probe.
check_unregistered_lock_reinstall() {
    if [ "$(psql "$ADMIN_URL" -Atc "select not exists (select 1 from pg_attribute
        where attrelid = to_regclass('hafd.applications') and attname = 'health_function' and not attisdropped)")" = t ]; then
        echo "held-lock reinstall check skipped: this HAF predates hive/haf#454 (dbb3ecbc, no hafd.applications.health_function);" \
            "run install with HIVEMIND_TEST_DB_HOST naming a throwaway hive/haf testnet database of 697e0eb2 or newer"
        return 0
    fi
    local log rc=0 t0
    log="$(mktemp)"
    hold_hivemind_lock "select hive.acquire_app_block_processor_locks(ARRAY['hivemind'])" || return 1
    if build_schema > "$log" 2>&1 && grep -F "Skipping hivemind schema install" "$log"; then
        echo "held lock, hivemind registered: build_schema skipped and exited 0"
    else
        cat "$log"; echo "build_schema with hivemind's lock held and its row registered did not skip with exit 0"; rc=1
    fi
    if [ "$rc" -eq 0 ]; then
        psql "$ADMIN_URL" -X -v ON_ERROR_STOP=on -Atc "select hive.app_unregister('hivemind')" > /dev/null || rc=1
    fi
    if [ "$rc" -eq 0 ]; then
        t0=$SECONDS
        if ! build_schema > "$log" 2>&1; then
            cat "$log"; echo "build_schema with hivemind's lock held and no row failed"; rc=1
        elif grep -q "Skipping hivemind schema install" "$log"; then
            cat "$log"; echo "build_schema with hivemind's lock held and no row skipped"; rc=1
        elif [ -z "$(registry_row hivemind)" ]; then
            cat "$log"; echo "build_schema with hivemind's lock held and no row left no hivemind row"; rc=1
        elif ! grep -E "Waiting for lock on hivemind|Installing hivemind without its lock" "$log"; then
            cat "$log"; echo "build_schema with hivemind's lock held and no row did not go through HAF's holder wait"; rc=1
        else
            echo "held lock, no hivemind row: build_schema proceeded after $((SECONDS - t0)) s and registered hivemind as $(registry_row hivemind)"
        fi
    fi
    release_hivemind_lock
    rm -f "$log"
    return "$rc"
}

# hold hivemind's HAF application lock shared, as a dependent app's block processing does
hold_hivemind_lock() {  # [SQL: the statement taking it; default the raw advisory lock]
    local take="${1:-select pg_advisory_lock_shared(hashtext('hive_fork_manager_app_lock'), hashtext('hivemind'))}"
    PGAPPNAME=lock_holder_check psql "$ADMIN_URL" -X -Atc "$take; select pg_sleep(600)" \
        > /dev/null 2>&1 &
    lock_holder=$!
    local i
    for i in $(seq 30); do
        [ "$(psql "$ADMIN_URL" -Atc "select count(*) from pg_locks l join pg_stat_activity a on a.pid = l.pid
            where a.application_name = 'lock_holder_check' and l.locktype = 'advisory' and l.granted")" = 1 ] && return 0
        sleep 1
    done
    echo "the lock holder did not get hivemind's lock"; release_hivemind_lock; return 1
}

release_hivemind_lock() {
    kill "$lock_holder" 2>/dev/null; wait "$lock_holder" 2>/dev/null
    psql "$ADMIN_URL" -Atc "select pg_terminate_backend(pid) from pg_stat_activity where application_name = 'lock_holder_check'" > /dev/null
}

expect_fail() {  # LABEL PATTERN... -- COMMAND...: COMMAND exits non-zero and its output holds every PATTERN
    local label="$1" log; shift
    local patterns=()
    while [ "$1" != -- ]; do patterns+=("$1"); shift; done; shift
    log="$(mktemp)"
    if timeout 300 "$@" > "$log" 2>&1; then cat "$log"; echo "$label: exited 0"; return 1; fi
    local p
    for p in "${patterns[@]}"; do
        grep -qF -- "$p" "$log" || { cat "$log"; echo "$label: its output does not name '$p'"; return 1; }
    done
    echo "$label: exited non-zero naming ${patterns[*]}"
    LAST_LOG="$log"
}

massive_stage() {  # the context's MASSIVE_WITHOUT_INDEXES and MASSIVE_WITH_INDEXES as distance:limit
    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=on -Atc "select string_agg(s.min_head_block_distance || ':' || s.blocks_limit_in_group,
        ' ' order by s.min_head_block_distance desc) from hafd.contexts c, unnest(c.stages) s
        where c.name = 'hivemind_app' and s.name <> 'live'"
}

# The catch-up stages the runtime migration (run by check_table_schema_upgrade's upgrade) gives an existing context
# match haf_functions.py's, and sync's start applies the initial sync's stages (no MASSIVE_WITH_INDEXES) or the
# catch-up's, with --massive-sync-batch-blocks, as the hivemind role.
check_massive_sync_stages() {
    local set_stages='import sys
from hive.db.adapter import Db
from hive.indexer.hive_db.haf_functions import set_synchronization_stages
print(set_synchronization_stages(Db(sys.argv[1], "stage_check"), int(sys.argv[2]), sys.argv[3] == "initial"))'
    local default expected
    default="$(PYTHONPATH="$root" python3 -c 'from hive.conf import MASSIVE_SYNC_BATCH_BLOCKS; print(MASSIVE_SYNC_BATCH_BLOCKS)')" || return 1
    expected="2000000:$default 101:1000"
    [ "$(massive_stage)" = "$expected" ] \
        || { echo "the upgraded context's massive stages are '$(massive_stage)', not '$expected'"; return 1; }
    [ "$(PYTHONPATH="$root" python3 -c "$set_stages" "$HIVEMIND_TEST_USER_URL" "$default" catch-up)" = False ] \
        || { echo "the runtime migration's stages differ from haf_functions.py's catch-up stages"; return 1; }
    [ "$(PYTHONPATH="$root" python3 -c "$set_stages" "$HIVEMIND_TEST_USER_URL" "$default" initial)" = True ] || return 1
    [ "$(massive_stage)" = "101:$default" ] \
        || { echo "an initial sync left the massive stages at '$(massive_stage)', not '101:$default'"; return 1; }
    [ "$(PYTHONPATH="$root" python3 -c "$set_stages" "$HIVEMIND_TEST_USER_URL" "$default" initial)" = False ] \
        || { echo "an initial sync's stages are rewritten although they did not change"; return 1; }
    [ "$(PYTHONPATH="$root" python3 -c "$set_stages" "$HIVEMIND_TEST_USER_URL" 2500 catch-up)" = True ] || return 1
    [ "$(massive_stage)" = "2000000:2500 101:1000" ] \
        || { echo "--massive-sync-batch-blocks 2500 left the massive stages at '$(massive_stage)'"; return 1; }
    [ "$(PYTHONPATH="$root" python3 -c "$set_stages" "$HIVEMIND_TEST_USER_URL" "$default" catch-up)" = True ] || return 1
    echo "massive stages: catch-up $expected, initial sync 101:$default; the hivemind role sets them"
}

# A database behind the code's table schema (the one before follows.follower_name, recording an older table
# upgrade): sync refuses it before dropping anything, an install the HAF lock keeps out fails naming the holder,
# build_schema applies the upgrade, and then a locked-out install has nothing to do and exits 0.
check_table_schema_upgrade() {
    local digest
    digest="$(PYTHONPATH="$root" python3 -c 'from hive.db.schema import table_schema_digest; print(table_schema_digest())')" || return 1
    [ "$(psql "$ADMIN_URL" -Atc "select upgrade_digest from hivemind_app.hive_table_schema")" = "$digest" ] \
        || { echo "the install did not record table schema $digest"; return 1; }
    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=on -Atc "alter table hivemind_app.follows drop column follower_name;
        update hivemind_app.hive_table_schema set upgrade_digest = 'behind'" || return 1

    expect_fail "sync on a behind table schema" "Refusing to sync" "upgrade_schema" -- \
        env PYTHONPATH="$root" python3 -m hive.cli sync --database-url="$HIVEMIND_TEST_USER_URL" || return 1
    ! grep -q "Dropping foreign keys\|Dropping all registered indexes" "$LAST_LOG" \
        || { cat "$LAST_LOG"; echo "sync dropped foreign keys or indexes before refusing"; return 1; }

    hold_hivemind_lock || return 1
    local mode rc=0
    for mode in build_schema upgrade_schema; do
        expect_fail "locked-out $mode with a pending upgrade" "lock_holder_check" "table schema is behind" -- \
            env PYTHONPATH="$root" python3 -m hive.cli "$mode" --database-url="$ADMIN_URL" || rc=1
    done
    release_hivemind_lock
    [ "$rc" -eq 0 ] || return 1

    build_schema || { echo "build_schema on a behind table schema failed"; return 1; }
    [ "$(psql "$ADMIN_URL" -Atc "select count(*) from information_schema.columns
        where table_schema = 'hivemind_app' and table_name = 'follows' and column_name = 'follower_name'")" = 1 ] \
        || { echo "build_schema did not apply the table upgrade (no follows.follower_name)"; return 1; }
    [ "$(psql "$ADMIN_URL" -Atc "select upgrade_digest from hivemind_app.hive_table_schema")" = "$digest" ] \
        || { echo "build_schema did not record table schema $digest"; return 1; }
    echo "build_schema applied the pending table upgrade and recorded it"

    hold_hivemind_lock || return 1
    for mode in build_schema upgrade_schema; do
        PYTHONPATH="$root" python3 -m hive.cli "$mode" --database-url="$ADMIN_URL" \
            || { echo "locked-out $mode with nothing pending exited non-zero"; rc=1; }
    done
    release_hivemind_lock
    [ "$rc" -eq 0 ] && echo "locked-out build_schema and upgrade_schema with nothing pending exited 0"
}

# A database of the old account keyspace (hive_accounts numbering accounts itself, with a haf_id column) behind the
# code's table schema: build_schema refuses the upgrade, saying a full resync is required, and changes nothing.
check_account_keyspace_upgrade() {
    local state="select (select string_agg(column_name, ',' order by ordinal_position) from information_schema.columns
            where table_schema = 'hivemind_app' and table_name = 'hive_accounts'),
        (select md5(string_agg(a::text, ',' order by a.id)) from hivemind_app.hive_accounts a),
        (select upgrade_digest from hivemind_app.hive_table_schema),
        (select count(*) from hivemind_app.hive_db_patch_level),
        to_regclass('hivemind_app.hive_db_vacuum_needed')::oid, to_regclass('hivemind_app.deps_saved_ddl')::oid"
    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=on -Atc "alter table hivemind_app.hive_accounts add column haf_id integer;
        update hivemind_app.hive_table_schema set upgrade_digest = 'behind'" || return 1
    local before after
    before="$(psql "$ADMIN_URL" -X -v ON_ERROR_STOP=on -Atc "$state")" || return 1

    expect_fail "build_schema on the old account keyspace" "haf_id" "a full resync is required" -- \
        env PYTHONPATH="$root" python3 -m hive.cli build_schema --database-url="$ADMIN_URL" || return 1
    after="$(psql "$ADMIN_URL" -X -v ON_ERROR_STOP=on -Atc "$state")" || return 1
    [ "$after" = "$before" ] || { echo "the refused upgrade changed the database: $before became $after"; return 1; }
    echo "build_schema refused the old account keyspace and changed nothing"

    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=on -Atc "alter table hivemind_app.hive_accounts drop column haf_id" || return 1
    build_schema || { echo "build_schema after the old keyspace was removed failed"; return 1; }
}

install() {
    stage_sources && wait_for_db || return 1
    (cd "$stage/reputation_tracker" && bash scripts/install_app.sh --postgres-url="$ADMIN_URL" \
        --schema="$REPTRACKER_SCHEMA" --is_forking=false) || return 1
    (cd "$stage/hafah" && bash scripts/install_app.sh --postgres-url="$ADMIN_URL") || return 1
    install_hivemind
}

reinstall() {
    stage_sources && wait_for_db || return 1
    (cd "$stage" && bash scripts/uninstall_app.sh --postgres-url="$ADMIN_URL") || return 1
    install_hivemind
}

mock_wrapper() {
    wait_for_db || return 1
    psql "$ADMIN_URL" -X -v ON_ERROR_STOP=1 -f .aidev/app_next_block_wrapper_check.sql
}

# The equality test on the small fixture, which it builds in the hivemind install or reinstall left in the stack.
finalization_small() {  # [NODE_ID...]  (repository-relative; default: tests/finalization)
    ensure_version
    local scratch id rc=0
    local -a targets=()
    [ "$(psql "$ADMIN_URL" -Atc "select to_regclass('hivemind_app.hive_posts') is not null")" = t ] \
        || { echo "no hivemind installed in $ADMIN_URL to build the small fixture in (run install first)"; return 2; }
    if [ $# -gt 0 ]; then
        for id in "$@"; do targets+=("$root/$id"); done
    else
        targets=("$root/tests/finalization")
    fi
    scratch="$(mktemp -d)"
    (cd "$scratch" && HIVEMIND_FINALIZATION_SMALL_DB_URL="$HIVEMIND_TEST_USER_URL" PYTHONPATH="$root" \
        python3 -m pytest -p no:cacheprovider --rootdir="$root" -v --tb=short --durations=0 \
        --junitxml="$out/finalization-small.xml" -o junit_suite_name=finalization-small "${targets[@]}") || rc=$?
    rm -rf "$scratch"
    return "$rc"
}

# The changes the finalization step runs the equality test on the 5M fixture for: the finalization's code, the SQL
# it runs, the test and its runner. finalization-small runs the test's logic for every change; the 5M run adds the
# scale, which only a change to these can move.
FINALIZATION_INPUTS='^(hive/db/db_state\.py|hive/indexer/sync\.py|hive/db/schema\.py'
FINALIZATION_INPUTS+='|hive/db/sql_scripts/(update_posts_rshares|reputation_notification_scores|update_feed_cache|clear_muted_notifications)\.sql'
FINALIZATION_INPUTS+='|hive/db/sql_scripts/schema/register_indexes\.sql|tests/finalization/.+|\.aidev/hivemind_finalization\.py)$'

# Print why the 5M finalization run does not apply to this change, else exit 1: it applies unless the gate published
# the change (AIDEV_BASE_REF, AIDEV_CHANGED_FILES_FILE) and none of its paths, deleted ones included, is one of
# FINALIZATION_INPUTS.
finalization_not_applicable() {
    not_applicable finalization "$FINALIZATION_INPUTS" '^$' \
        "a finalization input (FINALIZATION_INPUTS in .aidev/run-checks.sh), so the equality test ran on the small fixture only"
}

# The changes the catch-up step resyncs hivemind for: what decides the synced data (the shared fixture's
# sync recipe, shared_fixture.py RECIPE_PATHS, less the reloaded PostgREST SQL and the app submodules, which write
# no post) and the step's runner.
CATCH_UP_INPUTS='^(hive/(db|indexer|utils)/.+|mock_data/.+|scripts/(install_app\.sh|install_app\.sql|setup_postgres\.sh)'
CATCH_UP_INPUTS+='|scripts/ci/(add-mocks-to-db\.sh|wrapper_for_app_next_block\.sql)|\.aidev/hivemind_catchup\.py)$'
CATCH_UP_EXCLUDED='^hive/db/sql_scripts/(postgrest|endpoints)/'

catch_up_not_applicable() {
    not_applicable catch-up "$CATCH_UP_INPUTS" "$CATCH_UP_EXCLUDED" \
        "an input of the synced data (CATCH_UP_INPUTS in .aidev/run-checks.sh), so no MASSIVE_WITH_INDEXES batch ran"
}

# Print why STEP does not apply to this change, else exit 1: it applies unless the gate published the change
# (AIDEV_BASE_REF, AIDEV_CHANGED_FILES_FILE) and none of its paths, deleted ones included, matches INPUTS and not
# EXCLUDED. NOT_AN_INPUT ends the reason.
not_applicable() {  # STEP INPUTS EXCLUDED NOT_AN_INPUT
    local changed="${AIDEV_CHANGED_FILES_FILE:-}" inputs
    if [ -z "${AIDEV_BASE_REF:-}" ] || [ ! -r "$changed" ]; then
        echo "$1: no change context (AIDEV_BASE_REF, AIDEV_CHANGED_FILES_FILE), so it runs" >&2
        return 1
    fi
    inputs="$(sed 's/^D\t//' "$changed" | grep -E "$2" | grep -vE "$3" | tr '\n' ' ')"
    if [ -n "$inputs" ]; then
        echo "$1: runs for the $1 inputs changed since $AIDEV_BASE_REF: $inputs" >&2
        return 1
    fi
    echo "not applicable: none of the $(grep -c . "$changed") paths changed since $AIDEV_BASE_REF is $4"
}

# Whether NODE_ID may name a test of this tree: pytest exiting 4 (not found) or 5
# (no tests collected) on it says it names none, unless a module failed to
# collect; that, like any other failure, is left for the run to report as itself.
unit_names_a_test() {  # NODE_ID
    local scratch log rc=0
    [ -e "$root/${1%%::*}" ] || return 1
    ensure_version
    scratch="$(mktemp -d)"
    log="$scratch.log"
    (cd "$scratch" && PYTHONPATH="$root" python3 -m pytest -p no:cacheprovider --rootdir="$root" \
        --collect-only -q "$root/$1") > "$log" 2>&1 < /dev/null || rc=$?
    cat "$log" >> "$out/unit-collect.log"
    rm -rf "$scratch"
    if { [ "$rc" -eq 4 ] || [ "$rc" -eq 5 ]; } && ! grep -q ' ERROR collecting ' "$log"; then
        rm -f "$log"; return 1
    fi
    rm -f "$log"
}

# Whether the call an `api-smoke::<call>` id names is one hivemind_smoke.py makes.
SMOKE_PREFIX="api-smoke::"
smoke_calls_listed=""
smoke_names_a_call() {  # ID
    if [ -z "$smoke_calls_listed" ]; then
        smoke_calls_listed="$(python3 .aidev/hivemind_smoke.py --list)" ||
            { echo "hivemind_smoke.py --list failed" >&2; exit 2; }
    fi
    grep -qxF -- "${1#"$SMOKE_PREFIX"}" <<< "$smoke_calls_listed"
}

rerun_owner() {  # ARG: the step that runs the test it names
    local file="${1%%::*}" dir
    [[ "$1" == "$SMOKE_PREFIX"* ]] && { echo api-smoke; return; }
    if [[ "$file" == tests/finalization/* ]]; then
        if [[ " ${steps[*]} " == *" finalization-small "* ]]; then echo finalization-small; else echo finalization; fi
        return
    fi
    if [[ "$file" == *.py ]]; then
        for dir in "${UNIT_DIRS[@]}"; do
            [[ "$file" == "$dir"/* ]] && { echo unit; return; }
        done
    fi
    echo tavern
}

if [ ${#rerun[@]} -eq 0 ]; then
    for s in "${steps[@]}"; do
        case "$s" in
            unit) step unit "$out/unit.xml" unit ;;
            ruff) step ruff "" run_ruff ;;
            install) step install "" install ;;
            reinstall) step reinstall "" reinstall ;;
            mock-wrapper) step mock-wrapper "" mock_wrapper ;;
            api-smoke) step api-smoke "$out/api-smoke.xml" python3 .aidev/hivemind_smoke.py "$out" ;;
            tavern) ensure_version; step tavern "$out/tavern-*.xml" python3 .aidev/hivemind_tavern.py "$out" ;;
            finalization-small) step finalization-small "$out/finalization-small.xml" finalization_small ;;
            finalization)
                if reason="$(finalization_not_applicable)"; then
                    echo "== finalization: $reason" >&2
                    printf 'case\tfinalization-not-applicable\tpass\t0\t%s\n' "$reason" >> "$cases"
                else
                    ensure_version
                    step finalization "$out/finalization*.xml" python3 .aidev/hivemind_finalization.py "$out"
                fi ;;
            catch-up)
                if reason="$(catch_up_not_applicable)"; then
                    echo "== catch-up: $reason" >&2
                    printf 'case\tcatch-up-not-applicable\tpass\t0\t%s\n' "$reason" >> "$cases"
                else
                    ensure_version
                    step catch-up "" python3 .aidev/hivemind_catchup.py "$out"
                fi ;;
        esac
    done
else
    unit_ids=(); smoke_calls=(); tavern_ids=(); finalization_ids=(); small_ids=(); unowned=(); absent=()
    for arg in "${rerun[@]}"; do
        owner="$(rerun_owner "$arg")"
        if [[ " ${steps[*]} " != *" $owner "* ]]; then
            unowned+=("$arg")
        elif [ "$owner" = unit ]; then
            if unit_names_a_test "$arg"; then unit_ids+=("$arg"); else absent+=("$arg"); fi
        elif [ "$owner" = api-smoke ]; then
            if smoke_names_a_call "$arg"; then smoke_calls+=("${arg#"$SMOKE_PREFIX"}"); else absent+=("$arg"); fi
        elif [ "$owner" = finalization-small ]; then
            if unit_names_a_test "$arg"; then small_ids+=("$arg"); else absent+=("$arg"); fi
        elif [ "$owner" = finalization ]; then
            finalization_ids+=("$arg")
        else
            tavern_ids+=("$arg")
        fi
    done
    [ ${#unit_ids[@]} -eq 0 ] || step unit "$out/unit.xml" unit "${unit_ids[@]}"
    if [ ${#smoke_calls[@]} -gt 0 ] || [ ${#small_ids[@]} -gt 0 ]; then
        if [[ " ${steps[*]} " != *" install "* ]] || step install "" install; then
            [ ${#smoke_calls[@]} -eq 0 ] || step api-smoke "$out/api-smoke.xml" python3 .aidev/hivemind_smoke.py "$out" "${smoke_calls[@]}"
            [ ${#small_ids[@]} -eq 0 ] || step finalization-small "$out/finalization-small.xml" finalization_small "${small_ids[@]}"
        elif [[ " ${no_verdict[*]} " != *" install "* ]]; then
            # The calls and tests never ran: a report naming only install would read as them being absent.
            no_verdict+=(install)
        fi
    fi
    [ ${#tavern_ids[@]} -eq 0 ] || { ensure_version; step tavern "$out/tavern-*.xml" python3 .aidev/hivemind_tavern.py "$out" "${tavern_ids[@]}"; }
    [ ${#finalization_ids[@]} -eq 0 ] || { ensure_version; step finalization "$out/finalization*.xml" python3 .aidev/hivemind_finalization.py "$out" "${finalization_ids[@]}"; }
    if [ ${#unowned[@]} -gt 0 ]; then
        status=1
        echo "re-run ids no listed step (${steps[*]}) runs: ${unowned[*]}" >&2
        printf 'case\trerun-ids\tfail\t0\tre-run ids no listed step runs: %s\n' "${unowned[*]}" >> "$cases"
    fi
    if [ ${#absent[@]} -gt 0 ]; then
        status=1
        echo "re-run ids naming no test of this tree: ${absent[*]}" >&2
        printf 'case\trerun-absent\tfail\t0\tre-run ids naming no test of this tree: %s\n' "${absent[*]}" >> "$cases"
    fi
fi
[ -n "$stage" ] && rm -rf "$stage"
if [ ${#rerun[@]} -gt 0 ] && [ ${#no_verdict[@]} -gt 0 ]; then
    echo "re-run reached no verdict in: ${no_verdict[*]}; their reports are kept as *.xml.no-verdict" >&2
    for pattern in "${no_verdict_reports[@]}"; do
        # A report name under $out, or a glob of them: expand it.
        # shellcheck disable=SC2086
        for report in "$out"/$pattern; do
            [ -f "$report" ] && mv "$report" "$report.no-verdict"
        done
    done
    python3 .aidev/junit_cases.py "$out/junit.xml.no-verdict" "$suite" "$cases"
else
    python3 .aidev/junit_cases.py "$out/junit.xml" "$suite" "$cases"
fi
exit "$status"
