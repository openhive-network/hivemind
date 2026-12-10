"""Guard the parallel post-sync finalization against the serial one, on a synced database.

The database is either of two, each disposable:

- the small fixture, named by HIVEMIND_FINALIZATION_SMALL_DB_URL: a database with
  hivemind installed and nothing synced (the test stack's HAF testnet), which the
  module first fills with small_fixture.sql's few thousand posts and votes, built
  to cover the cases below, and leaves with nothing synced again;
- a copy of a synced hivemind (the tavern step's clone of the shared fixture: HAF
  5M + CI's mocks + a hivemind sync), named by HIVEMIND_FINALIZATION_DB_URL.

On it the finalization's inputs are first put back into the state a massive sync leaves
them in: hive_votes in insertion order without its ordering mark, the posts' vote
aggregates and `children` stale, no feed cache, no vote notifications and no BM25
index, and the post data of a last massive batch not yet written (the newest
top-level posts missing, some older ones with a stale body). From that state the
finalization runs:

- serial, as before the split: the batch, CLUSTER of hive_votes on its order
  index, then recalculate_all_posts_votes_and_children (one range, one
  connection), then the BM25 build;
- parallel, as DbState runs it now (finalization_workers = 4), from each entry
  into the index phase: the index phase every entry runs
  (ensure_indexes_are_enabled with hive_posts' indexes and the hive_votes
  ordering deferred to finalization), with the BM25 build, after a frozen vacuum
  of hive_post_data, started first beside the rest; then finalization's ordering,
  which CLUSTERs hive_votes in post order and vacuums it, then the recompute over
  post id ranges on several connections, then hive_votes' other indexes and
  hive_posts' indexes. Entered from live or at --test-max-block, the batch comes before
  the index phase; entered from MASSIVE_WITH_INDEXES, after it, so it writes
  hive_votes through the indexes that index phase builds for the batches.

Both then fill the feed cache and the notifications (clear_muted_notifications,
the vote notification flush, the reputation scores) with the same code, and the
parallel result must equal the serial one: every hive_posts row, every hive_votes
row stored in the order index's (post_id, block_num, ...) order, marked as the
clustering one, hive_feed_cache, hive_notification_cache (on everything but the
drawn id), and the same valid indexes, BM25 included when pg_search is installed,
finding the same posts for the batch's new and replaced bodies.

The reputation notification rescore finalization leaves to live sync when reptracker
is behind hivemind's block gives the same notifications as the one it runs itself:
with the rescore pending, the writers keep the rows whatever their score, a live
range reptracker has not reached yet leaves the rows as they are, and the first one
it has reached rescores them to the serial result, once.

Planted defects show that the comparison sees what it guards: the recompute with
one of its ranges dropped and another applied twice leaves exactly the dropped
range's stale posts different, since the recompute writes absolute values, not
deltas; the hive_votes ordering with its CLUSTER left out, run on the
pre-finalization state before the serial run, is reported as out of order and
unmarked; a BM25 index built before the batch and missing its writes finds other
posts. They share the module's one setup and serial run, so the whole module
fits one suite wall on a loaded host.

The ordering's session raises maintenance_work_mem and max_parallel_maintenance_workers
to the ordering's floor, which the database server's shared_buffers and
max_parallel_workers bound, and keeps the server's values where they are higher.

The ordering drops hive_votes' primary key and unique constraint before its CLUSTER and
rebuilds them after it. Stopped between the two, a rerun (from the start's check or from
the index phase alone) leaves the CLUSTERed heap as it is and ends with both constraints
and the serial run's indexes.

On the 5M fixture the stop-and-rerun and rescore hand-over tests are skipped: they check
logic the small fixture covers, and at that scale only add run time.

Unlike a real initial sync, hive_votes and hive_posts keep their indexes through
the run (putting hive_votes back in insertion order drops and rebuilds its own). With
neither variable set every test is skipped.

  HIVEMIND_FINALIZATION_SMALL_DB_URL=postgresql://hivemind@<host>/haf_block_log \\
      python3 -m pytest tests/finalization/test_finalization_equality.py
  HIVEMIND_FINALIZATION_DB_URL=postgresql://hivemind@<host>/<clone> \\
      python3 -m pytest tests/finalization/test_finalization_equality.py
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import psycopg2
import psycopg2.extensions
import pytest

import hive.db.schema as schema_module
from hive.db.adapter import Db
from hive.db.db_state import DbState
from hive.db.schema import bm25_index_sql

_SMALL_URL = os.environ.get('HIVEMIND_FINALIZATION_SMALL_DB_URL')
_URL = _SMALL_URL or os.environ.get('HIVEMIND_FINALIZATION_DB_URL')

pytestmark = pytest.mark.skipif(
    not _URL,
    reason='neither HIVEMIND_FINALIZATION_SMALL_DB_URL nor HIVEMIND_FINALIZATION_DB_URL names a disposable database',
)
# Tests of the finalization's logic, not of its scale: the small fixture runs them for every change, and on
# the 5M fixture they took 725 s of the suite's 2100 s wall.
_small_fixture_only = pytest.mark.skipif(
    not _SMALL_URL, reason='the small fixture checks this for every change; at 5M it adds only run time'
)

_SQL_SCRIPTS = Path(__file__).resolve().parents[2] / 'hive' / 'db' / 'sql_scripts'
_SMALL_FIXTURE = Path(__file__).resolve().with_name('small_fixture.sql')
_SMALL_FIXTURE_DROP = Path(__file__).resolve().with_name('small_fixture_drop.sql')
# What small_fixture.sql and the finalization change besides rows, saved before the fixture is built
# and put back after the module.
_SMALL_FIXTURE_STATE = """
SELECT (SELECT current_block_num FROM hafd.contexts WHERE name = 'hivemind_app'),
       (SELECT last_completed_block_num FROM hivemind_app.hive_state),
       (SELECT last_value FROM hivemind_app.hive_posts_id_seq),
       (SELECT is_called FROM hivemind_app.hive_posts_id_seq),
       (SELECT last_value FROM hivemind_app.hive_permlink_data_id_seq),
       (SELECT is_called FROM hivemind_app.hive_permlink_data_id_seq),
       to_regclass('hivemind_app.hive_post_data_bm25_idx') IS NOT NULL
