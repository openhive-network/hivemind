#!/usr/bin/env python3
"""Serve the installed hivemind schema with PostgREST and check its API answers.

    hivemind_smoke.py OUT_DIR [CALL...]
    hivemind_smoke.py --list

Starts `postgrest` the way scripts/start_postgrest.sh does (schema
hivemind_endpoints, anonymous role hivemind) on a free loopback port, against
HIVEMIND_TEST_USER_URL, then makes the calls in CHECKS. JSON-RPC goes to
/rpc/home, where the postgrest-rewriter (rewrite_rules.conf) sends `/`. The
database is an empty HAF testnet one, so every check asserts the shape an empty
chain answers with (the testnet's genesis accounts exist, posts and communities
don't), not chain data.

Then runs the psql scripts in SQL_TESTS against the same database: they seed the
data they need in a transaction they roll back, and fail by raising. A script still
running after SQL_TEST_TIMEOUT_S fails: its backend's wait and blockers are reported
and the backend is terminated, so its locks don't hold up the scripts after it.

A failing script's psql output, and how psql ended (an exit code, or the signal that
killed it and whether the container's memory cgroup did), go to OUT_DIR/sql/<script>.log,
the body of its junit case, and the tail of them to the case's message.

Each case's progress line and api-smoke.tsv row are flushed as it completes, so a run
killed from outside keeps the cases before the one it was killed in.

Writes OUT_DIR/api-smoke.xml (one junit case per call or script, named as `--list`
prints them) and exits 1 when any fails. Given CALLs, makes only those. Exits 2 when
it reached no verdict (an unknown CALL, PostgREST not serving, a crash): the cases it
did not make are in no report. To check another method or endpoint, add it to CHECKS.
"""

import io
import json
import os
import signal
import socket
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
STARTUP_TIMEOUT_S = 60
HTTP_TIMEOUT_S = 30
SQL_TEST_TIMEOUT_S = 180
DIAGNOSE_TIMEOUT_S = 30
TESTS_FAILED = 1
UNREPORTED = 2
MESSAGE_TAIL_CHARS = 500
# cgroup v2, as the runtime container sees its own
CGROUP_MEMORY_EVENTS = "/sys/fs/cgroup/memory.events"
CGROUP_MEMORY_MAX = "/sys/fs/cgroup/memory.max"


def rpc(method: str, params: Any) -> tuple[str, str, dict[str, Any]]:
    return ("POST", "/rpc/home", {"jsonrpc": "2.0", "method": method, "params": params, "id": 1})


def result_has(*keys):
    def check(status, body) -> None:
        assert status == 200, f"HTTP {status}"
        assert "error" not in body, f"error: {body.get('error')}"
        missing = [k for k in keys if k not in body["result"]]
        assert not missing, f"result lacks {missing}: {body['result']}"

    return check


def result_is(expected: Any) -> Callable[[int, Any], None]:
    def check(status: int, body: Any) -> None:
        assert status == 200, f"HTTP {status}"
        assert body.get("result") == expected, f"result {body.get('result')!r}, expected {expected!r}"

    return check


def rpc_error(code: int) -> Callable[[int, Any], None]:
    def check(status: int, body: Any) -> None:
        assert status == 200, f"HTTP {status}"
        assert body.get("error", {}).get("code") == code, f"expected error {code}, got {body}"

    return check


def result_list():
    def check(status, body) -> None:
        assert status == 200, f"HTTP {status}"
        assert "error" not in body, f"error: {body.get('error')}"
        assert isinstance(body["result"], list), f"result is not a list: {body['result']!r}"

    return check


def http_json(kind):
    def check(status, body) -> None:
        assert status == 200, f"HTTP {status}"
        assert isinstance(body, kind), f"expected {kind.__name__}, got {body!r}"

    return check


