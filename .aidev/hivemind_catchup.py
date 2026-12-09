#!/usr/bin/env python3
"""Sync a finalized hivemind on through MASSIVE_WITH_INDEXES batches and compare it with a direct sync.

    hivemind_catchup.py OUT_DIR

An initial sync skips MASSIVE_WITH_INDEXES (its context stages are
MASSIVE_WITHOUT_INDEXES down to 101 blocks from the head, then live), so no
other check runs a batch with indexes: neither the hive_votes indexes the switch
builds nor the votes lane's incremental rshares update (blocks.py), which a
catch-up's finalization does not redo. Production runs them on every catch-up of
101 blocks to 2M blocks. This step:

1. takes two clones of the shared synced hivemind (hivemind_tavern.clone_fixture),
   the reference and the catch-up, and in each removes hivemind, as
   scripts/ci/hive-sync.sh does, and sets its schema up again from this tree (the
   plpython3u functions as haf_admin through the provider). Only the template's
   HAF replay and reputation tracker are used, so on a schema revision miss any
   template does: the newest;
2. syncs the reference straight to CATCH_UP_END and then the catch-up to
   CATCH_UP_START, both in batches of FROM_SCRATCH_BATCH_BLOCKS: initial syncs,
   which --test-max-block finalizes, giving the catch-up's context the catch-up
   stages;
3. ends the range of HAF's last stage analysis of the catch-up's context there
   (the initial sync's covered up to the head; HAF analyzes again only when it
   ends) and syncs the catch-up on to CATCH_UP_END: as HAF's head is less than
   2M blocks ahead, inside the catch-up stages' MASSIVE_WITH_INDEXES, in batches of
   1000 blocks, then finalized again; and requires its log to show those batches.
   With --catch-up-fk-drop-blocks at the 2M of the stage, the batches run with the
   foreign keys in place, as production's catch-ups nearer the head than its 50000
   blocks do, and the log must show no FK drop;
4. compares the posts' rshares, children and payout columns (COMPARED) of both
   clones, post by post (author, permlink, counter_deleted), except where only one
   sync path maintains a column (_EXPRESSIONS), and prints the first differing
   posts.

The syncs run one at a time, each with the pools of SYNC_POOL_FLAGS, as the
fixture's server (max_connections 100, 97 of them for roles without SUPERUSER) also
serves the other `concurrent` full suites and other workflows' runs. A sync
holds, for its whole run, root, admin_for_sync, massive_instance,
stage_b_instance, OpsPrefetch, LockWaits, the 12 connections of the per-phase
DbAdapterHolders and the 2 of each of the 3 partitioned phases
(--massive-*-workers): 24. On top of
those its peak is the index restore at the switch to finalization, which runs
one connection per registered table (14 and reptracker's account_reputations,
DbState._restore_indexes_in_threads, on Db.max_connections threads, which no
flag bounds) and up to 3 more for the hive_votes constraints and batch indexes:
18. Finalization's Part 0 (BM25, the hive_votes indexes, the fills and 2
recompute connections) and the vacuums (2) hold fewer. So the step holds at
most about 42 connections, where its two syncs from scratch side by side, with
the default pools (30 each), held about 96 at their index restores and ran out
of slots. The other concurrent suites hold about 45 at their peaks: `checks`'s
tavern step a PostgREST pool of 20, `finalization`'s equality test about 22
(its index phase on Db.max_connections threads, as above, beside its own
connections), and a few psql sessions. 42 + 45 fits the 97 slots, with about
10 left for other workflows' runs on the same server, which this step cannot
bound.

Each sync's output goes to OUT_DIR/catch-up-<name>.log. The clones are dropped,
also when the run fails.

Exits 0 when the catch-up ran MASSIVE_WITH_INDEXES batches and matches the
reference; 1 when it did not (the step's own verdict); 2 for any other failure
(a sync failing, the provider refusing, a crash); SKIP (77) only when the host
has no shared hivemind provider configured. The last line printed is the reason.
"""

import os
import re
import subprocess
import sys
import tempfile
import traceback
from typing import Any

import hivemind_tavern