"""
# The SQL of the pieces under test, loaded from this tree in case the clone was synced by another one.
_FINALIZATION_SCRIPTS = ('update_posts_rshares.sql', 'reputation_notification_scores.sql')
_WORKERS = 4
_ORDER_INDEX = 'hive_votes_post_id_block_num_rshares_vote_is_effective_idx'
_ORDER_COLUMNS = 'post_id, block_num, rshares, is_effective'
_OUT_OF_ORDER = f'hive_votes rows following a greater ({_ORDER_COLUMNS})'
_BM25_INDEX = 'hive_post_data_bm25_idx'
_RECOMPUTED_COLUMNS = ('children', 'abs_rshares', 'vote_rshares', 'total_votes', 'net_votes', 'sc_hot', 'sc_trend')
_RECOMPUTED = ', '.join(_RECOMPUTED_COLUMNS)
# The new top-level posts, and the older ones edited, of the last massive batch.
_BATCH_POSTS = 20
# A word no post has: the body the batch's edited posts had before it.
_STALE_BODY = 'festalebodymarker'
# Each compared table and the row it is compared on.
_TABLES = {
    'hive_posts': 'to_jsonb(t)',
    'hive_votes': 'to_jsonb(t)',
    'hive_feed_cache': 'to_jsonb(t)',
    'hive_notification_cache': "to_jsonb(t) - 'id'",
}
# hive_votes' rows replaced by fe_votes_unordered's, in its heap order: its indexes and the
# constraints they back are dropped for the copy and rebuilt from the copied heap, as a
# CLUSTER rebuilds them, so none is marked clustering.
_RESTORE_UNORDERED_VOTES = """
DO $$
DECLARE
  __drop TEXT[];
  __rebuild TEXT[];
  __sql TEXT;
BEGIN
  -- A synchronized scan may start in the middle of the heap.
  SET LOCAL synchronize_seqscans = off;
  SELECT
      array_agg(CASE WHEN c.oid IS NULL
                  THEN format('DROP INDEX %s', i.indexrelid::REGCLASS)
                  ELSE format('ALTER TABLE hivemind_app.hive_votes DROP CONSTRAINT %I', c.conname)
                END)
    , array_agg(CASE WHEN c.oid IS NULL
                  THEN pg_get_indexdef(i.indexrelid)
                  ELSE format('ALTER TABLE hivemind_app.hive_votes ADD CONSTRAINT %I %s', c.conname, pg_get_constraintdef(c.oid))
                END)
  INTO __drop, __rebuild
  FROM pg_index i
  LEFT JOIN pg_constraint c
    ON c.conindid = i.indexrelid AND c.conrelid = i.indrelid AND c.contype IN ('p', 'u', 'x')
  WHERE i.indrelid = 'hivemind_app.hive_votes'::REGCLASS;
  FOREACH __sql IN ARRAY COALESCE(__drop, '{}') LOOP
    EXECUTE __sql;
  END LOOP;
  TRUNCATE TABLE hivemind_app.hive_votes;
  INSERT INTO hivemind_app.hive_votes SELECT * FROM fe_votes_unordered;
  FOREACH __sql IN ARRAY COALESCE(__rebuild, '{}') LOOP
    EXECUTE __sql;
  END LOOP;
