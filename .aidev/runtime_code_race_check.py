"""Check that hivemind processes starting together all load the runtime code.

setup_runtime_code's GRANTs, ALTER DEFAULT PRIVILEGES and CREATE OR REPLACE statements update
catalog rows other sessions running them update too, and PostgreSQL fails the second writer with
"tuple concurrently updated" instead of waiting. On the installed hivemind, as the schema owner,
as DbState.initialize runs it:

- held: with the runtime-code lock held by another session, setup_runtime_code waits for it
  (its session waits on an advisory lock) and finishes once it is released;
- concurrent: two setup_runtime_code calls started together, ROUNDS times, both succeed;
- grants: with hivemind_user's grants revoked, the grant script run in two plain sessions together
  (no runtime-code lock), ROUNDS times, succeeds in both and restores every grant;
- external: with the grants revoked and a session outside hivemind holding an uncommitted GRANT on
  hivemind_app, setup_runtime_code waits for it, fails once with "tuple concurrently updated" when it
  commits, retries and succeeds.

  python3 .aidev/runtime_code_race_check.py <hivemind url> <reputation tracker schema>
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import psycopg2

from hive.db.adapter import Db
from hive.db.schema import setup_runtime_code

ROUNDS = 2
WAIT_S = 600
HELD_S = 3

GRANT_SCRIPT = (Path(__file__).parent.parent / 'hive/db/sql_scripts/grant_hivemind_user.sql').read_text()
SCHEMAS = ('hivemind_app', 'hivemind_endpoints', 'hivemind_postgrest_utilities')
# What the grant script grants hivemind_user and the ACLs lack, on the relations the schema owner owns.
MISSING_GRANTS = """
SELECT
  (SELECT count(*) FROM pg_namespace n
   WHERE n.nspname = ANY(%(schemas)s)
     AND NOT EXISTS (SELECT NULL FROM aclexplode(n.nspacl) a
                     WHERE a.grantee = 'hivemind_user'::regrole AND a.privilege_type = 'USAGE'))
  + (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = ANY(%(schemas)s) AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
       AND c.relowner = (SELECT oid FROM pg_roles WHERE rolname = current_user)
       AND NOT EXISTS (SELECT NULL FROM aclexplode(c.relacl) a
                       WHERE a.grantee = 'hivemind_user'::regrole AND a.privilege_type = 'SELECT'))
  + (SELECT count(*) FROM pg_namespace n
     WHERE n.nspname = ANY(%(schemas)s)
       AND NOT EXISTS (SELECT NULL FROM pg_default_acl d, aclexplode(d.defaclacl) a
                       WHERE d.defaclnamespace = n.oid AND d.defaclobjtype = 'r'
                         AND d.defaclrole = (SELECT oid FROM pg_roles WHERE rolname = current_user)
                         AND a.grantee = 'hivemind_user'::regrole AND a.privilege_type = 'SELECT'))
