"""Check that hivemind processes starting together all load the runtime code.

setup_runtime_code's GRANTs, ALTER DEFAULT PRIVILEGES and CREATE OR REPLACE statements update
catalog rows other sessions running them update too, and PostgreSQL fails the second writer with
"tuple concurrently updated" instead of waiting. On the installed hivemind, as the schema owner,
as DbState.initialize runs it:

- held: with the runtime-code lock held by another session, setup_runtime_code waits for it
  (its session waits on an advisory lock) and finishes once it is released;
- concurrent: two setup_runtime_code calls started together, ROUNDS times, both succeed.

  python3 .aidev/runtime_code_race_check.py <hivemind url> <reputation tracker schema>
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections.abc import Callable

import psycopg2

from hive.db.adapter import Db
from hive.db.schema import setup_runtime_code

ROUNDS = 2
WAIT_S = 600
HELD_S = 3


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


def main(url: str, reptracker_schema: str) -> int:
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s %(threadName)s %(name)s: %(message)s')
    try:
        check_held(url, reptracker_schema)
        check_concurrent(url, reptracker_schema)
    except AssertionError as err:
        print(f"runtime code race check failed: {err}")
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1], sys.argv[2]))