# name, request, check(status, decoded body)
CHECKS = [
    (
        "jsonrpc/hive.db_head_state",
        rpc("hive.db_head_state", {}),
        result_has("db_head_block", "db_head_time", "db_head_age"),
    ),
    (
        "jsonrpc/hive.get_info",
        rpc("hive.get_info", {}),
        result_has("hivemind_version", "hivemind_git_rev", "database_head_block"),
    ),
    (
        "jsonrpc/condenser_api.get_follow_count",
        rpc("condenser_api.get_follow_count", ["initminer"]),
        result_is({"account": "initminer", "follower_count": 0, "following_count": 0}),
    ),
    (
        "jsonrpc/condenser_api.get_account_reputations",
        rpc("condenser_api.get_account_reputations", ["init", 1]),
        result_is([{"account": "initminer", "reputation": 0}]),
    ),
    (
        "jsonrpc/condenser_api.get_discussions_by_created",
        rpc("condenser_api.get_discussions_by_created", [{"limit": 5}]),
        result_is([]),
    ),
    (
        "jsonrpc/condenser_api.get_content.unknown",
        rpc("condenser_api.get_content", ["initminer", "nope"]),
        rpc_error(-32602),
    ),
    (
        "jsonrpc/follow_api.get_followers",
        rpc("follow_api.get_followers", {"account": "initminer", "start": "", "type": "blog", "limit": 5}),
        result_is([]),
    ),
    (
        "jsonrpc/tags_api.get_discussion.unknown",
        rpc("tags_api.get_discussion", {"author": "initminer", "permlink": "nope"}),
        rpc_error(-32602),
    ),
    (
        "jsonrpc/bridge.get_profile",
        rpc("bridge.get_profile", {"account": "initminer"}),
        result_has("id", "name", "stats", "metadata"),
    ),
    (
        "jsonrpc/bridge.get_ranked_posts",
        rpc("bridge.get_ranked_posts", {"sort": "trending", "limit": 5}),
        result_is([]),
    ),
    (
        "jsonrpc/bridge.get_ranked_posts_v2",
        rpc("bridge.get_ranked_posts_v2", {"sort": "trending", "limit": 5, "top_votes": 3}),
        result_is([]),
    ),
    (
        "jsonrpc/bridge.get_ranked_posts_v2.top_votes_11",
        rpc("bridge.get_ranked_posts_v2", {"sort": "trending", "top_votes": 11}),
        rpc_error(-32602),
    ),
    (
        "jsonrpc/bridge.get_ranked_posts_v2.top_votes_negative",
        rpc("bridge.get_ranked_posts_v2", {"sort": "trending", "top_votes": -1}),
        rpc_error(-32602),
    ),
    (
        "jsonrpc/bridge.get_ranked_posts_v2.extra_parameter",
        rpc("bridge.get_ranked_posts_v2", {"sort": "trending", "extra": 1}),
        rpc_error(-32602),
    ),
    (
        "jsonrpc/bridge.get_ranked_posts.top_votes",
        rpc("bridge.get_ranked_posts", {"sort": "trending", "top_votes": 3}),
        rpc_error(-32602),
    ),
    (
        "jsonrpc/bridge.get_account_posts_v2",
        rpc("bridge.get_account_posts_v2", {"sort": "posts", "account": "initminer"}),
        result_is([]),
    ),
    (
        "jsonrpc/bridge.get_post_v2.unknown",
        rpc("bridge.get_post_v2", {"author": "initminer", "permlink": "nope"}),
        rpc_error(-32602),
    ),
    (
        "jsonrpc/bridge.get_posts.unknown",
        rpc("bridge.get_posts", {"posts": [["initminer", "nope"]]}),
        result_is([None]),
    ),
    (
        "jsonrpc/bridge.get_posts.empty",
        rpc("bridge.get_posts", {"posts": []}),
        rpc_error(-32602),
    ),
    (
        "jsonrpc/bridge.get_discussion_v2.unknown",
        rpc("bridge.get_discussion_v2", {"author": "initminer", "permlink": "nope"}),
        rpc_error(-32602),
    ),
    (
        "jsonrpc/bridge.get_account_posts_by_tag_v2",
        rpc("bridge.get_account_posts_by_tag_v2", {"account": "initminer", "tag": "nope", "top_votes": 3}),
        result_is([]),
    ),
    (
        "jsonrpc/bridge.get_account_posts_by_tag_v2.top_votes_11",
        rpc("bridge.get_account_posts_by_tag_v2", {"account": "initminer", "tag": "nope", "top_votes": 11}),
        rpc_error(-32602),
    ),
    (
        "jsonrpc/search-api.find_text_v2.top_votes_negative",
        rpc("search-api.find_text_v2", {"pattern": "hive", "sort": "created", "top_votes": -1}),
        rpc_error(-32602),
    ),
    (
        "jsonrpc/search-api.find_similar_v2.unknown",
        rpc("search-api.find_similar_v2", {"author": "initminer", "permlink": "nope"}),
        rpc_error(-32602),
    ),
    (
        "jsonrpc/bridge.list_votes.unknown",
        rpc("bridge.list_votes", {"author": "initminer", "permlink": "nope"}),
        rpc_error(-32602),
    ),
    ("jsonrpc/bridge.list_communities", rpc("bridge.list_communities", {"limit": 5}), result_is([])),
    ("jsonrpc/bridge.get_trending_topics", rpc("bridge.get_trending_topics", {}), result_list()),
    (
        "jsonrpc/bridge.unread_notifications",
        rpc("bridge.unread_notifications", {"account": "initminer"}),
        result_has("unread", "lastread"),
    ),
    ("jsonrpc/bridge.get_community.unknown", rpc("bridge.get_community", {"name": "hive-123456"}), rpc_error(-32602)),
    ("jsonrpc/unknown_api", rpc("bridge_api.get_profile", {"account": "initminer"}), rpc_error(-32601)),
    ("jsonrpc/unknown_method", rpc("condenser_api.no_such_method", []), rpc_error(-32602)),
    ("rest/get_sync_status", ("GET", "/rpc/get_sync_status", None), http_json(dict)),
]