END
$$
"""
_INDEXES = """
SELECT pg_get_indexdef(i.indexrelid) AS definition
FROM pg_index i
JOIN pg_class c ON c.oid = i.indrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'hivemind_app'
"""


def _row(alias: str) -> str:
    """The recomputed columns of `alias`, as a row."""
    return '(' + ', '.join(f'{alias}.{column}' for column in _RECOMPUTED_COLUMNS) + ')'


class _ClusterSkippingDb(Db):
    """A connection, and its clones, that leave out the CLUSTER ordering hive_votes."""

    def clone(self, name: str) -> Db:
        return _ClusterSkippingDb(self._url, name)

    def query_no_return(self, sql: str, **kwargs: Any) -> None:
        if not sql.lstrip().startswith('CLUSTER '):
            super().query_no_return(sql, **kwargs)


class _StopBeforeConstraintsDb(Db):
    """A connection, and its clones, that stop the process at the rebuild of hive_votes' constraints."""

    def clone(self, name: str) -> Db:
        return _StopBeforeConstraintsDb(self._url, name)

    def query_no_return(self, sql: str, **kwargs: Any) -> None:
        if sql.lstrip().startswith('CREATE UNIQUE INDEX'):
            raise _Stopped(sql)
        super().query_no_return(sql, **kwargs)


class _Stopped(Exception):
    """The process stopped by _StopBeforeConstraintsDb."""