STEP = "catch-up"
# Under 2M blocks (MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS) from the fixture's HAF head, 5000024 (seed.sh's
# MAX_BLOCK, which the mocks' wrapper of hive.get_estimated_hive_head_block returns and the stages measure the
# distance to), so the catch-up stages give the catch-up MASSIVE_WITH_INDEXES. As low as that allows: the syncs
# from scratch to it are most of the step's time, and the 2016 chain grows heavy from 3.1M. Its 10000 blocks hold
# about 8 hours of the chain's votes and payouts.
CATCH_UP_START = 3010000
CATCH_UP_END = 3020000
# seed.sh's: no community operation is processed below it.
COMMUNITY_START_BLOCK = 4998000
# The syncs from scratch take batches of this many blocks (--massive-sync-batch-blocks), which changes no synced
# data (.aidev/batch_order_check.sql). A batch pays its round trips to the provider whatever its size: from
# session24 to steem-3, across the sites' VPN, about 7.7 s, so the default 10000 blocks would spend 40 minutes on
# round trips alone to 3M.
FROM_SCRATCH_BATCH_BLOCKS = 100000
REPTRACKER_SCHEMA = "reptracker_app"
# The columns the votes lane (rshares, votes), the posts phase (children) and the payouts phase write.
COMPARED = (
    "abs_rshares",
    "vote_rshares",
    "total_votes",
    "net_votes",
    "sc_hot",
    "sc_trend",
    "children",
    "payout",
    "pending_payout",
    "payout_at",
    "last_payout_at",
    "is_paidout",
    "total_payout_value",
    "curator_payout_value",
    "author_rewards",
    "cashout_time",
)
# Some columns are compared only where both sync paths maintain them. A deleted version's (counter_deleted > 0)
# vote aggregates and scores stay as they were when it was deleted: a catch-up wrote them before the deletion,
# while an initial sync writes them in its finalization recompute, which skips deleted versions. Readers read
# neither, as deleted versions are hidden.
_LIVE_VERSION = "case when p.counter_deleted <> 0 then 'deleted' else p.{0}::text end"
_EXPRESSIONS = {
    "abs_rshares": _LIVE_VERSION,
    "vote_rshares": _LIVE_VERSION,
    "total_votes": _LIVE_VERSION,
    "net_votes": _LIVE_VERSION,
    "sc_hot": _LIVE_VERSION,
    "sc_trend": _LIVE_VERSION,
}
BUCKETS = 256
SHOWN_DIFFERENCES = 20
_POSTS_SQL = f"""select abs(hashtext(a.name || '/' || pd.permlink)) % {BUCKETS} as bucket,
        concat_ws(E'\\t', a.name, pd.permlink, p.counter_deleted,
            {', '.join(_EXPRESSIONS.get(c, 'p.{0}').format(c) for c in COMPARED)}) as post
    from hivemind_app.hive_posts p
    join hivemind_app.hive_accounts a on a.id = p.author_id
    join hivemind_app.hive_permlink_data pd on pd.id = p.permlink_id
    where p.id <> 0"""
_STAGE_SWITCH_RE = re.compile(r"Switched to `([^`]+)` mode")
_BATCH_RE = re.compile(r"\[PHASE-SUMMARY\] blocks=(\d+)-(\d+)")
_FK_DROP = "Dropping foreign keys"
# The catch-up's batches, all within MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS of the head, keep the foreign keys.
_CATCH_UP_FK_DROP_BLOCKS = 2000000
# Every sync's pools, bounded as the docstring counts. 2 keeps the partitioned massive phases (production's 4)
# rather than the single-connection path 1 selects; the pool sizes change no synced data.
SYNC_POOL_FLAGS = (
    "--massive-vote-workers=2",
    "--massive-post-workers=2",
    "--massive-payout-workers=2",
    "--finalization-workers=2",
    "--vacuum-workers=2",
)


class CheckFailed(RuntimeError):
    """The catch-up did not run MASSIVE_WITH_INDEXES batches or does not match the reference."""


class SyncFailed(RuntimeError):
    """A sync exited non-zero or stopped short of its block."""


def _psql(url: str, sql: str) -> str:
    proc = subprocess.run(
        ["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-d", url], input=sql, capture_output=True, text=True
    )
    if proc.returncode != 0:
        raise hivemind_tavern.ProviderError(f"{url.split('@')[-1]}: {proc.stderr.strip()}")
    return proc.stdout


def _newest_template(miss: hivemind_tavern.RevisionMiss) -> Any | int:
    templates = hivemind_tavern.list_templates(miss.api_url)
    if not templates:
        print("the shared hivemind service holds no template to take HAF's 5M replay from")
        return hivemind_tavern.UNREPORTED
    print(
        f"advisory: no hivemind fixture for schema revision {miss.revision}; resyncing hivemind in clones of "
        f"{templates[0].database}, whose HAF replay and reputation tracker are the same"
    )
    return templates[0]


class _ProviderAdmin:
    """The admin connection hive.db.schema.setup takes, running each statement in `clone` as haf_admin through
    the provider: a clone admits no haf_admin session, and the schema's plpython3u functions need one."""

    def __init__(self, clone: hivemind_tavern.Clone) -> None:
        self._clone = clone

    def query(self, sql: str) -> None:
        hivemind_tavern.run_admin_script(self._clone, sql)

    query_no_return = query