SQL_TESTS = [
    "tests/sql/bridge_vote_free_calls.sql",
    "tests/sql/bridge_get_discussion_cap.sql",
    "tests/sql/bridge_get_posts.sql",
    "tests/sql/bridge_truncate_body.sql",
    "tests/sql/find_text_generic_plan.sql",
    "tests/sql/database_api_find_comments_lookup.sql",
    "tests/sql/condenser_get_followers.sql",
    "tests/sql/dispatch_lite_intercept.sql",
    "tests/sql/votes_partitioned_upsert.sql",
    "tests/sql/follows_set_based.sql",
    "tests/sql/massive_batch_block_by_block.sql",
    "tests/sql/pipelined_stage_order.sql",
    "tests/sql/post_batches_staged_join.sql",
    "tests/sql/massive_sync_reply_parents.sql",
    "tests/sql/posts_partitions_equal.sql",
    "tests/sql/post_count_maintained.sql",
    "tests/sql/recalculate_votes_children_rerun.sql",
    "tests/sql/recalculate_votes_children_split.sql",
    "tests/sql/muted_parents_from_post_tree.sql",
    "tests/sql/order_hive_votes_cluster.sql",
    "tests/sql/community_team_order.sql",
    "tests/sql/autovacuum_insert_reloptions.sql",
    "tests/sql/staging_autovacuum_off.sql",
    "tests/sql/vote_batch_analyze_gate.sql",
    "tests/sql/account_sentinel_ids.sql",
    "tests/sql/list_votes_inline.sql",
    "tests/sql/list_votes_generic_plans.sql",
    "tests/sql/get_profiles_generic_plan.sql",
    "tests/sql/get_account_posts_blog_generic_plan.sql",
    "tests/sql/get_account_posts_replies_generic_plan.sql",
    "tests/sql/get_trending_ranked_posts_for_tag_generic_plan.sql",
    "tests/sql/get_hot_ranked_posts_for_tag_generic_plan.sql",
    "tests/sql/get_created_ranked_posts_for_tag_generic_plan.sql",
    "tests/sql/get_ranked_posts_pinned_generic_plan.sql",
]


def call_names() -> list[str]:
    """Every case's name, in run order: the calls of CHECKS, then `sql/<script>` for SQL_TESTS."""
    return [name for name, _request, _check in CHECKS] + [f"sql/{script}" for script in SQL_TESTS]