"""


def _owner_session(url: str, reptracker_schema: str, name: str) -> Db:
    db = Db(url, f'runtime_code_race_check_{name}')
    db.query_no_return(f"SET SEARCH_PATH TO {reptracker_schema}")
    db.query_no_return("SET custom.swagger_url = '{hivemind-host}'")
    return db


def _run_setups(
    url: str,
    reptracker_schema: str,
    names: list[str],
    while_running: Callable[[list[threading.Thread]], None] | None = None,
) -> dict[str, BaseException]:
    """Run setup_runtime_code in one session per name, started together; the errors they raised, by name."""
    sessions = {name: _owner_session(url, reptracker_schema, name) for name in names}
    errors: dict[str, BaseException] = {}
    barrier = threading.Barrier(len(names))

    def run(name: str) -> None:
        barrier.wait()
        try:
            setup_runtime_code(sessions[name])
        except psycopg2.Error as err:
            errors[name] = err

    threads = [threading.Thread(target=run, args=(name,), name=name) for name in names]
    for thread in threads:
        thread.start()
    if while_running is not None:
        while_running(threads)
    for thread in threads:
        thread.join(WAIT_S)
        if thread.is_alive():
            raise AssertionError(f"setup_runtime_code in session {thread.name} did not finish in {WAIT_S} s")
    for db in sessions.values():
        db.close()
    return errors


def check_held(url: str, reptracker_schema: str) -> None:
    holder = psycopg2.connect(url, application_name='runtime_code_race_check holder')
    holder.autocommit = True
    cur = holder.cursor()
    cur.execute("SELECT pg_advisory_lock(hashtext('hivemind_setup_runtime_code'))")

    def while_held(threads: list[threading.Thread]) -> None:
        time.sleep(HELD_S)
        if not threads[0].is_alive():
            raise AssertionError("setup_runtime_code finished while another session held the runtime-code lock")
        cur.execute(
            "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
            "WHERE l.locktype = 'advisory' AND NOT l.granted "
            "AND a.application_name = 'hivemind_runtime_code_race_check_held'"
        )
        waiting = cur.fetchone()[0]
        if waiting != 1:
            raise AssertionError(f"setup_runtime_code's session waits on {waiting} advisory locks, not 1")
        cur.execute("SELECT pg_advisory_unlock(hashtext('hivemind_setup_runtime_code'))")

    try:
        errors = _run_setups(url, reptracker_schema, ['held'], while_held)
    finally:
        holder.close()
    if errors:
        raise AssertionError(f"setup_runtime_code after the lock was released failed: {errors['held']}")
    print("held: setup_runtime_code waited for the runtime-code lock and finished once it was released")


def check_concurrent(url: str, reptracker_schema: str) -> None:
    for round_no in range(1, ROUNDS + 1):
        started = time.monotonic()
        errors = _run_setups(url, reptracker_schema, ['first', 'second'])
        if errors:
            failed = ', '.join(f"{name}: {err}" for name, err in sorted(errors.items()))
            raise AssertionError(f"round {round_no}: concurrent setup_runtime_code failed ({failed})")
        print(
            f"concurrent round {round_no}: both setup_runtime_code calls succeeded in {time.monotonic() - started:.1f} s"
        )


def _connect(url: str, name: str) -> psycopg2.extensions.connection:
    conn = psycopg2.connect(url, application_name=f'runtime_code_race_check {name}')
    conn.autocommit = True
    return conn


def _revoke_grants(url: str) -> None:
    with closing(_connect(url, 'revoke')) as conn, conn.cursor() as cur:
        for schema in SCHEMAS:
            cur.execute(f"REVOKE USAGE ON SCHEMA {schema} FROM hivemind_user")
            cur.execute(f"REVOKE SELECT ON ALL TABLES IN SCHEMA {schema} FROM hivemind_user")
            cur.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} REVOKE SELECT ON TABLES FROM hivemind_user")
        cur.execute(MISSING_GRANTS, {'schemas': list(SCHEMAS)})
        if cur.fetchone()[0] == 0:
            raise AssertionError("revoking hivemind_user's grants left none missing")


def _missing_grants(url: str) -> int:
    with closing(_connect(url, 'acl')) as conn, conn.cursor() as cur:
        cur.execute(MISSING_GRANTS, {'schemas': list(SCHEMAS)})
        return int(cur.fetchone()[0])


def _restore_grants(url: str) -> None:
    with closing(_connect(url, 'restore')) as conn, conn.cursor() as cur:
        cur.execute(GRANT_SCRIPT)


def _run_grant_scripts(url: str, names: list[str]) -> dict[str, BaseException]:
    """Run the grant script in one plain session per name, started together; the errors they raised, by name."""
    conns = {name: _connect(url, f'grants {name}') for name in names}
    errors: dict[str, BaseException] = {}
    barrier = threading.Barrier(len(names))

    def run(name: str) -> None:
        barrier.wait()
        try:
            with conns[name].cursor() as cur:
                cur.execute(GRANT_SCRIPT)
        except psycopg2.Error as err:
            errors[name] = err

    threads = [threading.Thread(target=run, args=(name,), name=name) for name in names]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT_S)
        if thread.is_alive():
            raise AssertionError(f"the grant script in session {thread.name} did not finish in {WAIT_S} s")
    for conn in conns.values():
        conn.close()
    return errors


def check_grants(url: str) -> None:
    for round_no in range(1, ROUNDS + 1):
        _revoke_grants(url)
        errors = _run_grant_scripts(url, ['first', 'second'])
        if errors:
            failed = ', '.join(f"{name}: {err}" for name, err in sorted(errors.items()))
            raise AssertionError(f"round {round_no}: concurrent grant scripts failed ({failed})")
        missing = _missing_grants(url)
        if missing:
            raise AssertionError(f"round {round_no}: {missing} grants still missing after both grant scripts")
        print(f"grants round {round_no}: both grant scripts succeeded and every grant is in place")


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def check_external(url: str, reptracker_schema: str) -> None:
    _revoke_grants(url)
    holder = psycopg2.connect(url, application_name='runtime_code_race_check external holder')
    cur = holder.cursor()
    cur.execute("GRANT USAGE ON SCHEMA hivemind_app TO hivemind_user")
    records = _Records()
    logging.getLogger('hive.db.schema').addHandler(records)

    def while_holding(threads: list[threading.Thread]) -> None:
        deadline = time.monotonic() + WAIT_S
        watcher = _connect(url, 'external watcher')
        try:
            with watcher.cursor() as watch:
                while True:
                    watch.execute(
                        "SELECT count(*) FROM pg_stat_activity WHERE wait_event = 'transactionid' "
                        "AND application_name = 'hivemind_runtime_code_race_check_external'"
                    )
                    if watch.fetchone()[0] == 1:
                        break
                    if not threads[0].is_alive() or time.monotonic() > deadline:
                        raise AssertionError("setup_runtime_code never waited on the external session's GRANT")
                    time.sleep(0.1)
        finally:
            watcher.close()
        holder.commit()

    try:
        errors = _run_setups(url, reptracker_schema, ['external'], while_holding)
    finally:
        logging.getLogger('hive.db.schema').removeHandler(records)
        holder.close()
    if errors:
        raise AssertionError(f"setup_runtime_code racing an external GRANT failed: {errors['external']}")
    if not any('another session updated the same catalog row' in message for message in records.messages):
        raise AssertionError(f"setup_runtime_code logged no retry of a catalog conflict: {records.messages}")
    missing = _missing_grants(url)
    if missing:
        raise AssertionError(f"{missing} grants missing after setup_runtime_code")
    print("external: setup_runtime_code retried the conflict with the external GRANT and restored every grant")


def main(url: str, reptracker_schema: str) -> int:
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s %(threadName)s %(name)s: %(message)s')
    try:
        check_held(url, reptracker_schema)
        check_concurrent(url, reptracker_schema)
        check_grants(url)
        check_external(url, reptracker_schema)
    except AssertionError as err:
        print(f"runtime code race check failed: {err}")
        return 1
    finally:
        _restore_grants(url)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1], sys.argv[2]))