def _reinstall_hivemind(clone: hivemind_tavern.Clone) -> None:
    """Remove hivemind's context and schema, as scripts/ci/hive-sync.sh does before a sync from scratch, and set
    the schema up again from this tree as `hive build_schema` does, so that `hive sync` starts from block 0."""
    _psql(clone.url, "select hive.app_remove_context('hivemind_app'); drop schema if exists hivemind_app cascade;")
    if hivemind_tavern.ROOT not in sys.path:
        sys.path.insert(0, hivemind_tavern.ROOT)
    from hive.conf import SCHEMA_OWNER_NAME
    from hive.db.adapter import Db
    from hive.db.schema import setup

    db = Db(clone.url, "catch_up_setup")
    owner = db.impersonated_clone("catch_up_setup_owner", SCHEMA_OWNER_NAME)
    try:
        setup(db=owner, admin_db=_ProviderAdmin(clone))
    finally:
        owner.close()
        db.close()
    print(f"reinstalled hivemind in {clone.database}", flush=True)


def _end_analyzed_stage_range(url: str) -> None:
    """End the range HAF's last stage analysis covers at the context's last batch, so the next iteration analyzes
    the stages again. HAF analyzes them only when that range ends (hive.is_stages_analyze_required), and the
    initial sync's analysis covered up to the head, past the block --test-max-block stopped it at: without this
    the catch-up would carry on in its MASSIVE_WITHOUT_INDEXES."""
    stage = _psql(
        url,
        "update hafd.contexts set loop.end_block_range = (loop).current_batch_end where name = 'hivemind_app' "
        "returning ((loop).current_stage).name;",
    ).strip()
    print(f"ended the {stage} stage's analyzed range at the catch-up's start, so HAF analyzes the stages again")