def run_sql_test(path: str, name: str) -> tuple[int | None, str]:
    """Run one SQL test; the exit code is None when it timed out."""
    app = f"api-smoke {name}"
    try:
        proc = subprocess.run(
            ["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", os.environ["HIVEMIND_TEST_USER_URL"], "-f", path],
            capture_output=True,
            text=True,
            env=dict(os.environ, PGAPPNAME=app),
            timeout=SQL_TEST_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as err:
        partial = "".join(_text(part) for part in (err.stdout, err.stderr))
        return None, f"{partial}timed out after {SQL_TEST_TIMEOUT_S}s; {_release_backend(app)}"
    return proc.returncode, proc.stdout + proc.stderr


def _text(output: str | bytes | None) -> str:
    if isinstance(output, bytes):
        return output.decode("utf-8", "replace")
    return output or ""


# Killing psql leaves its backend waiting until the server next talks to the client,
# still holding the test's locks; terminate it (the hivemind role may signal its own
# backends) after recording what it waited on and who blocked it.
_RELEASE_SQL = """
SELECT format('backend %s %s, wait %s/%s, blocked by %s; statement: %s',
         a.pid, a.state, a.wait_event_type, a.wait_event,
         coalesce((SELECT string_agg(format('pid %s (%s, %s, %s): %s', b.pid, b.usename, b.application_name,
                                            b.state, left(b.query, 200)), '; ')
                   FROM pg_stat_activity b WHERE b.pid = ANY (pg_blocking_pids(a.pid))), 'nobody'),
         left(a.query, 300)),
       pg_terminate_backend(a.pid)
FROM pg_stat_activity a
WHERE a.application_name = :'app' AND a.pid <> pg_backend_pid()
"""


def _release_backend(app: str) -> str:
    try:
        proc = subprocess.run(
            [
                "psql",
                "-X",
                "-At",
                "-F",
                " terminated: ",
                "-v",
                f"app={app}",
                "-d",
                os.environ["HIVEMIND_TEST_USER_URL"],
            ],
            input=_RELEASE_SQL,
            capture_output=True,
            text=True,
            timeout=DIAGNOSE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return f"diagnosing its backend timed out after {DIAGNOSE_TIMEOUT_S}s"
    return (proc.stdout + proc.stderr).strip() or "its backend was gone"


def _oom_kills() -> int | None:
    """The container memory cgroup's OOM kills so far; None where it is not readable (no cgroup v2)."""
    try:
        with open(CGROUP_MEMORY_EVENTS, encoding="ascii") as handle:
            for line in handle:
                key, _, value = line.partition(" ")
                if key == "oom_kill":
                    return int(value)
    except OSError:
        return None
    return None


def _memory_max() -> str:
    try:
        with open(CGROUP_MEMORY_MAX, encoding="ascii") as handle:
            return handle.read().strip()
    except OSError:
        return "unknown"


def sql_failure(rc: int | None, output: str, oom_kills_before: int | None, oom_kills_after: int | None) -> str:
    """How a failed script ended, as the last line of its failure text."""
    if rc is None:
        return f"psql timed out after {SQL_TEST_TIMEOUT_S}s"
    if rc >= 0:
        return f"psql exited {rc}"
    try:
        name = signal.Signals(-rc).name
    except ValueError:
        name = f"signal {-rc}"
    reason = f"psql was killed by {name}"
    if oom_kills_before is not None and oom_kills_after is not None and oom_kills_after > oom_kills_before:
        reason += f" from the container's memory cgroup OOM killer (memory.max {_memory_max()} bytes)"
    if not output.strip():
        reason += ", before printing anything"
    return reason


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def call(base: str, request: tuple[str, str, dict[str, Any] | None]) -> tuple[int, Any, str]:
    method, path, payload = request
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as err:
        status, raw = err.code, err.read()
    text = raw.decode("utf-8", "replace")
    try:
        return status, json.loads(text) if text.strip() else None, text
    except ValueError:
        return status, None, text


def wait_until_serving(base: str, proc: subprocess.Popen[bytes], log_path: str) -> None:
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"postgrest exited with {proc.returncode}; see {log_path}")
        try:
            if call(base, ("GET", "/rpc/get_sync_status", None))[0] == 200:
                return
        except OSError:
            pass
        time.sleep(1)
    raise RuntimeError(f"postgrest not serving after {STARTUP_TIMEOUT_S}s; see {log_path}")


def main(out: str, selected: list[str]) -> int:
    unknown = [name for name in selected if name not in call_names()]
    if unknown:
        print(f"no such api-smoke calls: {' '.join(unknown)}; --list names them")
        return UNREPORTED
    checks = [entry for entry in CHECKS if not selected or entry[0] in selected]
    sql_tests = [script for script in SQL_TESTS if not selected or f"sql/{script}" in selected]
    os.makedirs(out, exist_ok=True)
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    log_path = os.path.join(out, "postgrest.log")
    env = dict(
        os.environ,
        PGRST_DB_URI=os.environ["HIVEMIND_TEST_USER_URL"],
        PGRST_DB_SCHEMAS="hivemind_endpoints",
        PGRST_DB_ANON_ROLE="hivemind",
        PGRST_SERVER_HOST="127.0.0.1",
        PGRST_SERVER_PORT=str(port),
    )
    cases = os.path.join(out, "api-smoke.tsv")
    failed = 0
    with open(log_path, "w") as log, open(cases, "w", buffering=1) as tsv:
        proc = subprocess.Popen(["postgrest"], env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            try:
                wait_until_serving(base, proc, log_path)
            except RuntimeError as err:
                print(err)
                return UNREPORTED
            for name, request, check in checks:
                t0 = time.monotonic()
                try:
                    status, body, text = call(base, request)
                    check(status, body)
                    verdict, message = "pass", ""
                    print(f"ok   {name}")
                except OSError as err:
                    failed += 1
                    verdict, message = "fail", f"request failed: {err}"
                    print(f"FAIL {name}: {message}")
                except AssertionError as err:
                    failed += 1
                    verdict, message = "fail", str(err).replace("\t", " ").replace("\n", " ")[:300]
                    print(f"FAIL {name}: {message}\n     response: {text[:500]}")
                tsv.write(f"case\t{name}\t{verdict}\t{time.monotonic() - t0:.3f}\t{message}\n")
            for script in sql_tests:
                t0 = time.monotonic()
                print(f"run  sql/{script}")
                kills_before = _oom_kills()
                rc, output = run_sql_test(os.path.join(HERE, "..", script), f"sql/{script}")
                case_log = ""
                if rc == 0:
                    verdict, message = "pass", ""
                    print(f"ok   sql/{script}\n{output}")
                else:
                    failed += 1
                    reason = sql_failure(rc, output, kills_before, _oom_kills())
                    case_log = os.path.join(out, "sql", f"{script}.log")
                    os.makedirs(os.path.dirname(case_log), exist_ok=True)
                    with open(case_log, "w", encoding="utf-8") as handle:
                        handle.write("".join(f"{part}\n" for part in (output.rstrip(), reason) if part))
                    text = f"{reason}: {output.strip()}" if output.strip() else reason
                    verdict = "fail"
                    message = text.replace("\t", " ").replace("\n", " ")[-MESSAGE_TAIL_CHARS:]
                    print(f"FAIL sql/{script}: {reason}\n{output[-2000:]}")
                tsv.write(f"case\tsql/{script}\t{verdict}\t{time.monotonic() - t0:.3f}\t{message}\t{case_log}\n")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
    subprocess.run(
        [sys.executable, os.path.join(HERE, "junit_cases.py"), os.path.join(out, "api-smoke.xml"), "api-smoke", cases],
        check=True,
    )
    total = len(checks) + len(sql_tests)
    print(f"{total - failed}/{total} calls and scripts answered as expected")
    return TESTS_FAILED if failed else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--list"]:
        print("\n".join(call_names()))
        sys.exit(0)
    if len(sys.argv) < 2 or sys.argv[1].startswith("-"):
        print(f"usage: {sys.argv[0]} OUT_DIR [CALL...] | --list", file=sys.stderr)
        sys.exit(UNREPORTED)
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)
    try:
        sys.exit(main(sys.argv[1], sys.argv[2:]))
    except Exception:
        # Exit 1 would say every failure is recorded per call, though the calls after this one never ran.
        traceback.print_exc(file=sys.stdout)
        print("api-smoke step crashed; see the traceback above")
        sys.exit(UNREPORTED)