class _Finalization:
    """The database under test, its pre-finalization state saved in temporary tables of `conn`."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.conn = psycopg2.connect(url, application_name='finalization_equality')
        self.conn.autocommit = True
        self.db = Db(url, 'finalization_equality')
        self.search = bool(self.one("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_search')"))
        self.unclustered_problems: dict[str, Any] = {}
        self.serial_hits: dict[str, list[int]] = {}
        self.small_fixture_saved: tuple[Any, ...] | None = None

    def run(self, sql: str) -> None:
        with self.conn.cursor() as cur:
            cur.execute(sql)

    def one(self, sql: str) -> Any:
        with self.conn.cursor() as cur:
            cur.execute(sql)
            row = cur.fetchone()
        if row is None:
            raise AssertionError(f'no row from {sql}')
        return row[0]

    def column(self, sql: str) -> list[Any]:
        with self.conn.cursor() as cur:
            cur.execute(sql)
            return [row[0] for row in cur.fetchall()]

    def build_small_fixture(self) -> None:
        """small_fixture.sql's rows in place of any post, vote or notification, what they replace saved."""
        with self.conn.cursor() as cur:
            cur.execute(_SMALL_FIXTURE_STATE)
            self.small_fixture_saved = cur.fetchone()
        self.run(_SMALL_FIXTURE_DROP.read_text(encoding='utf-8'))
        self.run(_SMALL_FIXTURE.read_text(encoding='utf-8'))

    def drop_small_fixture(self) -> None:
        """The database as build_small_fixture found it, less any row it replaced."""
        if self.small_fixture_saved is None:
            return
        block, completed, posts_id, posts_called, permlink_id, permlink_called, bm25 = self.small_fixture_saved
        self.run(_SMALL_FIXTURE_DROP.read_text(encoding='utf-8'))
        with self.conn.cursor() as cur:
            cur.execute("UPDATE hafd.contexts SET current_block_num = %s WHERE name = 'hivemind_app'", (block,))
            cur.execute('UPDATE hivemind_app.hive_state SET last_completed_block_num = %s', (completed,))
            cur.execute(
                "SELECT setval('hivemind_app.hive_posts_id_seq', %s, %s), "
                "setval('hivemind_app.hive_permlink_data_id_seq', %s, %s)",
                (posts_id, posts_called, permlink_id, permlink_called),
            )
        self.run(f'DROP INDEX IF EXISTS hivemind_app.{_BM25_INDEX}')
        if bm25:
            self.run(bm25_index_sql())

    def make_pre_finalization_state(self) -> None:
        """Bring the finalization's inputs to the state massive sync leaves, and save it."""
        self.run('CREATE TEMP TABLE fe_votes_unordered AS SELECT * FROM hivemind_app.hive_votes ORDER BY id')
        self.restore_votes()
        self.run(
            f"""
            UPDATE hivemind_app.hive_posts hp
            SET children = 0,
                abs_rshares = CASE WHEN v.voted THEN 0 ELSE hp.abs_rshares END,
                vote_rshares = CASE WHEN v.voted THEN 0 ELSE hp.vote_rshares END,
                total_votes = CASE WHEN v.voted THEN 0 ELSE hp.total_votes END,
                net_votes = CASE WHEN v.voted THEN 0 ELSE hp.net_votes END,
                sc_hot = CASE WHEN v.voted THEN 0 ELSE hp.sc_hot END,
                sc_trend = CASE WHEN v.voted THEN 0 ELSE hp.sc_trend END
            FROM (
                SELECT p.id, EXISTS (SELECT 1 FROM hivemind_app.hive_votes hv WHERE hv.post_id = p.id) AS voted
                FROM hivemind_app.hive_posts p
            ) v
            WHERE v.id = hp.id
            AND (hp.children != 0 OR (v.voted AND ({_RECOMPUTED}) IS DISTINCT FROM (0, 0, 0, 0, 0, 0, 0)))
            """
        )
        self.run('DELETE FROM hivemind_app.hive_notification_cache WHERE type_id = 17')
        self.run(f'CREATE TEMP TABLE fe_pre_posts AS SELECT id, {_RECOMPUTED} FROM hivemind_app.hive_posts')
        self.run('CREATE TEMP TABLE fe_pre_notifications AS SELECT * FROM hivemind_app.hive_notification_cache')
        self.run(
            f"""
            CREATE TEMP TABLE fe_batch_post_data AS
            (SELECT hpd.*, TRUE AS new FROM hivemind_app.hive_post_data hpd
             JOIN hivemind_app.hive_posts hp ON hp.id = hpd.id
             WHERE hp.depth = 0 AND hp.id > 0 ORDER BY hpd.id DESC LIMIT {_BATCH_POSTS})
            UNION ALL
            (SELECT hpd.*, FALSE FROM hivemind_app.hive_post_data hpd
             JOIN hivemind_app.hive_posts hp ON hp.id = hpd.id
             WHERE hp.depth = 0 AND hp.id > 0 ORDER BY hpd.id LIMIT {_BATCH_POSTS})
            """
        )
        if self.one('SELECT count(DISTINCT id) FROM fe_batch_post_data') != 2 * _BATCH_POSTS:
            raise AssertionError(f'the clone has fewer than {2 * _BATCH_POSTS} top-level posts with post data')
        self.restore_outputs()
        self.restore_post_data()

    def restore_votes(self) -> None:
        """hive_votes in the saved order, its order index unmarked."""
        self.run(_RESTORE_UNORDERED_VOTES)

    def restore_posts(self) -> None:
        self.run(
            f"""
            UPDATE hivemind_app.hive_posts hp SET ({_RECOMPUTED}) = {_row('p')}
            FROM fe_pre_posts p
            WHERE p.id = hp.id AND {_row('hp')} IS DISTINCT FROM {_row('p')}
            """
        )

    def give_posts_the_serial_values(self) -> None:
        """hive_posts' recomputed columns as the serial run left them, which the vote notifications are scored from."""
        self.run(
            f"""
            UPDATE hivemind_app.hive_posts hp SET ({_RECOMPUTED}) = {_row('s')}
            FROM fe_serial_posts s
            WHERE s.id = hp.id AND {_row('hp')} IS DISTINCT FROM {_row('s')}
            """
        )

    def restore_post_data(self) -> None:
        """hive_post_data as before the batch: its new posts missing, its edited ones with the stale body."""
        self.run('DELETE FROM hivemind_app.hive_post_data WHERE id IN (SELECT id FROM fe_batch_post_data WHERE new)')
        self.run(
            f"""
            UPDATE hivemind_app.hive_post_data SET body = '{_STALE_BODY}'
            WHERE id IN (SELECT id FROM fe_batch_post_data WHERE NOT new)
            """
        )

    def write_batch(self) -> None:
        """The batch's post data flush: its new posts inserted, its edited ones given their body."""
        self.run(
            """
            INSERT INTO hivemind_app.hive_post_data (id, title, body, json)
            SELECT id, title, body, json FROM fe_batch_post_data WHERE new
            """
        )
        self.run(
            """
            UPDATE hivemind_app.hive_post_data hpd SET body = b.body
            FROM fe_batch_post_data b
            WHERE b.id = hpd.id AND NOT b.new
            """
        )

    def restore_outputs(self) -> None:
        """No feed cache, the saved notifications and no BM25 index."""
        self.run('TRUNCATE TABLE hivemind_app.hive_feed_cache')
        self.restore_notifications()
        self.run(f'DROP INDEX IF EXISTS hivemind_app.{_BM25_INDEX}')

    def restore(self) -> None:
        self.restore_votes()
        self.restore_posts()
        self.restore_outputs()
        self.restore_post_data()

    def fill_outputs(self) -> None:
        """The finalization steps both arms share: feed cache and notifications."""
        head = self.one("SELECT hive.app_get_current_block_num('hivemind_app')")
        DbState._finish_hive_feed_cache(self.db, 0, head)
        self.fill_notifications_before_rescore()
        DbState._finish_reputation_notification_scores(self.db)

    def fill_notifications_before_rescore(self) -> None:
        DbState._finish_notification_cache(self.db)
        DbState._finish_vote_notifications(self.db)

    def restore_notifications(self) -> None:
        self.run('DELETE FROM hivemind_app.hive_notification_cache')
        self.run('INSERT INTO hivemind_app.hive_notification_cache SELECT * FROM fe_pre_notifications')

    def live_range(self, completed_block: int) -> None:
        """What a live range after `completed_block` runs of the deferred rescore, in its own transaction."""
        self.db.query_no_return('START TRANSACTION')
        DbState.rescore_pending_reputation_notifications(self.db, completed_block)
        self.db.query_no_return('COMMIT')

    def run_serial(self) -> None:
        self.write_batch()
        self.run(f'CLUSTER hivemind_app.hive_votes USING {_ORDER_INDEX}')
        self.run('SELECT hivemind_app.recalculate_all_posts_votes_and_children()')
        if self.search:
            self.run(bm25_index_sql())
        self.fill_outputs()

    def run_parallel(self, batch_after_index_phase: bool) -> None:
        with self.initial_sync():
            if not batch_after_index_phase:
                self.write_batch()
            self.run_index_phase(massive_batches_follow=batch_after_index_phase)
            if batch_after_index_phase:
                self.write_batch()
            with ThreadPoolExecutor(max_workers=1) as pool:
                search_index = DbState._start_bm25_index(pool)
                DbState._finish_votes_ordering(DbState.db())
                DbState._recalculate_all_posts_votes_and_children(self.db)
                DbState._restore_deferred_indexes()
                if search_index is not None:
                    search_index.result()
        self.fill_outputs()

    @staticmethod
    def initial_sync() -> Any:
        """DbState as an initial sync leaving MASSIVE_WITHOUT_INDEXES finds it."""
        return patch.multiple(
            DbState,
            _initial_sync=True,
            _indexes_were_enabled=False,
            _indexes_were_disabled=True,
            _deferred_index_tables=[],
            _votes_order_deferred=False,
            _votes_ordering=None,
            _post_data_frozen=False,
        )

    @staticmethod
    def run_index_phase(massive_batches_follow: bool) -> None:
        """The index phase, as each entry into it from MASSIVE_WITHOUT_INDEXES runs it (hive/indexer/sync.py)."""
        DbState.ensure_indexes_are_enabled(defer_to_finalization=True, massive_batches_follow=massive_batches_follow)

    def save_serial(self) -> None:
        for table, row in _TABLES.items():
            self.run(f'CREATE TEMP TABLE fe_serial_{table} AS SELECT {row} AS r FROM hivemind_app.{table} t')
        self.run(f'CREATE TEMP TABLE fe_serial_posts AS SELECT id, {_RECOMPUTED} FROM hivemind_app.hive_posts')
        self.run(f'CREATE TEMP TABLE fe_serial_indexes AS {_INDEXES}')
        self.serial_hits = self.search_hits()

    def search_hits(self) -> dict[str, list[int]]:
        """The top-level posts the BM25 index finds for the batch's replaced bodies and for its new posts' ids."""
        if not self.search:
            return {}
        newest = self.one('SELECT min(id) FROM fe_batch_post_data WHERE new')
        searches = {
            'stale body': f"hpd @@@ paradedb.parse('body:{_STALE_BODY}')",
            'newest posts': f'hpd @@@ paradedb.all() AND hpd.id >= {newest}',
        }
        return {
            name: self.one(
                f"""
                SELECT COALESCE(array_agg(s.id ORDER BY s.id), '{{}}') FROM (
                    SELECT hpd.id FROM hivemind_app.hive_post_data hpd
                    WHERE {condition} AND hivemind_app.is_top_level_post(hpd.id)
                ) s
                """
            )
            for name, condition in searches.items()
        }

    def differing_rows(self, table: str, condition: str = 'TRUE') -> int:
        """The rows of `table` the serial result lacks, plus those of the serial result `table` lacks.

        Only rows whose compared value `r` meets `condition` are counted.
        """
        live = f'SELECT r FROM (SELECT {_TABLES[table]} AS r FROM hivemind_app.{table} t) l WHERE {condition}'
        serial = f'SELECT r FROM fe_serial_{table} WHERE {condition}'
        return int(
            self.one(
                f"""
                SELECT count(*) FROM (
                    ({live} EXCEPT ALL {serial})
                    UNION ALL
                    ({serial} EXCEPT ALL {live})
                ) d
                """
            )
        )

    def votes_order_problems(self) -> dict[str, Any]:
        problems: dict[str, Any] = {}
        inverted = self.one(
            f"""
            SELECT count(*) FROM (
                SELECT ({_ORDER_COLUMNS}) < lag(({_ORDER_COLUMNS})) OVER (ORDER BY ctid) AS inverted
                FROM hivemind_app.hive_votes
            ) o WHERE o.inverted
            """
        )
        if inverted:
            problems[_OUT_OF_ORDER] = inverted
        if not self.one(
            f"SELECT indisclustered FROM pg_index WHERE indexrelid = 'hivemind_app.{_ORDER_INDEX}'::regclass"
        ):
            problems['ordering mark'] = f'{_ORDER_INDEX} is not marked as the clustering index'
        return problems

    def index_problems(self) -> dict[str, Any]:
        problems: dict[str, Any] = {}
        invalid = self.column(
            """
            SELECT i.indexrelid::regclass::text
            FROM pg_index i
            JOIN pg_class c ON c.oid = i.indrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'hivemind_app' AND NOT (i.indisvalid AND i.indisready)
            """
        )
        if invalid:
            problems['invalid indexes'] = invalid
        changed = self.column(
            f"""
            (({_INDEXES}) EXCEPT SELECT definition FROM fe_serial_indexes)
            UNION ALL
            (SELECT definition FROM fe_serial_indexes EXCEPT ({_INDEXES}))
            """
        )
        if changed:
            problems['indexes unlike the serial run'] = changed
        if self.search and not self.one(f"SELECT to_regclass('hivemind_app.{_BM25_INDEX}') IS NOT NULL"):
            problems['BM25 index'] = f'{_BM25_INDEX} was not built'
            return problems
        hits = self.search_hits()
        if hits != self.serial_hits:
            problems['BM25 hits unlike the serial run'] = {'serial': self.serial_hits, 'this run': hits}
        return problems

    def differences(self) -> dict[str, Any]:
        """Everything the result differs in from the serial one, by what differs."""
        problems: dict[str, Any] = {f'{table} rows': n for table in _TABLES if (n := self.differing_rows(table))}
        return problems | self.votes_order_problems() | self.index_problems()

    def posts_unlike_the_serial_ones(self) -> int:
        """The posts whose recomputed values differ from the serial result's."""
        return int(
            self.one(
                f"""
                SELECT count(*) FROM hivemind_app.hive_posts hp JOIN fe_serial_posts s ON s.id = hp.id
                WHERE {_row('hp')} IS DISTINCT FROM {_row('s')}
                """
            )
        )

    def order_without_cluster(self) -> dict[str, Any]:
        """The ordering problems hive_votes is left with by its ordering with the CLUSTER left out.

        The constraints and batch indexes the ordering drops are rebuilt after it, as its caller does.
        """
        db = _ClusterSkippingDb(self.url, 'finalization_equality_unclustered')
        try:
            DbState._order_hive_votes_by_post(db)
        finally:
            db.close()
        DbState.ensure_votes_constraints(DbState.db())
        DbState._build_missing_votes_indexes(DbState.db(), DbState._VOTES_BATCH_INDEXES)
        return self.votes_order_problems()

    def votes_constraints(self) -> list[str]:
        return self.column(
            """
            SELECT conname || ' ' || pg_get_constraintdef(oid) FROM pg_constraint
            WHERE conrelid = 'hivemind_app.hive_votes'::regclass AND contype IN ('p', 'u') ORDER BY conname
            """
        )

    def votes_indexes_unlike_the_serial_ones(self) -> list[str]:
        votes = "definition LIKE '% ON hivemind_app.hive_votes %'"
        return self.column(
            f"""
            ((SELECT definition FROM ({_INDEXES}) i WHERE {votes}) EXCEPT SELECT definition FROM fe_serial_indexes WHERE {votes})
            UNION ALL
            (SELECT definition FROM fe_serial_indexes WHERE {votes} EXCEPT SELECT definition FROM ({_INDEXES}) i WHERE {votes})
            """
        )

    def stale_post_ids(self) -> list[int]:
        """The posts whose saved pre-finalization values differ from the serial result's."""
        return self.column(
            f"""
            SELECT p.id FROM fe_pre_posts p JOIN fe_serial_posts s ON s.id = p.id
            WHERE {_row('p')} IS DISTINCT FROM {_row('s')}
            ORDER BY p.id
            """
        )