def _sync(url: str, max_block: int, log_path: str, work: str, *extra: str) -> None:
    """`hive sync` of this tree on `url` to `max_block`, with the flags of seed.sh's direct sync, SYNC_POOL_FLAGS
    and `extra`; raise SyncFailed when it exits non-zero or stops short of `max_block`."""
    args = [
        sys.executable, "-m", "hive.cli", "sync",
        "--log-mask-sensitive-data",
        f"--pid-file={os.path.join(work, os.path.basename(log_path))}.pid",
        f"--test-max-block={max_block}",
        "--test-profile=False",
        f"--database-url={url}",
        f"--community-start-block={COMMUNITY_START_BLOCK}",
        f"--reptracker-schema-name={REPTRACKER_SCHEMA}",
        "--swagger-url={hivemind-host}",
        *SYNC_POOL_FLAGS,
        *extra,
    ]  # fmt: skip
    env = dict(os.environ, PYTHONPATH=hivemind_tavern.ROOT, PYTHONUNBUFFERED="1")
    print(f"syncing {url.rsplit('/', 1)[-1]} to {max_block}: {log_path}", flush=True)
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(args, cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        rc = proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    completed = None
    if rc == 0:
        completed = int(_psql(url, "select last_completed_block_num from hivemind_app.hive_state;"))
    print(f"{'ok  ' if completed == max_block else 'FAIL'} sync to {max_block}: exit {rc}, completed {completed}")
    if completed != max_block:
        raise SyncFailed(f"the sync to {max_block} did not complete its blocks; see {log_path}")


def massive_with_indexes_batches(log: str) -> list[tuple[int, int]]:
    """The block ranges of the batches a sync log reports while in the MASSIVE_WITH_INDEXES stage."""
    stage = None
    batches = []
    for line in log.splitlines():
        switch = _STAGE_SWITCH_RE.search(line)
        if switch:
            stage = switch.group(1)
            continue
        batch = _BATCH_RE.search(line)
        if batch and stage == "MASSIVE_WITH_INDEXES":
            batches.append((int(batch.group(1)), int(batch.group(2))))
    return batches


def _bucket_digests(url: str) -> dict[int, str]:
    rows = _psql(
        url,
        f"select bucket, count(*) || ' ' || md5(string_agg(post, E'\\n' order by post)) "
        f"from ({_POSTS_SQL}) posts group by bucket;",
    )
    return {int(bucket): digest for bucket, digest in (line.split("|", 1) for line in rows.splitlines())}


def _bucket_posts(url: str, buckets: list[int]) -> dict[str, list[str]]:
    rows = _psql(url, f"select post from ({_POSTS_SQL}) posts where bucket in ({', '.join(map(str, buckets))});")
    posts: dict[str, list[str]] = {}
    for line in rows.splitlines():
        fields = line.split("\t")
        posts["/".join(fields[:3])] = fields[3:]
    return posts


def differences(reference: dict[str, list[str]], catch_up: dict[str, list[str]]) -> list[str]:
    """One line per post whose COMPARED columns differ, or that only one side has."""
    found = []
    for key in sorted(reference.keys() | catch_up.keys()):
        if key not in catch_up:
            found.append(f"{key}: only in the direct sync")
        elif key not in reference:
            found.append(f"{key}: only in the catch-up")
        elif reference[key] != catch_up[key]:
            columns = [
                f"{name} {direct} != {caught_up}"
                for name, direct, caught_up in zip(COMPARED, reference[key], catch_up[key], strict=True)
                if direct != caught_up
            ]
            found.append(f"{key}: {', '.join(columns)}")
    return found


def _compare(reference_url: str, catch_up_url: str) -> None:
    """Raise CheckFailed naming the first differing posts when the two clones' COMPARED columns differ."""
    reference = _bucket_digests(reference_url)
    catch_up = _bucket_digests(catch_up_url)
    posts = sum(int(digest.split(" ", 1)[0]) for digest in reference.values())
    differing = sorted(b for b in reference.keys() | catch_up.keys() if reference.get(b) != catch_up.get(b))
    if not differing:
        print(f"the {posts} posts' {', '.join(COMPARED)} match the direct sync's")
        return
    shown = differences(_bucket_posts(reference_url, differing[:8]), _bucket_posts(catch_up_url, differing[:8]))
    for line in shown[:SHOWN_DIFFERENCES]:
        print(f"  {line}")
    raise CheckFailed(
        f"the catch-up's posts differ from the direct sync's in {len(differing)} of {BUCKETS} buckets of "
        f"{posts} posts ({len(shown)} differing posts in the first {min(len(differing), 8)} buckets, "
        f"first {min(len(shown), SHOWN_DIFFERENCES)} above)"
    )


def _check_catch_up_log(log_path: str) -> None:
    with open(log_path, encoding="utf-8", errors="replace") as handle:
        log = handle.read()
    batches = massive_with_indexes_batches(log)
    if not batches:
        raise CheckFailed(f"the catch-up from {CATCH_UP_START} logged no MASSIVE_WITH_INDEXES batch; see {log_path}")
    if _FK_DROP in log:
        raise CheckFailed(f"the catch-up from {CATCH_UP_START} dropped the foreign keys; see {log_path}")
    print(
        f"the catch-up ran {len(batches)} MASSIVE_WITH_INDEXES batches, blocks {batches[0][0]}-{batches[-1][1]}",
        flush=True,
    )


def _run(out: str, reference: hivemind_tavern.Clone, catch_up: hivemind_tavern.Clone) -> None:
    from_scratch = f"--massive-sync-batch-blocks={FROM_SCRATCH_BATCH_BLOCKS}"
    catch_up_log = os.path.join(out, f"{STEP}-catch-up.log")
    with tempfile.TemporaryDirectory() as work:
        _reinstall_hivemind(reference)
        _reinstall_hivemind(catch_up)
        _sync(reference.url, CATCH_UP_END, os.path.join(out, f"{STEP}-reference.log"), work, from_scratch)
        _sync(catch_up.url, CATCH_UP_START, os.path.join(out, f"{STEP}-first.log"), work, from_scratch)
        _end_analyzed_stage_range(catch_up.url)
        _sync(catch_up.url, CATCH_UP_END, catch_up_log, work, f"--catch-up-fk-drop-blocks={_CATCH_UP_FK_DROP_BLOCKS}")
    _check_catch_up_log(catch_up_log)
    _compare(reference.url, catch_up.url)


def main(out: str) -> int:
    os.makedirs(out, exist_ok=True)
    if hivemind_tavern.provider_address() is None:
        print(hivemind_tavern.NO_PROVIDER)
        return hivemind_tavern.SKIP
    clones = []
    try:
        for run in (f"{STEP}-reference", STEP):
            clone = hivemind_tavern.clone_fixture(run, _newest_template)
            if isinstance(clone, int):
                return clone if clone != hivemind_tavern.SKIP else hivemind_tavern.UNREPORTED
            clones.append(clone)
        try:
            _run(out, *clones)
        except CheckFailed as err:
            print(err)
            return hivemind_tavern.TESTS_FAILED
        except SyncFailed as err:
            print(err)
            return hivemind_tavern.UNREPORTED
    finally:
        for clone in clones:
            hivemind_tavern.drop_clone(clone)
    print(f"a catch-up from {CATCH_UP_START} to {CATCH_UP_END} through MASSIVE_WITH_INDEXES matches the direct sync")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(f"usage: {sys.argv[0]} OUT_DIR")
    try:
        sys.exit(main(sys.argv[1]))
    except hivemind_tavern.ProviderError as err:
        print(f"shared hivemind service: {err}")
        sys.exit(hivemind_tavern.UNREPORTED)
    except Exception:
        traceback.print_exc(file=sys.stdout)
        print("catch-up step crashed; see the traceback above")
        sys.exit(hivemind_tavern.UNREPORTED)