@pytest.fixture(scope='module')
def finalization() -> Iterator[_Finalization]:
    """The database under test in its pre-finalization state, with the serial finalization's result saved."""
    assert _URL is not None
    fin = _Finalization(_URL)
    saved = (DbState._db, DbState.finalization_workers, Db.max_connections, schema_module.pg_search_available)
    DbState._db = fin.db
    DbState.finalization_workers = _WORKERS
    # The index phase runs its tasks on Db.max_connections threads; the hive_votes task waits
    # for the BM25 one, so they need two at least.
    Db.set_max_connections(fin.db)
    schema_module.pg_search_available = fin.search
    try:
        if _SMALL_URL:
            fin.build_small_fixture()
        for script in _FINALIZATION_SCRIPTS:
            fin.db.query_no_return((_SQL_SCRIPTS / script).read_text(encoding='utf-8'))
        fin.make_pre_finalization_state()
        if not fin.votes_order_problems().get(_OUT_OF_ORDER):
            raise AssertionError(
                'hive_votes is in post order before finalization, so the ordering check measures nothing'
            )
        # Leaves the rows and their heap order as they are, so the serial run starts from the same state.
        fin.unclustered_problems = fin.order_without_cluster()
        fin.run_serial()
        fin.save_serial()
        if not fin.stale_post_ids():
            raise AssertionError('no post is stale before finalization, so the recompute check measures nothing')
        problems = fin.votes_order_problems() | fin.index_problems()
        if problems:
            raise AssertionError(f'the serial finalization itself left {problems}')
        new_ids = fin.column('SELECT id FROM fe_batch_post_data WHERE new')
        if fin.search and (fin.serial_hits['stale body'] or not set(new_ids) <= set(fin.serial_hits['newest posts'])):
            raise AssertionError(f'the serial BM25 build does not reflect the batch: {fin.serial_hits}')
        yield fin
    finally:
        try:
            fin.drop_small_fixture()
        finally:
            DbState._db, DbState.finalization_workers, Db.max_connections, schema_module.pg_search_available = saved
            fin.db.close()
            fin.conn.close()


def _recompute_ranges() -> list[tuple[int, int]]:
    max_id = DbState.db().query_one('SELECT COALESCE(MAX(id), 0) FROM hivemind_app.hive_posts')
    return DbState._post_id_ranges(max_id, DbState.finalization_workers * DbState._RECOMPUTE_RANGES_PER_WORKER)


@pytest.mark.parametrize(
    'batch_after_index_phase',
    [pytest.param(False, id='from live or test-max-block'), pytest.param(True, id='from MASSIVE_WITH_INDEXES')],
)
def test_the_parallel_finalization_gives_the_serial_ones_data(
    finalization: _Finalization, batch_after_index_phase: bool
) -> None:
    finalization.restore()
    assert finalization.votes_order_problems() and finalization.posts_unlike_the_serial_ones(), (
        'the pre-finalization state equals the serial result, so the check measures nothing'
    )

    finalization.run_parallel(batch_after_index_phase)

    assert finalization.differences() == {}


def test_a_bm25_index_that_missed_the_batchs_writes_finds_other_posts(finalization: _Finalization) -> None:
    if not finalization.search:
        pytest.skip('pg_search is not installed, so no BM25 index is built')
    finalization.restore_outputs()
    finalization.restore_post_data()

    DbState._restore_bm25_index(DbState.db())

    hits = finalization.search_hits()
    assert hits['stale body'] == finalization.column('SELECT id FROM fe_batch_post_data WHERE NOT new ORDER BY id')
    assert not set(finalization.column('SELECT id FROM fe_batch_post_data WHERE new')) & set(hits['newest posts'])


def test_a_recompute_with_a_range_dropped_and_another_applied_twice_differs_in_the_dropped_ranges_stale_posts(
    finalization: _Finalization, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = finalization.stale_post_ids()
    ranges = _recompute_ranges()
    stale_ranges = [r for r in ranges if any(r[0] <= post_id <= r[1] for post_id in stale)]
    if len(stale_ranges) < 2:
        raise AssertionError(
            f'stale posts lie in {len(stale_ranges)} recompute range(s), so the check measures nothing'
        )
    dropped, repeated = stale_ranges[len(stale_ranges) // 2], stale_ranges[0]
    monkeypatch.setattr(
        DbState,
        '_post_id_ranges',
        classmethod(lambda cls, max_id, count: [*(r for r in ranges if r != dropped), repeated]),
    )
    finalization.restore_posts()

    DbState._recalculate_all_posts_votes_and_children(DbState.db())

    stale_in_dropped = sum(1 for post_id in stale if dropped[0] <= post_id <= dropped[1])
    assert finalization.differing_rows('hive_posts') == 2 * stale_in_dropped


def test_an_ordering_without_its_cluster_is_reported_out_of_order_and_unmarked(finalization: _Finalization) -> None:
    problems = finalization.unclustered_problems

    assert set(problems) == {_OUT_OF_ORDER, 'ordering mark'}
    assert problems['ordering mark'] == f'{_ORDER_INDEX} is not marked as the clustering index'


@_small_fixture_only
@pytest.mark.parametrize(
    'checked_at_start',
    [pytest.param(True, id='rebuilt at the start'), pytest.param(False, id='rebuilt by the index phase')],
)
def test_a_stop_after_the_cluster_skips_the_ordering_on_the_rerun_and_ends_with_every_constraint(
    finalization: _Finalization, checked_at_start: bool
) -> None:
    constraints = finalization.votes_constraints()
    assert len(constraints) == 2, f'hive_votes has constraints {constraints}, not its primary key and unique one'
    finalization.restore_votes()
    table = 'hivemind_app.hive_votes'
    stopping = _StopBeforeConstraintsDb(finalization.url, 'finalization_equality_stopped')
    try:
        with pytest.raises(_Stopped):
            DbState._order_and_restore_hive_votes(stopping, table)
    finally:
        stopping.close()
    assert finalization.votes_constraints() == []
    assert finalization.votes_order_problems() == {}, 'the stop came before the CLUSTER, so the check measures nothing'
    heap = finalization.one(f"SELECT relfilenode FROM pg_class WHERE oid = '{table}'::regclass")

    if checked_at_start:
        DbState.ensure_votes_constraints(DbState.db())
    DbState._order_and_restore_hive_votes(DbState.db(), table)

    assert finalization.one(f"SELECT relfilenode FROM pg_class WHERE oid = '{table}'::regclass") == heap, (
        'the rerun ordered hive_votes again'
    )
    assert finalization.votes_constraints() == constraints
    assert finalization.votes_order_problems() == {}
    assert finalization.differing_rows('hive_votes') == 0
    assert finalization.votes_indexes_unlike_the_serial_ones() == []


# Reputation-scored notifications written while the rescore is pending, scored from reputations
# behind their source's: half of them at 0, which the writers keep while the cut is deferred.
_STALE_GAP_SCORES = """
UPDATE hivemind_app.hive_notification_cache
SET score = CASE WHEN src % 2 = 0 THEN 0 ELSE score + 7 END
WHERE type_id IN (11, 12, 13, 14, 15, 16)
  AND block_num > (SELECT percentile_disc(0.5) WITHIN GROUP (ORDER BY block_num)
                   FROM hivemind_app.hive_notification_cache WHERE type_id IN (11, 12, 13, 14, 15, 16))
"""


_NOT_REPUTATION_SCORED = "(r->>'type_id')::INT NOT IN (11, 12, 13, 14, 15, 16)"


@_small_fixture_only
def test_a_rescore_left_to_live_sync_gives_the_notifications_of_a_finalization_that_waited(
    finalization: _Finalization,
) -> None:
    head = finalization.one("SELECT hive.app_get_current_block_num('hivemind_app')")
    reptracker = finalization.one("SELECT hive.app_get_current_block_num('reptracker_app')")
    # The tests before this one leave hive_posts as their planted defects made it.
    finalization.give_posts_the_serial_values()
    finalization.restore_notifications()
    finalization.fill_notifications_before_rescore()
    unscored = finalization.differing_rows('hive_notification_cache', _NOT_REPUTATION_SCORED)
    if unscored:
        raise AssertionError(
            f'{unscored} notifications the rescore does not touch differ from the serial ones before it runs'
        )
    try:
        DbState._defer_reputation_notification_scores(DbState.db(), head)
        assert finalization.one('SELECT hivemind_app.reputation_notification_cut_deferred()') is True, (
            'with the rescore pending, the writers must keep a row whatever its score'
        )
        finalization.run(_STALE_GAP_SCORES)
        gap = finalization.differing_rows('hive_notification_cache')
        assert gap, 'the gap notifications equal the rescored ones, so the check measures nothing'

        finalization.live_range(reptracker + 1)
        assert finalization.differing_rows('hive_notification_cache') == gap, 'rescored before reptracker had its block'
        assert finalization.one('SELECT count(*) FROM hivemind_app._reputation_rescore_pending') == 1

        finalization.live_range(reptracker)
        assert finalization.differing_rows('hive_notification_cache') == 0
        assert finalization.one('SELECT count(*) FROM hivemind_app._reputation_rescore_pending') == 0
        assert finalization.one('SELECT hivemind_app.reputation_notification_cut_deferred()') is False

        finalization.run(_STALE_GAP_SCORES)
        restaled = finalization.differing_rows('hive_notification_cache')
        finalization.live_range(reptracker)
        assert finalization.differing_rows('hive_notification_cache') == restaled, 'the rescore ran a second time'
    finally:
        finalization.run('DELETE FROM hivemind_app._reputation_rescore_pending')


_MB = 2**20
_GB = 2**30


@pytest.mark.parametrize(
    ('server', 'floor', 'session'),
    [
        pytest.param(('64MB', '2', '8'), '1GB', (lambda eighth: min(_GB, eighth), '4'), id='below the floor'),
        pytest.param(('16GB', '12', '8'), '1GB', (lambda eighth: 16 * _GB, '12'), id='above the floor'),
        pytest.param(('64MB', '2', '8'), '1TB', (lambda eighth: eighth, '4'), id='floor above the server'),
        pytest.param(('64MB', '2', '8'), '0', (lambda eighth: 64 * _MB, '2'), id='turned off'),
        pytest.param(('64MB', '2', '2'), '1GB', (lambda eighth: min(_GB, eighth), '2'), id='few parallel workers'),
    ],
)
def test_the_ordering_raises_its_sessions_maintenance_settings_to_its_floor_and_keeps_higher_ones(
    server: tuple[str, str, str], floor: str, session: tuple[Callable[[int], int], str]
) -> None:
    """The floor follows the server's settings, whatever the RAM of the indexer's host."""
    assert _URL is not None
    db = Db(_URL, 'finalization_equality_order_settings')
    try:
        db.query_no_return(f"SET maintenance_work_mem = '{server[0]}'")
        db.query_no_return(f'SET max_parallel_maintenance_workers = {server[1]}')
        db.query_no_return(f'SET max_parallel_workers = {server[2]}')
        shared_buffers_eighth = db.query_one("SELECT pg_size_bytes(current_setting('shared_buffers')) / 8")
        with (
            patch.object(DbState, 'votes_order_maintenance_work_mem', floor),
            patch('hive.utils.misc.psutil.virtual_memory', lambda: MagicMock(total=2**40)),
        ):
            DbState._raise_votes_order_maintenance_settings(db)

        settings = (
            db.query_one("SELECT pg_size_bytes(current_setting('maintenance_work_mem'))"),
            db.query_one('SHOW max_parallel_maintenance_workers'),
        )
        assert settings == (session[0](shared_buffers_eighth), session[1])
    finally:
        db.close()
