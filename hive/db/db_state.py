"""Hive db state manager. Check if schema loaded, massive synced, etc."""

# pylint: disable=too-many-lines

import logging
import re
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed, wait
from contextlib import contextmanager
from time import perf_counter, sleep
from typing import Any

import psycopg2.errors
import psycopg2.extensions

import hive.db.schema as schema_module
from hive.conf import (
    APP_NAME,
    CATCH_UP_FK_DROP_BLOCKS,
    HIVE_POSTS_COMPACTION_HORIZON_POLL_SECONDS,
    MASSIVE_SYNC_BATCH_BLOCKS,
    MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS,
    REPTRACKER_SCHEMA_NAME,
    SCHEMA_NAME,
    SCHEMA_OWNER_NAME,
    SWAGGER_URL,
)
from hive.db.adapter import Db
from hive.db.index_build_memory import IndexBuildMemory
from hive.db.lock_blockers import BlockerWatch
from hive.db.schema import (
    SEED_LAST_COMPLETED_BLOCK,
    bm25_index_sql,
    perform_db_upgrade,
    recorded_table_schema,
    search_status,
    setup,
    setup_runtime_code,
    table_schema_digest,
    teardown,
)
from hive.db.visibility import (
    CHECK_CONNECTION_NAME,
    HorizonHolder,
    VisibilityWatch,
    horizon_holders,
    horizon_target,
    log_coverage,
)
from hive.indexer.auto_db_disposer import AutoDbDisposer
from hive.indexer.hive_db.haf_functions import blocks_behind_head, set_synchronization_stages
from hive.utils.communities_rank import update_communities_posts_and_rank
from hive.utils.misc import get_memory_amount
from hive.utils.payout_stats import PayoutStats
from hive.utils.stats import FinalOperationStatusManager as FOSM
from hive.version import GIT_REVISION

log = logging.getLogger(__name__)

_RUN_UPGRADE = (
    "run `hive upgrade_schema` (the docker image's `setup --upgrade-schema`), or `hive build_schema` (`setup`), "
    "which applies a pending table upgrade, before starting sync"
)


def _sleep(seconds: float) -> bool:
    sleep(seconds)
    return True


_SEARCH_REMEDY = (
    "replay hivemind on a HAF image that preloads pg_search, or apply the manual remedy "
    "in hivemind issue #488 (its 2026-11-16 description revision)"
)


class TableSchemaBehindError(Exception):
    """The database's tables are not at the schema this code reads and writes."""


class DbState:
    """Manages database state: sync status, migrations, etc."""

    _db: Db | None = None
    _admin_db = None  # Admin connection for privileged operations like ALTER SYSTEM

    # prop is true until massive sync complete
    _is_massive_sync = False
    _indexes_were_disabled = False
    _indexes_were_enabled = False
    _fk_were_disabled = False
    _fk_were_enabled = False
    _original_synchronous_commit_mode = None
    _original_fsync = None
    _original_full_page_writes = None
    _wal_safety_disable_attempted = False  # Track if we already tried to disable WAL safety
    _initial_sync: bool | None = None  # Cached: True until the first finalization commits last_completed_block
    _deferred_index_tables: list[str] = []  # Tables whose registered indexes wait for finalization's recompute
    _visibility_watch: VisibilityWatch | None = None
    _post_data_frozen = False  # hive_post_data vacuumed with FREEZE since its last massive write without indexes
    _votes_order_deferred = False  # hive_votes' ordering and index restore wait for finalization
    _posts_children_prepared = False  # prepare_posts_children ran beside the vacuums before the fills
    _votes_ordering: Future[None] | None = None  # the hive_votes ordering started beside the index phase's restores
    _votes_vacuum_owed = False  # the ordering's CLUSTER left hive_votes' visibility map empty

    # Tables that have registered indexes (via register_indexes.sql)
    _TABLES_WITH_REGISTERED_INDEXES = [
        'hive_feed_cache',
        'hive_posts',
        'hive_replies',
        'hive_votes',
        'hive_subscriptions',
        'hive_communities',
        'hive_moderation_log',
        'hive_notification_cache',
        'follows',
        'muted',
        'blacklisted',
        'follow_muted',
        'follow_blacklisted',
        'hive_accounts',
    ]

    # Tables with foreign key constraints
    _TABLES_WITH_FKS = [
        'hive_posts',
        'hive_votes',
        'hive_post_tags',
        'hive_reblogs',
        'hive_mentions',
    ]

    # Vacuums run at most this many at a time, each on a connection of its own; set
    # from --vacuum-workers. Not Db.max_connections: the server's slots are shared
    # with the other HAF apps.
    vacuum_workers = 4
    # Connections of finalization's range-split recompute; set from --finalization-workers.
    finalization_workers = 4
    # The hive_votes ordering session's maintenance_work_mem floor; set from
    # --votes-order-maintenance-work-mem.
    votes_order_maintenance_work_mem = '1GB'
    # The MASSIVE_WITHOUT_INDEXES batch the context's stages keep once an initial sync's
    # finalization gives them back the catch-up's; set from --massive-sync-batch-blocks.
    massive_sync_batch_blocks = MASSIVE_SYNC_BATCH_BLOCKS
    # Seconds hive_posts' post-live compaction waits for an older snapshot to end, None for no limit; set
    # from --compaction-horizon-wait.
    compaction_horizon_wait: int | None = None
    # Whether live sync compacts hive_posts when an initial sync's finalization left it owed; set from
    # --post-live-compaction.
    post_live_compaction = True
    # A MASSIVE_WITH_INDEXES catch-up nearer HAF's head keeps the foreign keys; set from --catch-up-fk-drop-blocks.
    catch_up_fk_drop_blocks = CATCH_UP_FK_DROP_BLOCKS
    _VACUUM_CONNECT_ATTEMPTS = 5
    _VACUUM_CONNECT_BACKOFF_SECONDS = 2.0
    _VISIBILITY_VACUUM_NAME = "visibility_vacuum"
    _COMPACTION_NAME = "compact_hive_posts"
    _COMPACTION_CHECK_NAME = "compaction_check"
    # The compaction's VACUUM FULL waits at most this long for its ACCESS EXCLUSIVE lock per attempt, then
    # backs off (at most _COMPACTION_LOCK_BACKOFF_MAX_SECONDS) and tries again (_under_lock_timeout): while
    # its request is pending, every reader of hive_posts, live blocks and the API's included, queues behind it.
    _COMPACTION_LOCK_TIMEOUT = '5s'
    _COMPACTION_LOCK_BACKOFF_MAX_SECONDS = 30.0
    # A compaction waiting for an older snapshot logs that it still waits every this many checks.
    _COMPACTION_WAIT_LOG_EVERY_CHECKS = 20
    # A pending reputation notification rescore logs its wait every this many live ranges.
    _REPTRACKER_LOG_EVERY_CHECKS = 100
    _rescore_wait_checks = 0
    # A sync with no live sync to follow polls reptracker this often for a pending rescore.
    _REPTRACKER_POLL_SECONDS = 1.0

    # Max retries for DDL operations that can deadlock with other HAF apps
    # (e.g. proxy-whitelist reading hivemind tables while hivemind drops FKs).
    _DDL_MAX_RETRIES = 5
    # An FK drop or restore waits at most this long for its locks, then tries again after
    # _FK_LOCK_RETRY_SECONDS: while its lock request is pending, the table's writers and
    # vacuums (and, for a drop, its readers) queue behind it. The retry stays flat so the FK
    # goes in within seconds of the lock freeing: live sync waits for the restore.
    _FK_LOCK_TIMEOUT = '5s'
    _FK_LOCK_RETRY_SECONDS = 2.0

    # A non-concurrent index build (PostgreSQL's own scan, which pg_search's
    # uses) reads hive_post_data with SnapshotAny and indexes, so detoasts, every
    # row version recently dead as of the xmin horizon at its start. Its own
    # snapshot is newer than that horizon whenever another transaction holds the
    # horizon back (e.g. a co-tenant's long index build), so once that
    # transaction ends, the build alone no longer keeps those versions' toast. Its ShareLock keeps VACUUM off the heap but not autovacuum off the
    # toast table, which is vacuumed as a relation of its own: that is what
    # removed the chunks a build then failed on with DataCorrupted (#492), so
    # toast autovacuum is off for the build. A dead version whose toast an
    # earlier vacuum removed (its heap and toast passes compute their horizons
    # separately, #450) fails the same way; a plain VACUUM prunes it, and the
    # build is retried once after it.
    _BM25_BUILD_ATTEMPTS = 2

    # The BM25 build waits for a VACUUM (FREEZE) of hive_post_data. On a table
    # massive sync has just written, the build's heap scan otherwise sets the
    # hint bits of every row (61 GB at mainnet scale) while the table's own
    # vacuum rewrites the same pages: 4765s against 922s on the frozen table (#548).
    _POST_DATA_TABLE = f'{SCHEMA_NAME}.hive_post_data'

    # During massive sync, autovacuum on hive_post_data races the flush
    # statement's toast reads of post bodies (missing/unexpected-chunk failures,
    # #342 — every observed hit was this table), so it is disabled there and
    # replaced by vacuums issued at chunk boundaries, when no flush statement is
    # running. Scope is deliberately this one table: the other hot tables have no
    # toast read path, and the 60-70M bed A/B measured their concurrent
    # autovacuums as free in wall time while boundary vacuums of them cost 9.5%
    # (563s of synchronous stalls). hive_post_data itself needed ~1 vacuum per
    # 10M blocks, so serializing it costs nothing.
    # Values are dead-tuple counts that trigger a vacuum at the next boundary.
    MASSIVE_VACUUM_THRESHOLDS = {
        'hive_post_data': 50000,
    }

    # Tables whose index restore an initial sync defers to finalization, after the
    # full recompute that rewrites most of their rows: with the indexes in place,
    # every new row version is inserted into each of them.
    _INDEX_RESTORE_DEFERRED_TABLES = ['hive_posts']

    # The registered index an initial sync rewrites hive_votes in the order of, before
    # restoring the table's other indexes. Massive sync appends votes in block order,
    # which leaves a post's votes about a heap page apart each, and reading a post's
    # votes was the API's largest source of heap reads. Votes older than about a week
    # no longer change, so the order outlives the sync. Any index led by post_id
    # stores a post's votes together; this one is a _VOTES_BATCH_INDEXES index, so
    # the switch to MASSIVE_WITH_INDEXES has already built it, and CLUSTER, which
    # needs a valid index to name the order, rebuilds it for finalization's
    # recompute, which reads the votes from it.
    _VOTES_ORDER_INDEX = 'hive_votes_post_id_block_num_rshares_vote_is_effective_idx'
    # The ordering session's floor for maintenance_work_mem and
    # max_parallel_maintenance_workers; a server setting above it is kept. CLUSTER
    # sorts the whole table in maintenance_work_mem: when its sorted runs (each about
    # that size) outnumber what the memory merges at once (one per 272kB of it), the
    # merge takes another pass over the table, as PostgreSQL's default 64MB does on
    # mainnet's 1.2 billion votes (130GB; about 190MB merges it in one). A parallel
    # index build gives each participant 32MB of it at least, so 64MB also leaves the
    # order index build, and CLUSTER's rebuild of the table's indexes, one worker
    # whatever max_parallel_maintenance_workers says. The floor is sized from the
    # database server, which need not be the indexer's host: the memory one at most an
    # eighth of its shared_buffers, the workers at most half its max_parallel_workers,
    # since the vacuums before finalization (or the other tables' index restores) run
    # beside the ordering on the server's own settings.
    _VOTES_ORDER_SHARED_BUFFERS_FRACTION = 8
    _VOTES_ORDER_WORKERS = 8
    # hive_votes' primary key and unique constraint, by name: the indexes massive sync
    # keeps, as its vote upsert names the unique one. CLUSTER rebuilds every index of the
    # table, each with a scan of the heap of its own after the rewrite, so the ordering
    # drops these two first and rebuilds them beside the table's registered indexes,
    # whose concurrent builds share one scan of the heap (synchronize_seqscans).
    _VOTES_CONSTRAINTS = {
        'hive_votes_pkey': ('PRIMARY KEY', 'id'),
        'hive_votes_voter_id_author_id_permlink_id_uk': ('UNIQUE', 'voter_id, author_id, permlink_id'),
    }
    # The registered hive_votes indexes MASSIVE_WITH_INDEXES batches read: they find a
    # batch's voted posts by block_num, and sum those posts' votes from the covering
    # index (update_posts_rshares). When the ordering waits for finalization, these are
    # built at the switch to that stage, and the ordering drops those but the
    # _VOTES_ORDER_INDEX before its CLUSTER, which would otherwise rebuild each with a
    # scan of the new heap of its own.
    _VOTES_BATCH_INDEXES = (
        'hive_votes_block_num_idx',
        'hive_votes_post_id_block_num_rshares_vote_is_effective_idx',
    )
    # Index builds hivemind runs at once beyond this many share this many sessions'
    # maintenance_work_mem (_share_maintenance_work_mem). The restore after the
    # hive_votes ordering builds every missing hive_votes index at once (five on
    # mainnet), where HAF's restore built the registered ones one after another beside
    # the two constraint builds, three sessions at a time; hive_posts' deferred restore
    # builds on finalization_workers connections what HAF's built on one. Shared,
    # the server's memory use stays about where it was, and each build still gets far
    # more than the one merge pass of its sort needs.
    _INDEX_BUILDS_SHARING_MEMORY = 3
    # The maintenance_work_mem hivemind's index builds hold. hive_posts' deferred
    # builds start when the recompute ends, beside hive_votes' builds still running,
    # each once those leave room for its share within the larger of the two groups'
    # totals (_hold_build_memory).
    _index_build_memory = IndexBuildMemory()

    # The full recompute splits the post ids into this many ranges per connection, so
    # that a connection finishing a sparse range early takes another.
    _RECOMPUTE_RANGES_PER_WORKER = 4
    # VACUUM (FULL, VERBOSE)'s report of the rows it copied and the dead ones it had to keep.
    _COMPACTION_FOUND = re.compile(r'found (\d+) removable, (\d+) nonremovable row versions in (\d+) pages')
    _COMPACTION_KEPT = re.compile(r'(\d+) dead row versions cannot be removed yet')
    _MAX_POST_ID = 2**31 - 1

    # Tables finalization (_finish_all_tables) writes; frozen by the vacuum after it, hive_posts
    # by its compaction in live sync (compact_hive_posts_if_owed).
    _FINALIZATION_WRITTEN_TABLES = [
        'hive_posts',
        'hive_feed_cache',
        'hive_mentions',
        'hive_communities',
        'hive_state',
        'hive_notification_cache',
        'hive_accounts',
    ]

    @staticmethod
    def _retry_ddl(fn: Callable[..., Any], description: str, max_retries: int | None = None) -> None:
        """Retry a DDL operation that may deadlock with other HAF apps.

        Other apps (proxy-whitelist, block explorer, etc.) may hold read locks
        on hivemind tables while hivemind needs AccessExclusiveLock for DDL
        (FK drop/restore, index drop/restore). These cross-app deadlocks are
        expected and transient — the other app's transaction will finish
        shortly.  The DDL operations are idempotent (already-dropped FKs are
        no-ops), so retrying is safe.
        """
        if max_retries is None:
            max_retries = DbState._DDL_MAX_RETRIES
        for attempt in range(1, max_retries + 1):
            try:
                fn()
                return
            except psycopg2.extensions.TransactionRollbackError:
                if attempt == max_retries:
                    log.error("DDL deadlock persisted after %d attempts: %s", max_retries, description)
                    raise
                log.warning(
                    "DDL deadlock on %s (attempt %d/%d), retrying after backoff",
                    description,
                    attempt,
                    max_retries,
                )
                sleep(1.0 * attempt)

    @classmethod
    def initialize(cls, enter_massive: bool, schema_upgrade: bool) -> None:
        """Perform startup database checks.

        1) Load schema if needed
        2) Run migrations if needed
        3) Check if massive sync has completed
        """

        log.info("Welcome to hive!")

        schema_loaded = cls._is_schema_loaded()
        table_schema_current = schema_loaded and cls._is_table_schema_current()
        if enter_massive and schema_loaded and not table_schema_current:
            raise TableSchemaBehindError(f"{cls._table_schema_behind_reason()}; {_RUN_UPGRADE}")

        db_setup_owner = cls.db().impersonated_clone('setup_owner', SCHEMA_OWNER_NAME)

        # create db schema if needed
        if not schema_loaded:
            log.info("Create db schema...")
            db_setup_admin = cls.db().clone('setup_admin')

            setup(admin_db=db_setup_admin, db=db_setup_owner)
            db_setup_admin.close()
        elif schema_upgrade is True or not table_schema_current:
            if not schema_upgrade:
                log.warning("%s; applying the table upgrade", cls._table_schema_behind_reason())
            log.info("Attempting to perform db schema upgrade...")
            db_setup_admin = cls.db().clone('setup_admin')
            perform_db_upgrade(admin_db=db_setup_admin, db=db_setup_owner)
            db_setup_admin.close()
            log.info("Database schema upgrade finished")

        cls._log_search_status()

        db_setup_owner.query_no_return(f"SET SEARCH_PATH TO {REPTRACKER_SCHEMA_NAME}")
        db_setup_owner.query_no_return(f"SET custom.swagger_url = '{SWAGGER_URL}'")
        setup_runtime_code(db=db_setup_owner)

        db_setup_owner.close()

    @classmethod
    def _log_search_status(cls) -> None:
        """Log, in one line, whether full-text search works and, when it does not, why and what to do."""
        status = search_status(cls.db())
        schema_module.pg_search_available = status.usable
        off = "full-text search (find_text, find_similar) is off"
        if not status.package_available:
            log.warning("%s: this PostgreSQL server has no pg_search package; %s", off, _SEARCH_REMEDY)
        elif not status.preloaded:
            log.warning("%s: pg_search is not in shared_preload_libraries; %s", off, _SEARCH_REMEDY)
        elif not status.extension_installed:
            log.warning("%s: the pg_search extension is not installed in this database; %s", off, _SEARCH_REMEDY)
        elif not status.function_present:
            log.warning("%s: %s.is_top_level_post is missing; %s", off, SCHEMA_NAME, _SEARCH_REMEDY)
        elif not status.index_present:
            if cls.is_initial_sync():
                log.info("Full-text search index hive_post_data_bm25_idx will be built at the end of the initial sync")
            else:
                log.warning("%s: the index hive_post_data_bm25_idx is missing; %s", off, _SEARCH_REMEDY)
        elif not status.index_valid:
            log.warning("%s: the index hive_post_data_bm25_idx is INVALID; %s", off, _SEARCH_REMEDY)
        else:
            log.info("Full-text search is ready (pg_search with a valid hive_post_data_bm25_idx)")

    @classmethod
    def _is_table_schema_current(cls) -> bool:
        return recorded_table_schema(cls.db()) == table_schema_digest()

    @classmethod
    def _table_schema_behind_reason(cls) -> str:
        recorded = recorded_table_schema(cls.db())
        return (
            f"hivemind's table schema is behind this code: the database records table upgrade "
            f"{recorded[:12] if recorded else 'none'}, this code's is {table_schema_digest()[:12]}"
        )

    @classmethod
    def pending_install_work(cls) -> list[str]:
        """What an install (build_schema / upgrade_schema) would change in the database; empty when nothing."""
        if not cls._is_schema_loaded():
            return ["the hivemind schema is not installed"]
        pending = []
        if not cls._is_table_schema_current():
            pending.append(cls._table_schema_behind_reason())
        runtime_revision = cls.db().query_one(f"SELECT hivemind_git_rev FROM {SCHEMA_NAME}.hive_state")
        if runtime_revision != GIT_REVISION:
            pending.append(f"the runtime code is of revision {runtime_revision}, this code is {GIT_REVISION}")
        return pending

    @classmethod
    def install_lock_holders(cls, app_name: str) -> str:
        """The sessions holding `app_name`'s HAF application or installer lock, as HAF's lock NOTICEs name them."""
        holders = cls.db().query_one(
            "SELECT string_agg(format('%%s (pid=%%s)', a.application_name, a.pid), ', ' ORDER BY a.pid) "
            "FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
            "WHERE l.locktype = 'advisory' AND l.granted AND l.pid <> pg_backend_pid() "
            "AND l.objid = hashtext(:app_name) "
            "AND l.classid IN (hashtext('hive_fork_manager_app_lock'), hashtext('hive_fork_manager_app_installer_lock'))",
            app_name=app_name,
        )
        return holders or '(unknown: released since)'

    @classmethod
    def _ensure_tables_exist(cls, tables: Sequence[str]) -> None:
        """Raise TableSchemaBehindError naming those of `tables` that are not in the database."""
        missing = cls.db().query_col(
            "SELECT t FROM unnest(CAST(:tables AS TEXT[])) t WHERE to_regclass(:schema || '.' || t) IS NULL",
            tables=list(tables),
            schema=SCHEMA_NAME,
        )
        if missing:
            names = ', '.join(f'{SCHEMA_NAME}.{t}' for t in missing)
            raise TableSchemaBehindError(f"hivemind's table schema is behind this code: no {names}; {_RUN_UPGRADE}")

    @classmethod
    def teardown(cls) -> None:
        """Drop all tables in db."""
        teardown(cls.db())

    @classmethod
    def db(cls) -> Db:
        """Get a db adapter instance."""
        if not cls._db:
            cls._db = Db.instance()
        return cls._db

    @classmethod
    def admin_db(cls):
        """Get or create admin db connection for privileged operations.

        Created lazily to avoid being captured in active_connections_before snapshot.
        May return None if base db is not available.
        """
        if cls._admin_db is None and cls._db is not None:
            cls._admin_db = cls._db.clone('admin_for_sync')
        return cls._admin_db

    @classmethod
    def close_admin_db(cls) -> None:
        """Close admin db connection after massive sync completes."""
        if cls._admin_db:
            cls._admin_db.close()
            cls._admin_db = None

    @classmethod
    def set_massive_sync(cls, is_massive: bool) -> None:
        cls._is_massive_sync = is_massive

    @classmethod
    def is_massive_sync(cls):
        """Check if we're still in the process of massive sync."""
        return cls._is_massive_sync

    @classmethod
    def _execute_query(cls, db: Db, sql: str, explain: bool = False) -> None:
        time_start = perf_counter()

        log.info("[MASSIVE] Attempting to execute query: `%s'...", sql)

        db.explain().query_no_return(sql) if explain else db.query_no_return(sql)

        time_end = perf_counter()
        log.info("[MASSIVE] Query `%s' done in %.4fs", sql, time_end - time_start)

    @classmethod
    def _execute_query_with_modified_work_mem(
        cls, db: Db, sql: str, explain: bool = False, value: str | None = None, separate_transaction: bool = True
    ) -> None:
        divide_factor = 64
        _value = value or f'{int(get_memory_amount() / divide_factor)}MB'

        sql_show_work_mem = 'SHOW work_mem;'
        work_mem_before = db.query_one(sql_show_work_mem)

        if separate_transaction:
            db.query('START TRANSACTION')

        db.query_no_return(sql='SET LOCAL work_mem = :work_mem', work_mem=_value)
        work_mem_local = db.query_one(sql_show_work_mem)

        message = f'SET work_mem was ineffective; given: {_value} before: {work_mem_before} now: {work_mem_local}'
        assert work_mem_local == _value, message

        cls._execute_query(db, sql, explain)

        if separate_transaction:
            db.query('COMMIT')

            work_mem_after = db.query_one(sql_show_work_mem)
            assert work_mem_after == work_mem_before, f'work_mem was changed: {work_mem_before} -> {work_mem_after}'

    @classmethod
    def _drop_all_registered_indexes(cls) -> None:
        """Drop all HAF-registered indexes for the hivemind_app context."""
        log.info("[MASSIVE] Dropping all registered indexes")
        time_start = perf_counter()
        cls._retry_ddl(
            lambda: cls.db().query_no_return("SELECT hive.app_save_and_drop_indexes('hivemind_app')"),
            "drop all registered indexes",
        )
        log.info("[MASSIVE] Dropped all registered indexes in %.4fs", perf_counter() - time_start)

    @classmethod
    def _restore_indexes_per_table(cls, db: Db, full_table_name: str, synchronized_scans: bool = False) -> None:
        """Restore indexes for a single table using HAF API. Runs in a thread.

        With `synchronized_scans`, the builds' heap scans join a concurrent scan of
        the table where it is (synchronize_seqscans); an index build sorts what it
        reads, so where its scan starts does not change the index.
        """
        with AutoDbDisposer(db, f'restore_idx_{full_table_name}') as db_mgr:
            if synchronized_scans:
                db_mgr.db.query_no_return("SET synchronize_seqscans = on")
            log.info("[MASSIVE] Restoring indexes for %s", full_table_name)
            time_start = perf_counter()
            cls._retry_ddl(
                lambda: db_mgr.db.query_no_return(
                    f"SELECT hive.app_restore_indexes('hivemind_app', '{full_table_name}')"
                ),
                f"restore indexes on {full_table_name}",
            )
            log.info("[MASSIVE] Restored indexes for %s in %.4fs", full_table_name, perf_counter() - time_start)

    @classmethod
    def _order_hive_votes_by_post(cls, db: Db) -> None:
        """Rewrite hive_votes in post_id order (_VOTES_ORDER_INDEX) and analyze it; skipped when already done.

        CLUSTER needs an index to name the order, so the registered
        _VOTES_ORDER_INDEX is built first, from its registered command, unless the
        switch to MASSIVE_WITH_INDEXES built it already: being CREATE INDEX IF NOT
        EXISTS, the command then does nothing, and so does the restore that follows
        for the index CLUSTER rebuilt. CLUSTER refuses an invalid or partial index,
        so a build it needs cannot be made cheaper.
        The _VOTES_CONSTRAINTS and the other _VOTES_BATCH_INDEXES are dropped before
        CLUSTER, so that it rebuilds the order index alone; the caller rebuilds the
        constraints beside the table's other missing indexes, the batch indexes among
        them (_restore_votes_constraints), and the next start after a stop in between
        rebuilds the constraints (ensure_votes_constraints).
        CLUSTER marks the index clustered, which is how a rerun after a crash knows
        the rewrite is done (an index drop of massive sync clears the mark). ANALYZE
        gives the recompute and the index builds after it the new heap's statistics
        (post_id's correlation). The visibility map the rewrite left empty is set by
        the VisibilityWatch of live sync, which vacuums every large table below its
        target, rather than by a vacuum of the whole table before the index builds,
        which finalization would wait for (771 s on mainnet); CLUSTER already froze
        every row older than its horizon. CLUSTER keeps each row's xmin, so
        a snapshot taken after the rows were written does not keep that vacuum from
        marking their pages all-visible. CLUSTER writes the table once; a parallel
        sort into a copy that is then copied back writes it twice and measured
        slower. The build and CLUSTER run with the session's maintenance settings
        raised to the ordering's floor.
        """
        table = f'{SCHEMA_NAME}.hive_votes'
        with AutoDbDisposer(db, 'order_hive_votes') as db_mgr:
            row = db_mgr.db.query_row(
                f"""
SELECT ic.command, COALESCE(i.indisclustered, FALSE) AS clustered
FROM hafd.indexes_constraints ic
LEFT JOIN pg_index i ON i.indexrelid = to_regclass('{SCHEMA_NAME}.{cls._VOTES_ORDER_INDEX}')
WHERE ic.table_name = '{table}' AND ic.index_constraint_name = '{cls._VOTES_ORDER_INDEX}'
"""
            )
            if row is None:
                log.warning("[MASSIVE] %s is not registered; %s left in insertion order", cls._VOTES_ORDER_INDEX, table)
                return
            if row._mapping['clustered']:
                log.info("[MASSIVE] %s already ordered by %s", table, cls._VOTES_ORDER_INDEX)
                return

            log.info("[MASSIVE] Ordering %s by %s", table, cls._VOTES_ORDER_INDEX)
            cls._raise_votes_order_maintenance_settings(db_mgr.db)
            time_start = perf_counter()
            drops = ', '.join(f'DROP CONSTRAINT IF EXISTS {name}' for name in cls._VOTES_CONSTRAINTS)
            cls._retry_ddl(
                lambda: db_mgr.db.query_no_return(f"ALTER TABLE {table} {drops}"), f"drop the constraints of {table}"
            )
            indexes = ', '.join(
                f'{SCHEMA_NAME}.{name}' for name in cls._VOTES_BATCH_INDEXES if name != cls._VOTES_ORDER_INDEX
            )
            cls._retry_ddl(
                lambda: db_mgr.db.query_no_return(f"DROP INDEX IF EXISTS {indexes}"),
                f"drop the batch indexes of {table}",
            )
            cls._retry_ddl(
                lambda: db_mgr.db.query_no_return(row._mapping['command']), f"build {cls._VOTES_ORDER_INDEX}"
            )
            index_time = perf_counter() - time_start
            cls._retry_ddl(
                lambda: db_mgr.db.query_no_return(f"CLUSTER {table} USING {cls._VOTES_ORDER_INDEX}"),
                f"cluster {table}",
            )
            cluster_time = perf_counter() - time_start - index_time
            cls._votes_vacuum_owed = True
            db_mgr.db.query_no_return(f"ANALYZE {table}")
            analyze_time = perf_counter() - time_start - index_time - cluster_time
            # The settings the session ran the build and CLUSTER with: their
            # durations depend on them as much as on the load other apps put on the host.
            state = db_mgr.db.query_row(
                f"""
SELECT relpages, relallvisible,
       current_setting('maintenance_work_mem') AS maintenance_work_mem,
       current_setting('max_parallel_maintenance_workers') AS max_parallel_maintenance_workers,
       current_setting('max_parallel_workers') AS max_parallel_workers
FROM pg_class WHERE oid = '{table}'::regclass
"""
            )._mapping
            log.info(
                "[MASSIVE] Ordered %s by post_id in %.4fs (index build %.4fs, CLUSTER %.4fs, ANALYZE %.4fs); "
                "%s of %s pages all-visible, the VACUUM left to live sync's visibility watch; "
                "maintenance_work_mem %s, max_parallel_maintenance_workers %s, max_parallel_workers %s",
                table,
                perf_counter() - time_start,
                index_time,
                cluster_time,
                analyze_time,
                state['relallvisible'],
                state['relpages'],
                state['maintenance_work_mem'],
                state['max_parallel_maintenance_workers'],
                state['max_parallel_workers'],
            )

    @classmethod
    def vacuum_ordered_hive_votes(cls) -> None:
        """Vacuum hive_votes when this process's ordering left its visibility map empty; for a sync no live sync follows.

        Live sync leaves that vacuum to its VisibilityWatch (start_visibility_watch).
        """
        if not cls._votes_vacuum_owed:
            return
        table = f'{SCHEMA_NAME}.hive_votes'
        log.info("[MASSIVE] Vacuuming %s, ordered by post_id: started", table)
        time_start = perf_counter()
        if cls._run_vacuum(cls.db(), "order_vacuum", f"VACUUM {table}"):
            log.info("[MASSIVE] Vacuumed %s, ordered by post_id, in %.4fs", table, perf_counter() - time_start)
        cls._votes_vacuum_owed = False

    @classmethod
    def _raise_votes_order_maintenance_settings(cls, db: Db) -> None:
        """Raise the session's maintenance settings to the ordering's floor; a higher server value stays.

        A floor of 0 leaves both at the server's values.
        """
        if cls.votes_order_maintenance_work_mem == '0':
            return
        db.query_no_return(
            """
SELECT set_config('maintenance_work_mem',
                  GREATEST(pg_size_bytes(current_setting('maintenance_work_mem')),
                           LEAST(pg_size_bytes(:memory),
                                 pg_size_bytes(current_setting('shared_buffers')) / :shared_buffers_fraction))
                  / 1024 || 'kB',
                  FALSE),
       set_config('max_parallel_maintenance_workers',
                  GREATEST(current_setting('max_parallel_maintenance_workers')::INT,
                           LEAST(:workers, current_setting('max_parallel_workers')::INT / 2))::TEXT,
                  FALSE)
""",
            memory=cls.votes_order_maintenance_work_mem,
            shared_buffers_fraction=cls._VOTES_ORDER_SHARED_BUFFERS_FRACTION,
            workers=cls._VOTES_ORDER_WORKERS,
        )

    @classmethod
    def _start_votes_ordering(cls) -> None:
        """Start the hive_votes ordering (_order_hive_votes_by_post) on a thread of its own; _finish_votes_ordering joins it.

        Called when no batch follows to write hive_votes: from then on only the
        ordering touches the table until its index restore. The thread is a daemon,
        so a process leaving on a failure does not wait for the CLUSTER; the ordering
        is then redone on the next start, as after a crash.
        """
        log.info("[MASSIVE] Starting the hive_votes ordering beside the other tables' index restores")
        ordering: Future[None] = Future()
        cls._votes_ordering = ordering
        threading.Thread(
            target=cls._resolve,
            args=(ordering, cls._order_hive_votes_by_post, cls.db()),
            name='order_hive_votes',
            daemon=True,
        ).start()

    @classmethod
    def _finish_votes_ordering(cls, db: Db) -> None:
        """Wait for the ordering _start_votes_ordering started and re-raise its failure; without one, order hive_votes."""
        started, cls._votes_ordering = cls._votes_ordering, None
        if started is None:
            cls._order_hive_votes_by_post(db)
            return
        time_start = perf_counter()
        started.result()
        log.info(
            "[MASSIVE] Waited %.4fs for the hive_votes ordering started beside the index restores",
            perf_counter() - time_start,
        )

    @classmethod
    def _order_and_restore_hive_votes(cls, db: Db, full_table_name: str) -> None:
        cls._finish_votes_ordering(db)
        cls._restore_votes_constraints(db, registered=True)
        # Records the registered indexes as restored; each one's command finds its index built.
        cls._restore_indexes_per_table(db, full_table_name, True)

    @classmethod
    def _order_deferred_hive_votes(cls) -> None:
        """Order hive_votes and restore its indexes when ensure_indexes_are_enabled deferred that; else a no-op."""
        if not cls._votes_order_deferred:
            return
        cls._order_and_restore_hive_votes(cls.db(), f'{SCHEMA_NAME}.hive_votes')
        cls._votes_order_deferred = False

    @classmethod
    def _build_votes_batch_indexes(cls, db: Db) -> None:
        """Build the _VOTES_BATCH_INDEXES, the hive_votes indexes MASSIVE_WITH_INDEXES batches read.

        The ordering drops them, and the restore after it builds them again.
        """
        cls._build_missing_votes_indexes(db, cls._VOTES_BATCH_INDEXES)

    @classmethod
    def _build_missing_votes_indexes(cls, db: Db, names: Sequence[str]) -> None:
        """Build those of hive_votes' registered indexes `names` that are missing, from their registered commands.

        Each is built on a connection of its own, at once (_build_votes_indexes).
        """
        with AutoDbDisposer(db, 'votes_indexes') as db_mgr:
            commands = cls._missing_registered_indexes(db_mgr.db, f'{SCHEMA_NAME}.hive_votes', names)
        cls._build_votes_indexes(db, commands)

    @classmethod
    def _missing_registered_indexes(
        cls, db: Db, full_table_name: str, names: Sequence[str] | None = None
    ) -> dict[str, str]:
        """The registered commands of the table's missing registered indexes, by name; of those `names` when given.

        Indexes only, as HAF's restore of them selects: the registered foreign keys
        are restored with the table's other constraints.
        """
        rows = db.query_all(
            "SELECT index_constraint_name AS name, command FROM hafd.indexes_constraints "
            "WHERE table_name = :table AND is_index AND NOT is_foreign_key "
            "AND (CAST(:names AS TEXT[]) IS NULL OR index_constraint_name = ANY(CAST(:names AS TEXT[]))) "
            "AND to_regclass(:schema || '.' || index_constraint_name) IS NULL",
            table=full_table_name,
            names=None if names is None else list(names),
            schema=SCHEMA_NAME,
        )
        return {row._mapping['name']: row._mapping['command'] for row in rows}

    @classmethod
    def _share_maintenance_work_mem(cls, db: Db, builds: int) -> None:
        """Give the session its share of _INDEX_BUILDS_SHARING_MEMORY sessions' maintenance_work_mem among `builds`.

        A no-op for up to that many builds at once.
        """
        if builds <= cls._INDEX_BUILDS_SHARING_MEMORY:
            return
        db.query_no_return(
            "SELECT set_config('maintenance_work_mem', "
            "(pg_size_bytes(current_setting('maintenance_work_mem')) * :sessions / :builds / 1024)::BIGINT "
            "|| 'kB', FALSE)",
            sessions=cls._INDEX_BUILDS_SHARING_MEMORY,
            builds=builds,
        )

    @classmethod
    def _build_votes_indexes(cls, db: Db, commands: dict[str, str]) -> None:
        """Run the builds of hive_votes' indexes `commands` (name: command) at once, each on a connection of its own.

        Each runs with the ordering's maintenance floor, shared by them all beyond
        _INDEX_BUILDS_SHARING_MEMORY builds, its scan synchronized with the others'.
        """
        if not commands:
            return
        log.info("[MASSIVE] Building %s of %s.hive_votes", ', '.join(commands), SCHEMA_NAME)
        with ThreadPoolExecutor(max_workers=len(commands)) as pool:
            futures = [
                pool.submit(cls._build_votes_index, db, name, sql, len(commands)) for name, sql in commands.items()
            ]
        for future in futures:
            future.result()

    @classmethod
    def ensure_votes_constraints(cls, db: Db) -> None:
        """Rebuild, on clones of `db`, the _VOTES_CONSTRAINTS a stop during the hive_votes ordering left missing.

        A no-op when both exist. Runs before anything writes hive_votes after a
        start: a replayed batch's vote upsert needs the unique constraint.
        """
        cls._restore_votes_constraints(db)

    @classmethod
    def _restore_votes_constraints(cls, db: Db, registered: bool = False) -> None:
        """Build the missing _VOTES_CONSTRAINTS' indexes, then make them the constraints.

        With `registered`, hive_votes' missing registered indexes are built at the
        same time, from their registered commands: every build runs at once, each
        on a connection of its own (_build_votes_indexes), so their heap scans share
        one pass over the table. A constraint's index is built with CREATE UNIQUE
        INDEX: it takes the ShareLock other index builds share, where ALTER TABLE ADD
        CONSTRAINT takes an ACCESS EXCLUSIVE lock for the whole build. ADD
        CONSTRAINT ... USING INDEX then only marks the built index. An index left
        built without its constraint by a stop in between is reused.
        """
        table = f'{SCHEMA_NAME}.hive_votes'
        with AutoDbDisposer(db, 'votes_constraints') as db_mgr:
            present = set(
                db_mgr.db.query_col(
                    f"SELECT conname FROM pg_constraint WHERE conrelid = '{table}'::regclass AND contype IN ('p', 'u')"
                )
            )
            missing = [name for name in cls._VOTES_CONSTRAINTS if name not in present]
            commands = cls._missing_registered_indexes(db_mgr.db, table) if registered else {}
            if missing:
                log.info("[MASSIVE] Rebuilding %s of %s", ', '.join(missing), table)
            time_start = perf_counter()
            cls._build_votes_indexes(
                db, {name: cls._votes_constraint_index_command(name) for name in missing} | commands
            )
            for name in missing:
                kind, _ = cls._VOTES_CONSTRAINTS[name]
                cls._retry_ddl(
                    lambda name=name, kind=kind: db_mgr.db.query_no_return(
                        f"ALTER TABLE {table} ADD CONSTRAINT {name} {kind} USING INDEX {name}"
                    ),
                    f"add constraint {name}",
                )
            if missing:
                log.info("[MASSIVE] Rebuilt %s of %s in %.4fs", ', '.join(missing), table, perf_counter() - time_start)

    @classmethod
    def _votes_constraint_index_command(cls, name: str) -> str:
        _, columns = cls._VOTES_CONSTRAINTS[name]
        return f"CREATE UNIQUE INDEX IF NOT EXISTS {name} ON {SCHEMA_NAME}.hive_votes ({columns})"

    @classmethod
    def _build_votes_index(cls, db: Db, name: str, sql: str, builds: int = 1) -> None:
        """Run `sql`, the build of hive_votes' index `name`, on a connection of its own with the ordering's floor.

        `builds` is how many run at once (_share_maintenance_work_mem).
        """
        with AutoDbDisposer(db, f'build_{name}') as db_mgr:
            cls._raise_votes_order_maintenance_settings(db_mgr.db)
            cls._share_maintenance_work_mem(db_mgr.db, builds)
            db_mgr.db.query_no_return("SET synchronize_seqscans = on")
            with cls._hold_build_memory(db_mgr.db, name, builds):
                time_start = perf_counter()
                cls._retry_ddl(lambda: db_mgr.db.query_no_return(sql), f"build {name}")
                log.info("[MASSIVE] Built %s in %.4fs", name, perf_counter() - time_start)

    @classmethod
    @contextmanager
    def _hold_build_memory(cls, db: Db, name: str, builds: int) -> Iterator[None]:
        """Hold the session's maintenance_work_mem in _index_build_memory for the build `name`, one of `builds` at once.

        The group's total, `builds` times the session's share, joins the budget; the
        build waits until the builds running leave its share within it.
        """
        size = int(db.query_one("SELECT pg_size_bytes(current_setting('maintenance_work_mem'))"))
        cls._index_build_memory.allow(size * builds)
        with cls._index_build_memory.hold(size) as waited:
            if waited >= 1:
                log.info("[MASSIVE] %s waited %.4fs for the memory of the index builds running", name, waited)
            yield

    @classmethod
    def _restore_bm25_index(cls, db) -> None:
        """Create the BM25 index on hive_post_data directly.

        Not registered with HAF because pg_search left internal metadata
        (MetaPage) that prevented the UNLOGGED conversion older versions did,
        even after the index was dropped. Instead we manage this index manually:
        created here, from the start of finalization (_start_bm25_index), dropped
        explicitly in ensure_indexes_are_disabled.

        Skipped when pg_search extension is not available or the index exists.
        Otherwise the build starts after hive_post_data's frozen vacuum
        (_freeze_post_data), on the same task.
        """
        from hive.db.schema import pg_search_available

        if not pg_search_available:
            log.info("[MASSIVE] Skipping BM25 index creation (pg_search not available)")
            return

        table = cls._POST_DATA_TABLE
        with AutoDbDisposer(db, 'restore_bm25') as db_mgr:
            if cls._bm25_index_exists(db_mgr.db):
                log.info("[MASSIVE] BM25 index already exists")
                return
            cls._freeze_post_data(db)
            # Taking the toast table's ShareUpdateExclusiveLock cancels a toast
            # autovacuum already running; none starts again until the RESET.
            # A crash in between leaves the option set, and the next start's
            # finalization RESETs it (restore_autovacuum_after_massive_sync).
            db_mgr.db.query_no_return(f"ALTER TABLE {table} SET (toast.autovacuum_enabled = off)")
            try:
                cls._build_bm25_index(db, db_mgr.db, table)
            finally:
                db_mgr.db.query_no_return(f"ALTER TABLE {table} RESET (toast.autovacuum_enabled)")

    @classmethod
    def _bm25_index_exists(cls, db: Db) -> bool:
        return bool(db.query_one(f"SELECT to_regclass('{SCHEMA_NAME}.hive_post_data_bm25_idx') IS NOT NULL"))

    @classmethod
    def _bm25_build_due(cls) -> bool:
        """Whether finalization builds the BM25 index: pg_search is available and the index is missing."""
        from hive.db.schema import pg_search_available

        return pg_search_available and not cls._bm25_index_exists(cls.db())

    @classmethod
    def _freeze_post_data(cls, db: Db) -> None:
        """VACUUM (FREEZE, ANALYZE) hive_post_data unless done since its last massive write.

        A vacuum skipped for want of a connection (_run_vacuum) leaves the table
        unmarked, and what follows runs on the unvacuumed table.
        """
        table = cls._POST_DATA_TABLE
        if cls._post_data_frozen:
            log.info("[MASSIVE] %s already vacuumed and frozen", table)
            return
        log.info("[MASSIVE] Vacuuming %s (FREEZE, ANALYZE): started", table)
        time_start = perf_counter()
        if cls._run_vacuum(db, "post_data_freeze", f"VACUUM (FREEZE, VERBOSE, ANALYZE) {table}"):
            cls._post_data_frozen = True
            log.info("[MASSIVE] Vacuumed %s (FREEZE, ANALYZE) in %.4fs", table, perf_counter() - time_start)

    @classmethod
    def _build_bm25_index(cls, db: Db, build_db: Db, table: str) -> None:
        for attempt in range(1, cls._BM25_BUILD_ATTEMPTS + 1):
            log.info("[MASSIVE] Creating BM25 index")
            time_start = perf_counter()
            try:
                build_db.query_no_return(bm25_index_sql())
            except psycopg2.errors.DataCorrupted as exc:
                if attempt == cls._BM25_BUILD_ATTEMPTS:
                    log.error("[MASSIVE] BM25 index build failed again after a vacuum of %s: %s", table, exc)
                    raise
                log.warning(
                    "[MASSIVE] BM25 index build hit a toast-chunk error after %.4fs (attempt %d/%d): %s; "
                    "falling back to vacuuming %s and retrying",
                    perf_counter() - time_start,
                    attempt,
                    cls._BM25_BUILD_ATTEMPTS,
                    str(exc).strip(),
                    table,
                )
                cls._run_vacuum(db, "bm25_retry_vacuum", f"VACUUM {table}")
                continue
            log.info("[MASSIVE] BM25 index created in %.4fs", perf_counter() - time_start)
            return

    @classmethod
    def _start_bm25_index(cls, pool: ThreadPoolExecutor) -> Future[None] | None:
        """Start the BM25 index's freeze and build on `pool` when the index is missing; None when it exists.

        Nothing finalization writes is read by the build: it indexes hive_post_data,
        which finalization does not write, and filters on hive_posts.depth, which
        finalization does not change. So it starts before the vacuums and runs beside
        them and the hive_votes ordering. Its transaction holds the xmin horizon for
        its whole length, so hive_posts' index restore waits for it (_finish_hive_posts):
        a snapshot older than the recompute's commit makes that restore index, and
        the vacuums after it keep, every row version the recompute replaced (#486).
        """
        if cls._bm25_index_exists(cls.db()):
            log.info("[MASSIVE] BM25 index already built; finalization does not build it")
            return None
        log.info("[MASSIVE] Starting the BM25 index build beside the vacuums before the fills")
        return pool.submit(cls._restore_bm25_index, cls.db())

    @classmethod
    def _drop_indexes_in_threads(cls) -> None:
        """Drop all registered indexes for the hivemind_app context in one call."""
        start_time = FOSM.start()
        cls._drop_all_registered_indexes()
        real_time = FOSM.stop(start_time)
        log.info("=== DROPPING INDEXES === (%.4fs)", real_time)
        FOSM.clear()

    @classmethod
    def _restore_indexes_in_threads(
        cls, deferred: Sequence[str] = (), order_votes: bool = False, votes_batch_indexes: bool = False
    ) -> None:
        """Restore all registered indexes in parallel across tables, except those of `deferred`.

        With `order_votes`, hive_votes is rewritten in post order first, on the
        thread that then restores its indexes. With hive_votes deferred and
        `votes_batch_indexes`, the hive_votes indexes MASSIVE_WITH_INDEXES batches read
        are built (_build_votes_batch_indexes).
        """
        cls._ensure_tables_exist(cls._TABLES_WITH_REGISTERED_INDEXES)
        start_time = FOSM.start()

        methods: list[tuple[str, Callable[..., Any], Sequence[Any]]] = []
        for table in cls._TABLES_WITH_REGISTERED_INDEXES:
            if table in deferred:
                log.info("[MASSIVE] Deferring index restore of %s.%s to finalization", SCHEMA_NAME, table)
                if table == 'hive_votes' and votes_batch_indexes:
                    methods.append((table, cls._build_votes_batch_indexes, [cls.db()]))
                continue
            full_name = f'{SCHEMA_NAME}.{table}'
            restore = (
                cls._order_and_restore_hive_votes
                if order_votes and table == 'hive_votes'
                else cls._restore_indexes_per_table
            )
            methods.append((table, restore, [cls.db(), full_name]))
        # Include reptracker index
        methods.append(
            (
                'account_reputations',
                cls._restore_indexes_per_table,
                [cls.db(), f'{REPTRACKER_SCHEMA_NAME}.account_reputations'],
            )
        )

        cls.process_tasks_in_threads("[MASSIVE] %i threads finished creating indexes.", methods)

        real_time = FOSM.stop(start_time)
        log.info("=== CREATING INDEXES ===")
        threads_time = FOSM.log_current("Total CREATING indexes time")
        log.info(
            f"Elapsed time: {real_time:.4f}s. Calculated elapsed time: {threads_time:.4f}s. Difference: {real_time - threads_time:.4f}s"
        )
        FOSM.clear()
        log.info("=== CREATING INDEXES ===")

    @classmethod
    def ensure_off_synchronous_commit(cls) -> None:
        if cls._original_synchronous_commit_mode is not None:
            return

        """Disables non-critical indexes for faster sync, as well as foreign key constraints."""
        cls._original_synchronous_commit_mode = cls.db().query_one("SELECT current_setting('synchronous_commit');")
        cls.db().query_no_return("SET synchronous_commit = OFF;")

        log.info("[MASSIVE] SET synchronous_commit = OFF")

    @classmethod
    def ensure_on_synchronous_commit(cls) -> None:
        if cls._original_synchronous_commit_mode is None:
            return

        cls.db().query_no_return(f"SET synchronous_commit = {cls._original_synchronous_commit_mode}")
        cls._original_synchronous_commit_mode = None

        log.info("SET synchronous_commit = ON")

    @classmethod
    def disable_wal_safety_for_massive_sync(cls) -> None:
        """Disable WAL safety features during massive sync for better performance.

        This is safe because if massive sync is interrupted, the database is in an
        inconsistent state anyway and must be rebuilt from scratch.

        Original values are saved and restored after massive sync completes.
        Requires superuser privileges via admin_db; skipped gracefully if not available.
        """
        if cls._original_fsync is not None or cls._wal_safety_disable_attempted:
            return  # Already disabled or already attempted

        if not cls.is_initial_sync():
            # fsync=off is only tolerable when a crash means rebuilding from
            # scratch anyway; on a database with committed state it risks real
            # corruption for a marginal gain (WAL waits are <=2% of processing
            # time per the #339 measurements).
            return

        cls._wal_safety_disable_attempted = True
        admin = cls.admin_db()
        if admin is None:
            log.info("[MASSIVE] No admin connection available, skipping WAL safety optimization")
            return

        try:
            # Save original values (can read from any connection)
            cls._original_fsync = cls.db().query_one("SELECT current_setting('fsync')")
            cls._original_full_page_writes = cls.db().query_one("SELECT current_setting('full_page_writes')")

            log.info(
                f"[MASSIVE] Saving WAL safety settings: fsync={cls._original_fsync}, full_page_writes={cls._original_full_page_writes}"
            )
            # ALTER SYSTEM requires superuser and cannot run inside a transaction block
            admin.query_no_return_autocommit("ALTER SYSTEM SET fsync = 'off'")
            admin.query_no_return_autocommit("ALTER SYSTEM SET full_page_writes = 'off'")
            admin.query_no_return_autocommit("SELECT pg_reload_conf()")
            log.info("[MASSIVE] WAL safety features disabled (fsync=off, full_page_writes=off)")
        except Exception as e:
            # ALTER SYSTEM requires superuser privileges
            log.warning(f"[MASSIVE] Could not disable WAL safety features (requires superuser): {e}")
            cls._original_fsync = None
            cls._original_full_page_writes = None

    @classmethod
    def restore_wal_safety_after_massive_sync(cls) -> None:
        """Restore WAL safety features to their original values after massive sync."""
        if cls._original_fsync is None:
            return  # Nothing to restore

        admin = cls.admin_db()
        if admin is None:
            log.warning("[MASSIVE] No admin connection available, cannot restore WAL safety settings")
            return

        try:
            log.info(
                f"[MASSIVE] Restoring WAL safety settings: fsync={cls._original_fsync}, full_page_writes={cls._original_full_page_writes}"
            )
            admin.query_no_return_autocommit(f"ALTER SYSTEM SET fsync = '{cls._original_fsync}'")
            admin.query_no_return_autocommit(f"ALTER SYSTEM SET full_page_writes = '{cls._original_full_page_writes}'")
            admin.query_no_return_autocommit("SELECT pg_reload_conf()")
        except Exception as e:
            log.warning(f"[MASSIVE] Could not restore WAL safety features: {e}")
        cls._original_fsync = None
        cls._original_full_page_writes = None
        cls._wal_safety_disable_attempted = False  # Reset for next sync
        log.info("[MASSIVE] WAL safety features restored")

    @classmethod
    def is_initial_sync(cls) -> bool:
        """True until the first massive finalization commits last_completed_block_num.

        Gates the machinery that is only justified (and only safe) when the
        database holds no irreplaceable state yet: BM25 drop/rebuild and
        WAL-safety disabling. Cached per process, and set False when finalization
        commits that marker (_finalize_completion_marker) — a crash during initial
        sync restarts with last_completed still at its seed value, so the gate
        re-engages correctly.
        """
        if cls._initial_sync is None:
            last_completed = cls.db().query_one(f"SELECT last_completed_block_num FROM {SCHEMA_NAME}.hive_state")
            cls._initial_sync = (last_completed or 0) <= SEED_LAST_COMPLETED_BLOCK
        return cls._initial_sync

    @classmethod
    def ensure_indexes_are_disabled(cls) -> None:
        if cls._indexes_were_disabled:
            return

        cls._drop_indexes_in_threads()

        if cls.is_initial_sync():
            # The tables stay LOGGED: at mainnet scale the UNLOGGED round trip cost
            # more than the WAL it saved, and a crash truncated UNLOGGED tables
            # (#460, docs/measurements/unlogged-massive-sync).
            #
            # The BM25 index is not HAF-registered, so _drop_indexes_in_threads
            # leaves it. Drop it like the registered indexes: otherwise every
            # massive insert into hive_post_data maintains it, and
            # _restore_bm25_index (IF NOT EXISTS) would never build it once over
            # the finished table. Safe on first run (IF EXISTS).
            cls.db().query_no_return("DROP INDEX IF EXISTS hivemind_app.hive_post_data_bm25_idx")

        cls.disable_autovacuum_for_massive_sync()
        cls._post_data_frozen = False

        cls._deferred_index_tables = []
        cls._votes_order_deferred = False
        cls._indexes_were_disabled = True
        cls._indexes_were_enabled = False
        log.info("[MASSIVE] Indexes are disabled")

    @classmethod
    def ensure_fk_are_disabled(cls) -> None:
        if cls._fk_were_disabled:
            return

        cls._ensure_tables_exist(cls._TABLES_WITH_FKS + cls._TABLES_WITH_REGISTERED_INDEXES)

        log.info("Dropping foreign keys")
        time_start = perf_counter()
        lock_wait = sum(
            cls._fk_ddl(
                f"SELECT hive.app_save_and_drop_foreign_keys('hivemind_app', '{SCHEMA_NAME}', '{table}')",
                f"drop FK on {table}",
            )
            for table in cls._TABLES_WITH_FKS
        )
        log.info(
            "Dropped foreign keys: %.4f s, %.1f s of it waiting on table locks", perf_counter() - time_start, lock_wait
        )

        cls._fk_were_disabled = True
        cls._fk_were_enabled = False

    @classmethod
    def ensure_fk_for_catch_up(cls, first_block: int) -> None:
        """Drop the foreign keys for a MASSIVE_WITH_INDEXES batch from `first_block` only when the catch-up pays for it.

        That is at least catch_up_fk_drop_blocks behind HAF's head; nearer, the batch runs with the
        foreign keys in place and no table lock is taken, and ensure_fk_are_enabled restores nothing
        this skipped. Foreign keys an earlier stage dropped stay dropped until it does.
        """
        if cls._fk_were_disabled:
            return
        behind = blocks_behind_head(cls.db(), first_block)
        if behind >= cls.catch_up_fk_drop_blocks:
            log.info(
                "[MASSIVE] %d blocks behind HAF's head, at least the %d that pay for dropping the foreign keys",
                behind,
                cls.catch_up_fk_drop_blocks,
            )
            cls.ensure_fk_are_disabled()
            return
        log.info(
            "[MASSIVE] %d blocks behind HAF's head, under the %d that pay for dropping the foreign keys: "
            "the batch runs with them in place",
            behind,
            cls.catch_up_fk_drop_blocks,
        )

    @classmethod
    def _fk_ddl(cls, sql: str, description: str) -> float:
        """Run an FK drop or restore under _FK_LOCK_TIMEOUT (_under_lock_timeout); return the seconds it waited.

        The statement changes only the catalog: its time is the time it waits for its table locks.
        """
        db = cls.db()
        return cls._under_lock_timeout(
            db,
            lambda: cls._retry_ddl(lambda: db.query_no_return(sql), description),
            description,
            cls._FK_LOCK_TIMEOUT,
            lambda _: cls._FK_LOCK_RETRY_SECONDS,
        )

    @classmethod
    def _under_lock_timeout(
        cls,
        db: Db,
        statement: Callable[[], None],
        description: str,
        lock_timeout: str,
        retry_after: Callable[[int], float],
        pause: Callable[[float], bool] = _sleep,
    ) -> float:
        """Run `statement` on `db`, waiting at most `lock_timeout` for its locks per attempt; return the seconds it ran.

        Retried after retry_after(attempt) seconds for as long as it times out, so
        the sessions queued behind its lock request run between attempts. Each
        timeout logs what kept the request waiting (BlockerWatch). `pause` sleeps
        before the retry; when it returns False, the last LockNotAvailable is raised.
        """
        pid = db.query_one("SELECT pg_backend_pid()")
        waited = 0.0
        attempt = 0
        while True:
            attempt += 1
            start = perf_counter()
            try:
                with BlockerWatch(db, pid, f'{db.name}_lock_watch') as watch:
                    db.query_no_return(f"SET lock_timeout = '{lock_timeout}'")
                    try:
                        statement()
                    finally:
                        db.query_no_return("RESET lock_timeout")
                return waited + perf_counter() - start
            except psycopg2.errors.LockNotAvailable:
                waited += perf_counter() - start
                delay = retry_after(attempt)
                log.warning(
                    "%s found its locks held for %s (attempt %d, %.1f s waited); retrying in %.0f s; %s",
                    description,
                    lock_timeout,
                    attempt,
                    waited,
                    delay,
                    "held by: " + "; ".join(map(str, watch.blockers)) if watch.blockers else "no blocker seen",
                )
                if not pause(delay):
                    raise

    @classmethod
    def are_indexes_enabled(cls) -> bool:
        return cls._indexes_were_enabled

    @classmethod
    def ensure_indexes_are_enabled(
        cls, defer_to_finalization: bool = False, massive_batches_follow: bool = False
    ) -> None:
        """Restore the registered indexes, after SET LOGGED on any table still UNLOGGED.

        On an initial sync, hive_votes is first rewritten in post order
        (_order_hive_votes_by_post). With `defer_to_finalization` on an initial
        sync, the finalization that follows (ensure_finalize_massive_sync) restores
        the indexes of _INDEX_RESTORE_DEFERRED_TABLES after its recompute, orders
        hive_votes before that, and restores hive_votes' other indexes beside the
        recompute. With no `massive_batches_follow` that ordering starts now, beside
        the other tables' restores, and finalization's vacuums wait for it
        (_start_votes_ordering); with it, it waits for finalization's vacuums, and
        the hive_votes indexes the MASSIVE_WITH_INDEXES batches read are built now. Without
        `defer_to_finalization`, what an earlier call deferred is restored too.
        The BM25 index is left to finalization (_start_bm25_index).
        """
        if cls.are_indexes_enabled():
            if not defer_to_finalization:
                cls._restore_deferred_indexes()
            return

        start_time = perf_counter()

        # A database left mid-sync by an older hivemind may still have UNLOGGED
        # tables; convert them before index creation, as BM25/pg_search does not
        # support UNLOGGED tables. Costs nothing when all are LOGGED.
        from hive.db.schema import ensure_tables_logged

        ensure_tables_logged(cls.db())

        log.info("Creating indexes: started")
        if defer_to_finalization and cls.is_initial_sync():
            cls._deferred_index_tables = list(cls._INDEX_RESTORE_DEFERRED_TABLES)
            cls._votes_order_deferred = True
            if not massive_batches_follow:
                cls._start_votes_ordering()
        cls._restore_indexes_in_threads(
            deferred=[*cls._deferred_index_tables, *(['hive_votes'] if cls._votes_order_deferred else [])],
            order_votes=cls.is_initial_sync(),
            votes_batch_indexes=massive_batches_follow,
        )
        if not defer_to_finalization:
            cls._restore_deferred_indexes()
        log.info("Creating indexes: finished")

        cls._indexes_were_disabled = False
        cls._indexes_were_enabled = True
        log.info("Indexes are enabled")
        end_time = perf_counter()
        log.info("[MASSIVE] After massive sync actions done in %.4fs", end_time - start_time)

    @classmethod
    def _restore_deferred_indexes(cls) -> None:
        """Restore the indexes ensure_indexes_are_enabled deferred to finalization, if any, hive_votes' ordered first."""
        cls._order_deferred_hive_votes()
        cls._restore_deferred_table_indexes()

    @classmethod
    def _restore_deferred_table_indexes(cls) -> None:
        """Restore the indexes of the _INDEX_RESTORE_DEFERRED_TABLES ensure_indexes_are_enabled deferred, if any.

        Each table's missing registered indexes are built first, on several
        connections (_build_missing_registered_indexes); HAF's restore then records
        them restored, each command finding its index built.
        """
        for table in cls._deferred_index_tables:
            full_table_name = f'{SCHEMA_NAME}.{table}'
            cls._build_missing_registered_indexes(cls.db(), full_table_name)
            cls._restore_indexes_per_table(cls.db(), full_table_name)
        cls._deferred_index_tables = []

    @classmethod
    def _build_missing_registered_indexes(cls, db: Db, full_table_name: str) -> None:
        """Build the table's missing registered indexes from their registered commands, on finalization_workers connections.

        HAF's restore builds them one after another on one connection, each with a
        scan of the heap of its own. Here each connection takes the next build when
        its last one ends, with the server's maintenance settings, shared beyond
        _INDEX_BUILDS_SHARING_MEMORY connections, and its scan synchronized with
        the others' running at the same time, so they share their reads of the heap.
        A build starts once the index builds still running (hive_votes') leave room
        for its memory (_hold_build_memory).
        """
        with AutoDbDisposer(db, 'registered_indexes') as db_mgr:
            commands = cls._missing_registered_indexes(db_mgr.db, full_table_name)
        if not commands:
            return
        connections = min(cls.finalization_workers, len(commands))
        log.info("[MASSIVE] Building %d indexes of %s on %d connections", len(commands), full_table_name, connections)
        time_start = perf_counter()

        def build(name: str, sql: str) -> None:
            with AutoDbDisposer(db, f'build_{name}') as build_mgr:
                cls._share_maintenance_work_mem(build_mgr.db, connections)
                build_mgr.db.query_no_return("SET synchronize_seqscans = on")
                with cls._hold_build_memory(build_mgr.db, name, connections):
                    build_start = perf_counter()
                    cls._retry_ddl(lambda: build_mgr.db.query_no_return(sql), f"build {name}")
                    log.info("[MASSIVE] Built %s in %.4fs", name, perf_counter() - build_start)

        with ThreadPoolExecutor(max_workers=connections) as pool:
            futures = [pool.submit(build, name, sql) for name, sql in commands.items()]
        for future in futures:
            future.result()
        log.info(
            "[MASSIVE] Built %d indexes of %s in %.4fs", len(commands), full_table_name, perf_counter() - time_start
        )

    @classmethod
    def ensure_fk_are_enabled(cls) -> None:
        if cls._fk_were_enabled:
            return

        start_time_foreign_keys = perf_counter()
        log.info("Recreating foreign keys")
        lock_wait = sum(
            cls._fk_ddl(
                f"SELECT hive.app_restore_foreign_keys('hivemind_app', '{SCHEMA_NAME}.{table}')",
                f"restore FK on {table}",
            )
            for table in cls._TABLES_WITH_FKS
        )
        log.info(
            f"Foreign keys were recreated in {perf_counter() - start_time_foreign_keys:.3f}s, "
            f"{lock_wait:.1f}s of it waiting on table locks"
        )

        cls._fk_were_disabled = False
        cls._fk_were_enabled = True

    @classmethod
    def _finish_hive_posts(
        cls,
        db: Db,
        massive_sync_preconditions: bool,
        last_imported_block: int,
        current_imported_block: int,
        long_snapshots: Sequence[Future[Any]] = (),
    ) -> None:
        """The hive_posts writes of finalization, on one connection, one after another.

        Two long UPDATEs of hive_posts in parallel would wait on each other's row
        locks for the length of the longer one, or deadlock; serialized, each sees
        the other's committed rows, and they write disjoint columns. The recompute
        runs on several connections, each on posts no other one writes
        (_recalculate_all_posts_votes_and_children), and ends before the next UPDATE.

        The muted-parent propagation follows the recompute, whose first step collects
        the posts it marks, and finds them by the primary key. On an initial sync
        the indexes hive_posts deferred are then restored, before the root_id repair,
        which finds its rows through them. The restore first waits for
        `long_snapshots`, the tasks started before the recompute committed that hold
        a snapshot for long (the BM25 build): until they end, the row versions the
        recompute replaced stay visible to them, so the restore would index them
        (#486). A task's failure is left to whoever runs it. hive_votes' index
        builds are not waited for, only for the memory their builds hold
        (_hold_build_memory): their snapshots keep those row versions only as HAF's
        own index builds do while they run, and the last of them can outlast the
        recompute by minutes. hive_posts is compacted once live sync runs, when no
        such snapshot is left (compact_hive_posts_if_owed).
        """
        with AutoDbDisposer(db, "finish_hive_posts") as db_mgr:
            # UPDATE: vote aggregates and `children`, in one pass.
            # Only the initial-massive full recompute runs here: it is idempotent,
            # so it is safe to repeat if finalization is interrupted before the
            # completion marker commits, and it writes only the rows whose values
            # change, so a repeat that finds hive_posts' indexes already restored
            # does not rewrite them for every row. Catch-ups keep the vote aggregates up to
            # date per batch (update_posts_rshares), and their ranged children update
            # applies *deltas*, so it must commit exactly once — it runs inside the
            # completion-marker transaction instead (_finalize_completion_marker).
            if massive_sync_preconditions:
                cls._recalculate_all_posts_votes_and_children(db_mgr.db)
                cls._finish_muted_parents(db)

            time_start = perf_counter()
            wait(long_snapshots)
            if long_snapshots:
                log.info(
                    "[MASSIVE] hive_posts' index restore waited %.4fs for the index builds started before the recompute",
                    perf_counter() - time_start,
                )
            cls._restore_deferred_table_indexes()
            if massive_sync_preconditions:
                # The statistics of the restored expression indexes, which only ANALYZE collects.
                time_start = perf_counter()
                db_mgr.db.query_no_return(f"ANALYZE {SCHEMA_NAME}.hive_posts")
                log.info("[MASSIVE] Analyzed %s.hive_posts in %.4fs", SCHEMA_NAME, perf_counter() - time_start)

            # UPDATE: `root_id`
            # Root posts are inserted with root_id = id and comments take their
            # parent's, so this only repairs root posts written with the former
            # root_id = 0 placeholder (a sync resumed across that change). It finds
            # them through hive_posts_root_id_id_idx, so it costs nothing otherwise.
            time_start = perf_counter()
            if massive_sync_preconditions:
                sql = f"SELECT {SCHEMA_NAME}.update_hive_posts_root_id(NULL, NULL);"
            else:
                sql = (
                    f"SELECT {SCHEMA_NAME}.update_hive_posts_root_id({last_imported_block}, {current_imported_block});"
                )
            cls._execute_query_with_modified_work_mem(db=db_mgr.db, sql=sql)
            log.info("[MASSIVE] update_hive_posts_root_id executed in %.4fs", perf_counter() - time_start)

    @classmethod
    def compact_hive_posts_if_owed(cls, pause: Callable[[float], bool] = _sleep) -> None:
        """VACUUM FULL hive_posts when an initial sync's finalization left it owed, once no older snapshot is open.

        The recompute rewrites most of hive_posts; the row versions it replaced take
        about a third of the table until a VACUUM FULL. That keeps every one a
        snapshot older than the recompute's writes can still see, which other HAF
        apps hold for hours, HAF's own index builds for as long as finalization runs
        beside them. So it runs in live sync, on connections of its own, after
        waiting for such snapshots (_compaction_horizon_holder): any snapshot older
        than its start is one. It takes ACCESS EXCLUSIVE on hive_posts, which stops
        live blocks and API reads of it for its minutes, under
        _COMPACTION_LOCK_TIMEOUT per attempt so its request does not queue the
        other readers behind it for long. The rewrite freezes every row older
        than the xmin horizon, but leaves the visibility map empty, for the
        VisibilityWatch to set.

        hive_state.hive_posts_compaction_owed records the debt, set with
        finalization's completion marker and cleared once the VACUUM FULL commits,
        so a later start compacts what an earlier one did not: when
        --post-live-compaction is off, the wait outlasts --compaction-horizon-wait
        or `pause` returns False (the sync stops), or the VACUUM FULL fails.
        """
        with AutoDbDisposer(cls.db(), cls._COMPACTION_CHECK_NAME) as checker:
            if not checker.db.query_one(f"SELECT hive_posts_compaction_owed FROM {SCHEMA_NAME}.hive_state"):
                return
            if not cls.post_live_compaction:
                log.warning(
                    "[LIVE] hive_posts compaction is owed but off (--post-live-compaction=false); "
                    "a start with it on runs it"
                )
                return
            holder = cls._compaction_horizon_holder(checker.db, horizon_target(checker.db), pause)
            if holder is not None:
                log.warning(
                    "[LIVE] hive_posts compaction not run: %s has held a snapshot since %s; it stays owed to the next start",
                    holder.who,
                    holder.xact_start or "an unknown time",
                )
                return
            if cls._compact_hive_posts(pause):
                checker.db.query_no_return(f"UPDATE {SCHEMA_NAME}.hive_state SET hive_posts_compaction_owed = false")

    @classmethod
    def _compact_hive_posts(cls, pause: Callable[[float], bool]) -> bool:
        """VACUUM (FULL, VERBOSE) hive_posts under _COMPACTION_LOCK_TIMEOUT; whether it ran. Logs its counts."""
        table = f"{SCHEMA_NAME}.hive_posts"
        sql = f"VACUUM (FULL, VERBOSE) {table}"
        disposer = cls._vacuum_connection(cls.db(), cls._COMPACTION_NAME, sql)
        if disposer is None:
            return False
        pages_sql = f"SELECT pg_relation_size('{table}') / current_setting('block_size')::BIGINT"
        with disposer as db_mgr, db_mgr.db.capturing_notices() as notices:
            pages_before = db_mgr.db.query_one(pages_sql)
            log.info("[LIVE] Compacting %s (VACUUM FULL): started", table)
            time_start = perf_counter()
            try:
                cls._under_lock_timeout(
                    db_mgr.db,
                    lambda: db_mgr.db.query_no_return_autocommit(sql),
                    f"Compacting {table}",
                    cls._COMPACTION_LOCK_TIMEOUT,
                    lambda attempt: min(2.0 * attempt, cls._COMPACTION_LOCK_BACKOFF_MAX_SECONDS),
                    pause,
                )
            except psycopg2.errors.LockNotAvailable:
                log.warning("[LIVE] Compacting %s stopped while waiting for its lock; it stays owed", table)
                return False
            pages_after = db_mgr.db.query_one(pages_sql)
        report = '\n'.join(notices)
        found = cls._COMPACTION_FOUND.search(report)
        kept = cls._COMPACTION_KEPT.search(report)
        log.info(
            "[LIVE] Compacted %s (VACUUM FULL) in %.4fs: %s removable and %s nonremovable row versions, "
            "%s of them dead but not removable yet; %s pages before, %s after",
            table,
            perf_counter() - time_start,
            found[1] if found else "?",
            found[2] if found else "?",
            kept[1] if kept else "?",
            pages_before,
            pages_after,
        )
        return True

    @classmethod
    def _compaction_horizon_holder(cls, db: Db, target: str, pause: Callable[[float], bool]) -> HorizonHolder | None:
        """The oldest snapshot older than `target` still open after the wait; None when none is.

        Waits up to compaction_horizon_wait seconds (None: until none is open),
        checking every HIVE_POSTS_COMPACTION_HORIZON_POLL_SECONDS, and less when
        `pause` returns False. The sync's root connection is left out: it holds
        only the snapshot of the live block it is processing.
        """
        own = f'hivemind_{cls.db().name}'
        limit = cls.compaction_horizon_wait
        holders = horizon_holders(db, target, own)
        if not holders:
            log.info("[LIVE] hive_posts compaction: no snapshot older than its start is open")
            return None
        oldest = holders[0]
        log.info(
            "[LIVE] hive_posts compaction waits %s for %d snapshot(s) older than its start, the oldest %s",
            "without a limit" if limit is None else f"up to {limit}s",
            len(holders),
            oldest,
        )
        waited = 0
        checks = 0
        while limit is None or waited < limit:
            step = (
                HIVE_POSTS_COMPACTION_HORIZON_POLL_SECONDS
                if limit is None
                else min(HIVE_POSTS_COMPACTION_HORIZON_POLL_SECONDS, limit - waited)
            )
            if not pause(step):
                return oldest
            waited += step
            checks += 1
            holders = horizon_holders(db, target, own)
            if not holders:
                log.info("[LIVE] hive_posts compaction waited %ds for the snapshots older than its start", waited)
                return None
            if holders[0].holder != oldest.holder:
                oldest = holders[0]
                log.info("[LIVE] hive_posts compaction waits for %s", oldest)
            elif checks % cls._COMPACTION_WAIT_LOG_EVERY_CHECKS == 0:
                log.info("[LIVE] hive_posts compaction has waited %ds, still for %s", waited, oldest)
        return oldest

    @classmethod
    def _recalculate_all_posts_votes_and_children(cls, db: Db) -> None:
        """recalculate_all_posts_votes_and_children's steps, its post id ranges on finalization_workers connections.

        Each range is a transaction of its own that writes only its own posts, so
        the ranges never wait on each other's row locks. Every step is idempotent:
        a rerun after an interruption anywhere computes the same values and
        rewrites only the rows still stale. prepare_posts_children is skipped
        when it ran beside the vacuums before the fills (_prepare_posts_children).
        """
        time_start = perf_counter()
        prepared, cls._posts_children_prepared = cls._posts_children_prepared, False
        if not prepared:
            cls._execute_query_with_modified_work_mem(db=db, sql=f"SELECT {SCHEMA_NAME}.prepare_posts_children()")
        prepare = "beside the vacuums" if prepared else f"{perf_counter() - time_start:.4f}s"

        max_id = db.query_one(f"SELECT COALESCE(MAX(id), 0) FROM {SCHEMA_NAME}.hive_posts")
        ranges = cls._post_id_ranges(max_id, cls.finalization_workers * cls._RECOMPUTE_RANGES_PER_WORKER)
        methods = [
            (f'hive_posts ids {first}..{last}', cls._recalculate_posts_range, [db, first, last])
            for first, last in ranges
        ]
        ranges_start = perf_counter()
        cls.process_tasks_in_threads(
            "[MASSIVE] Recalculated the posts' votes and children by ranges.",
            methods,
            max_workers=cls.finalization_workers,
        )
        ranges_time = perf_counter() - ranges_start
        db.query_no_return(f"TRUNCATE TABLE {SCHEMA_NAME}.__post_children")
        log.info(
            "[MASSIVE] recalculate_all_posts_votes_and_children executed in %.4fs "
            "(prepare_posts_children %s, %d ranges on %d connections %.4fs)",
            perf_counter() - time_start,
            prepare,
            len(ranges),
            cls.finalization_workers,
            ranges_time,
        )

    @classmethod
    def _prepare_posts_children(cls, db: Db) -> None:
        """Run prepare_posts_children on a connection of its own, for the initial-sync recompute after the vacuums.

        It reads only hive_posts, which nothing writes between the end of the batches
        and the recompute, so it runs beside the vacuums and the hive_votes ordering
        rather than after them; the recompute then starts from its tables. Skipped
        when a shutdown was requested.
        """
        if cls._interrupted("prepare_posts_children"):
            return
        with AutoDbDisposer(db, 'prepare_posts_children') as db_mgr:
            time_start = perf_counter()
            cls._execute_query_with_modified_work_mem(
                db=db_mgr.db, sql=f"SELECT {SCHEMA_NAME}.prepare_posts_children()"
            )
            log.info(
                "[MASSIVE] prepare_posts_children executed beside the vacuums in %.4fs", perf_counter() - time_start
            )
        cls._posts_children_prepared = True

    @classmethod
    def _post_id_ranges(cls, max_id: int, count: int) -> list[tuple[int, int]]:
        """`count` disjoint ranges of equal width covering the post ids 0 .. _MAX_POST_ID, the last one open-ended."""
        width = max_id // count + 1
        ranges = [(i * width, (i + 1) * width - 1) for i in range(count)]
        ranges[-1] = (ranges[-1][0], cls._MAX_POST_ID)
        return ranges

    @classmethod
    def _recalculate_posts_range(cls, db: Db, first_id: int, last_id: int) -> None:
        with AutoDbDisposer(db, f"recalculate_posts_{first_id}") as db_mgr:
            cls._execute_query(
                db_mgr.db, f"SELECT {SCHEMA_NAME}.recalculate_posts_votes_and_children({first_id}, {last_id})"
            )

    @classmethod
    def _finish_hive_feed_cache(cls, db, last_imported_block, current_imported_block) -> None:
        with AutoDbDisposer(db, "finish_hive_feed_cache") as db_mgr:
            time_start = perf_counter()
            sql = f"SELECT {SCHEMA_NAME}.update_feed_cache({last_imported_block}, {current_imported_block});"
            cls._execute_query_with_modified_work_mem(db=db_mgr.db, sql=sql)
            log.info("[MASSIVE] update_feed_cache executed in %.4fs", perf_counter() - time_start)

    @classmethod
    def _finish_payout_stats_view(cls, db) -> None:
        with AutoDbDisposer(db, "finish_payout_stats_view") as db_mgr:
            time_start = perf_counter()
            PayoutStats.generate(db=db_mgr.db, separate_transaction=True)
            log.info("[MASSIVE] payout_stats_view executed in %.4fs", perf_counter() - time_start)

    @classmethod
    def _finish_communities_posts_and_rank(cls, db) -> None:
        with AutoDbDisposer(db, "finish_communities_posts_and_rank") as db_mgr:
            time_start = perf_counter()
            db_mgr.db.query("START TRANSACTION")
            update_communities_posts_and_rank(db_mgr.db)
            db_mgr.db.query("COMMIT")
            log.info("[MASSIVE] update_communities_posts_and_rank executed in %.4fs", perf_counter() - time_start)

    @classmethod
    def _finish_muted_parents(cls, db) -> None:
        with AutoDbDisposer(db, "finish_muted_parents") as db_mgr:
            time_start = perf_counter()
            db_mgr.db.query("START TRANSACTION")
            count = db_mgr.db.query_one(f"SELECT {SCHEMA_NAME}.propagate_all_muted_parents();")
            db_mgr.db.query("COMMIT")
            log.info(
                "[MASSIVE] propagate_all_muted_parents executed in %.4fs (%d posts updated)",
                perf_counter() - time_start,
                count or 0,
            )

    @classmethod
    def _finalize_completion_marker(
        cls, db: Db, massive_sync_preconditions: bool, last_imported_block: int, current_imported_block: int
    ) -> None:
        """Commit the finalization completion marker — always the LAST write of finalization.

        last_completed_block_num asserts "derived tables are consistent through
        this block", so it must not become durable before the fills it certifies:
        a crash mid-finalization would otherwise permanently strand blocks whose
        fills rolled back, unrepairable because the restarted finalization
        derives its range from this very marker (#337, and the same invariant as
        #336 one layer down).

        Everything in one transaction on a dedicated connection:
        - the ranged children-count update (non-initial path only): it applies
          deltas rather than absolute values, so it must commit exactly once —
          binding it to the marker gives exactly-once across crash/restart.
          All other fill tasks are idempotent and simply re-run on resume.
        - the root_id sanity check: runs before the marker so a detected
          inconsistency aborts finalization with the marker unset and the next
          startup retries the full range.
        - the context's catch-up stages (MASSIVE_WITH_INDEXES near the head), which
          replace an initial sync's once the sync is no longer initial: a later
          lag of more than 101 blocks must not drop the indexes.
        - after an initial sync's recompute, the hive_posts compaction it leaves owed
          to live sync (compact_hive_posts_if_owed).
        - update_last_completed_block itself.
        """
        with AutoDbDisposer(db, "finalize_completion_marker") as db_mgr:
            time_start = perf_counter()
            db_mgr.db.query("START TRANSACTION")
            try:
                if not massive_sync_preconditions:
                    # Update count of child posts processed during partial sync (what was held during massive sync).
                    # Its block range is inclusive, and last_imported_block is the block the previous sync completed
                    # and counted: from the next one, or that block's new comments would count twice.
                    sql = f"SELECT {SCHEMA_NAME}.update_hive_posts_children_count({last_imported_block + 1}, {current_imported_block})"
                    cls._execute_query_with_modified_work_mem(db=db_mgr.db, sql=sql, separate_transaction=False)

                # Sanity check: no root posts should have root_id = 0 after finalization
                broken = db_mgr.db.query_one(
                    f"SELECT COUNT(*) FROM {SCHEMA_NAME}.hive_posts WHERE root_id = 0 AND depth = 0 AND id != 0"
                )
                if broken:
                    log.error("[MASSIVE] CRITICAL: %d root posts still have root_id = 0 after finalization!", broken)
                    raise RuntimeError(f"Finalization failed: {broken} root posts have root_id = 0")

                set_synchronization_stages(db_mgr.db, cls.massive_sync_batch_blocks, initial_sync=False)
                if massive_sync_preconditions:
                    db_mgr.db.query_no_return(f"UPDATE {SCHEMA_NAME}.hive_state SET hive_posts_compaction_owed = true")
                db_mgr.db.query_no_return(
                    f"SELECT {SCHEMA_NAME}.update_last_completed_block({current_imported_block});"
                )
                db_mgr.db.query("COMMIT")
            except Exception:
                try:
                    db_mgr.db.query("ROLLBACK")
                except Exception:
                    log.warning("Ignoring ROLLBACK failure while aborting finalization", exc_info=True)
                raise
            # A later catch-up in this process must not take the initial sync's path.
            cls._initial_sync = False
            log.info("[MASSIVE] finalization completion marker committed in %.4fs", perf_counter() - time_start)

    @classmethod
    def _finish_notification_cache(cls, db) -> None:
        with AutoDbDisposer(db, "finish_notification_cache") as db_mgr:
            time_start = perf_counter()
            sql = f"CALL {SCHEMA_NAME}.clear_muted_notifications();"
            cls._execute_query_with_modified_work_mem(db=db_mgr.db, sql=sql)
            log.info("[MASSIVE] clear_muted_notifications executed in %.4fs", perf_counter() - time_start)

    @classmethod
    def _finish_vote_notifications(cls, db) -> None:
        """Flush vote notifications for the entire sync range at finalization.

        Vote notification scoring uses payout + pending_payout from hive_posts,
        which is only fully available after all payout virtual ops are processed.
        During massive sync batches, vote notifications are skipped because payout
        data for recent posts hasn't arrived yet (payouts come ~7 days after the post).
        At finalization, all payout data is available, so we flush all vote notifications.
        """
        with AutoDbDisposer(db, "finish_vote_notifications") as db_mgr:
            time_start = perf_counter()
            db_mgr.db.query("START TRANSACTION")
            last_block = db_mgr.db.query_one("SELECT hive.app_get_current_block_num('hivemind_app')")
            sql = f"SELECT {SCHEMA_NAME}.flush_vote_notifications_for_blocks(1, {last_block})"
            result = db_mgr.db.query_one(sql)
            db_mgr.db.query("COMMIT")
            log.info(
                "[MASSIVE] flush_vote_notifications: %s notifications in %.4fs", result, perf_counter() - time_start
            )

    @classmethod
    def _finish_vote_notifications_ranged(cls, db, last_imported_block, current_imported_block) -> None:
        """Backfill vote notifications for the range a short massive catch-up covered.

        Massive batches skip vote notifications (scoring needs payout data), and
        only the initial-massive finalization ran the full backfill — so every
        catch-up below the initial threshold silently lost its range's vote
        notifications (#338). The flush is idempotent (ON CONFLICT DO NOTHING)
        and windowed to the 90-day notification horizon inside the SQL.
        """
        with AutoDbDisposer(db, "finish_vote_notifications_ranged") as db_mgr:
            time_start = perf_counter()
            db_mgr.db.query("START TRANSACTION")
            sql = (
                f"SELECT {SCHEMA_NAME}.flush_vote_notifications_for_blocks("
                f"{last_imported_block + 1}, {current_imported_block})"
            )
            result = db_mgr.db.query_one(sql)
            db_mgr.db.query("COMMIT")
            log.info(
                "[MASSIVE] flush_vote_notifications (%d..%d): %s notifications in %.4fs",
                last_imported_block + 1,
                current_imported_block,
                result,
                perf_counter() - time_start,
            )

    @classmethod
    def _reptracker_block_processor_running(cls, db: Db) -> bool:
        """True when a session other than a hivemind one holds reputation_tracker's HAF block-processor lock.

        Every reptracker main() holds that lock for its lifetime; hivemind's sync holds it
        too (it reads reptracker_app), alongside its own, which tells its sessions apart.
        """
        return bool(
            db.query_one(
                "SELECT EXISTS (SELECT 1 FROM pg_locks l "
                "WHERE l.locktype = 'advisory' AND l.granted "
                "AND l.classid = hashtext('hive_fork_manager_app_lock') AND l.objid = hashtext('reputation_tracker') "
                "AND NOT EXISTS (SELECT 1 FROM pg_locks h WHERE h.pid = l.pid AND h.locktype = 'advisory' "
                "AND h.granted AND h.classid = hashtext('hive_fork_manager_app_lock') "
                "AND h.objid = hashtext(:app_name)))",
                app_name=APP_NAME,
            )
        )

    @classmethod
    def _reptracker_block(cls, db: Db) -> int:
        return db.query_one(f"SELECT hive.app_get_current_block_num('{REPTRACKER_SCHEMA_NAME}')") or 0

    @classmethod
    def _reputation_rescore_pending(cls, db: Db) -> bool:
        return bool(db.query_one(f"SELECT EXISTS (SELECT 1 FROM {SCHEMA_NAME}._reputation_rescore_pending)"))

    @classmethod
    def _reputation_rescore_due(cls, db: Db, block_num: int) -> bool:
        """True when finalization rescores reputation notifications itself rather than leaving it to live sync.

        That is when reptracker has processed `block_num`, so the rescoring reads the
        reputations live sync scores with, or when no reptracker block processor runs
        (nothing would advance it, e.g. a test setup that syncs it after hivemind): the
        rescoring then reads the reputations as they are, with a warning.
        """
        reptracker_block = cls._reptracker_block(db)
        if reptracker_block >= block_num:
            return True
        if not cls._reptracker_block_processor_running(db):
            log.warning(
                "[MASSIVE] %s is at block %d, behind hivemind's %d, and no reputation_tracker block processor "
                "runs; rescoring reputation notifications from the reputations as they are",
                REPTRACKER_SCHEMA_NAME,
                reptracker_block,
                block_num,
            )
            return True
        log.info(
            "[MASSIVE] %s is at block %d, behind hivemind's %d: live sync rescores reputation notifications "
            "once it reaches hivemind's block",
            REPTRACKER_SCHEMA_NAME,
            reptracker_block,
            block_num,
        )
        return False

    @classmethod
    def _defer_reputation_notification_scores(cls, db: Db, block_num: int) -> None:
        """Leave the rescoring to live sync (rescore_pending_reputation_notifications), in a durable marker.

        It commits before the completion marker, so the writers of reputation-scored
        notifications keep deferring the score > 0 cut (reputation_notification_cut_deferred)
        from the moment the initial sync's deferral ends until the rescoring applies it.
        """
        with AutoDbDisposer(db, "defer_reputation_notification_scores") as db_mgr:
            db_mgr.db.query("START TRANSACTION")
            db_mgr.db.query_no_return(f"DELETE FROM {SCHEMA_NAME}._reputation_rescore_pending")
            db_mgr.db.query_no_return(
                f"INSERT INTO {SCHEMA_NAME}._reputation_rescore_pending (block_num) VALUES ({block_num:d})"
            )
            db_mgr.db.query("COMMIT")

    @classmethod
    def rescore_pending_reputation_notifications(cls, db: Db, completed_block: int) -> None:
        """Rescore reputation notifications in the caller's transaction if finalization left it to live sync.

        Live sync calls it in the transaction of each range it processes, before writing the
        range's notifications: once reptracker has processed `completed_block` (the last block
        hivemind completed), every reputation-scored notification hivemind has written is
        rescored from the reputations live sync scores with, those scoring <= 0 are deleted
        and the pending marker with them, so the range's own writers apply the score > 0 cut.
        Being in live sync's transaction, it races none of its writes. A no-op when nothing
        is pending.
        """
        rows = db.query_all(
            f"SELECT p.block_num, hive.app_get_current_block_num('{REPTRACKER_SCHEMA_NAME}') AS reptracker_block "
            f"FROM {SCHEMA_NAME}._reputation_rescore_pending p LIMIT 1"
        )
        if not rows:
            return
        finalized_block, reptracker_block = rows[0][0], rows[0][1] or 0
        if reptracker_block < completed_block:
            if cls._rescore_wait_checks % cls._REPTRACKER_LOG_EVERY_CHECKS == 0:
                log.info(
                    "[SINGLE] Reputation notification rescore pending since block %d: waiting for %s (block %d) "
                    "to reach block %d",
                    finalized_block,
                    REPTRACKER_SCHEMA_NAME,
                    reptracker_block,
                    completed_block,
                )
            cls._rescore_wait_checks += 1
            return
        time_start = perf_counter()
        update_sql, delete_sql = cls._reputation_rescore_sql()
        db.query_no_return(update_sql)
        db.query_no_return(delete_sql)
        db.query_no_return(f"DELETE FROM {SCHEMA_NAME}._reputation_rescore_pending")
        cls._rescore_wait_checks = 0
        log.info(
            "[SINGLE] Deferred reputation notification rescore (pending since block %d) ran at block %d, "
            "%s at block %d, in %.4fs",
            finalized_block,
            completed_block,
            REPTRACKER_SCHEMA_NAME,
            reptracker_block,
            perf_counter() - time_start,
        )

    @classmethod
    def finish_pending_reputation_rescore(cls) -> None:
        """Run a rescore finalization left to live sync, for a sync that stops with no live sync to follow.

        A sync stopped at --test-max-block (a test fixture's seed) never runs a live range,
        so a rescore left pending would leave the notifications scored from the reputations
        known when they were written. This waits, while a reputation_tracker block processor
        runs, for reptracker to reach the pending block, then rescores as finalization would
        have; with no processor running it rescores from the reputations as they are.
        A shutdown requested meanwhile leaves the rescore pending. A no-op when nothing is pending.
        """
        db = cls.db()
        rows = db.query_all(f"SELECT block_num FROM {SCHEMA_NAME}._reputation_rescore_pending LIMIT 1")
        if not rows:
            return
        pending_block = rows[0][0]
        checks = 0
        while cls._reptracker_block(db) < pending_block and cls._reptracker_block_processor_running(db):
            if cls._interrupted("pending reputation notification rescore"):
                return
            if checks % cls._REPTRACKER_LOG_EVERY_CHECKS == 0:
                log.info(
                    "No live sync follows: waiting for %s (block %d) to reach block %d "
                    "to rescore reputation notifications",
                    REPTRACKER_SCHEMA_NAME,
                    cls._reptracker_block(db),
                    pending_block,
                )
            checks += 1
            sleep(cls._REPTRACKER_POLL_SECONDS)
        # Logs the warning when reptracker stopped short of the block.
        cls._reputation_rescore_due(db, pending_block)
        cls._finish_reputation_notification_scores(db)

    @classmethod
    def _reputation_rescore_sql(cls) -> tuple[str, str]:
        """The rescoring of the reputation-scored notifications (types 11-16) and the deletion of those scoring <= 0."""
        update_sql = f"""
                WITH log_account_rep AS (
                    SELECT account_id,
                        LOG(10, ABS(nullif(reputation, 0))) AS rep,
                        (CASE WHEN reputation < 0 THEN -1 ELSE 1 END) AS is_neg
                    FROM {REPTRACKER_SCHEMA_NAME}.account_reputations
                ),
                calculate_rep AS (
                    SELECT account_id, GREATEST(lar.rep - 9, 0) * lar.is_neg AS rep
                    FROM log_account_rep lar
                ),
                final_rep AS (
                    SELECT account_id, (cr.rep * 7.5 + 25)::INT AS rep FROM calculate_rep cr
                ),
                -- Like the writers' COALESCE(reputation_score(src), 25): a source without a
                -- reputation row scores 25, also when a stale score was written for it.
                account_score AS (
                    SELECT ha.id, COALESCE(fr.rep, 25) AS score
                    FROM {SCHEMA_NAME}.hive_accounts ha
                    LEFT JOIN final_rep fr ON ha.id = fr.account_id
                )
                UPDATE {SCHEMA_NAME}.hive_notification_cache hnc
                SET score = acs.score
                FROM account_score acs
                WHERE hnc.src = acs.id
                    AND hnc.type_id IN (11, 12, 13, 14, 15, 16)
                    AND hnc.score != acs.score
            """
        delete_sql = f"""
                DELETE FROM {SCHEMA_NAME}.hive_notification_cache
                WHERE type_id IN (11, 12, 13, 14, 15, 16)
                    AND score <= 0
            """
        return update_sql, delete_sql

    @classmethod
    def _finish_reputation_notification_scores(cls, db: Db) -> None:
        """Recalculate reputation-based notification scores using final reputation data.

        During massive sync, the scores of the notifications scored by their
        source's reputation (subscribe, reply, reblog, follow, mention) are computed
        from reptracker_app.account_reputations at flush time. Since the reputation
        tracker runs concurrently, scores may reflect incomplete reputation data.
        This finalization step corrects them using the final values. The initial
        sync's flushes keep these rows whatever their score
        (reputation_notification_cut_deferred), so the score > 0 cut that live
        sync applies at write time is applied here, on the final scores. A rescore
        an earlier finalization left to live sync is done with it.
        """
        with AutoDbDisposer(db, "finish_reputation_notification_scores") as db_mgr:
            time_start = perf_counter()
            update_sql, delete_sql = cls._reputation_rescore_sql()
            db_mgr.db.query("START TRANSACTION")
            cls._execute_query_with_modified_work_mem(db=db_mgr.db, sql=update_sql, separate_transaction=False)
            cls._execute_query(db_mgr.db, delete_sql)
            cls._execute_query(db_mgr.db, f"DELETE FROM {SCHEMA_NAME}._reputation_rescore_pending")
            db_mgr.db.query("COMMIT")
            log.info(
                "[MASSIVE] finish_reputation_notification_scores executed in %.4fs",
                perf_counter() - time_start,
            )

    @staticmethod
    def _resolve(future: Future[None], method: Callable[..., Any], *args: Any) -> None:
        """Run `method(*args)`, then resolve `future` with its outcome; its exception is re-raised."""
        try:
            method(*args)
        except BaseException as exc:
            future.set_exception(exc)
            raise
        future.set_result(None)

    @classmethod
    def time_collector(cls, func, args):
        startTime = FOSM.start()
        func(*args)
        return FOSM.stop(startTime)

    @classmethod
    def process_tasks_in_threads(
        cls,
        info: str,
        methods: Sequence[tuple[str, Callable[..., Any], Sequence[Any]]],
        max_workers: int | None = None,
    ) -> None:
        """Run each (description, method, args) task in a pool of `max_workers` threads (default Db.max_connections).

        Returns once every task finished. When a task fails, the tasks not started yet are
        cancelled and the running ones are waited for before the first failure is re-raised,
        so no task (and no statement it issued) outlives the call.
        """
        start_time = perf_counter()
        completedThreads = 0
        with ThreadPoolExecutor(max_workers=max_workers or Db.max_connections) as pool:
            futures = {
                pool.submit(cls.time_collector, method, args): (description) for (description, method, args) in methods
            }
            for future in as_completed(futures):
                description = futures[future]
                completedThreads = completedThreads + 1
                try:
                    elapsedTime = future.result()
                    FOSM.final_stat(description, elapsedTime)
                except Exception as exc:
                    log.error(f'{description!r} generated an exception: {exc}')
                    pool.shutdown(wait=True, cancel_futures=True)
                    raise exc

        log.info(f'{info} Real elapsed time: {perf_counter() - start_time:.3f}, completed threads: {completedThreads}')

    @classmethod
    def _interrupted(cls, phase) -> bool:
        """True when a shutdown was requested; finalization stops at task boundaries.

        Safe at any boundary: the completion marker only commits at the very end
        (_finalize_completion_marker), so an interrupted finalization is retried
        with the same range on the next startup, and every task that may have
        already committed is idempotent under that re-run.
        """
        from hive.signals import can_continue_thread

        if can_continue_thread():
            return False
        log.warning(
            "[MASSIVE] Shutdown requested — stopping finalization before %s. "
            "The completion marker is not set; finalization will resume from the same range on next startup.",
            phase,
        )
        return True

    @classmethod
    def _finish_all_tables(
        cls,
        massive_sync_preconditions: bool,
        last_imported_block: int,
        current_imported_block: int,
        search_index: Future[None] | None = None,
    ) -> bool:
        """Fill derived tables after massive sync. Returns True when finalization completed.

        `search_index` is the BM25 build started before the vacuums
        (_start_bm25_index), if any; its failure fails finalization after Part 0.

        Ordering contract: all fill tasks run (idempotently re-runnable) BEFORE
        _finalize_completion_marker commits last_completed_block_num as the very
        last write. Never add a task after the marker, and never let a task
        commit the marker early — see #337 for the incident this prevents.
        """
        start_time = FOSM.start()

        log.info("#############################################################################")

        if cls._interrupted("Part 0 fills"):
            return False

        # Dependency graph (A <- B: B reads what A writes), which the parts follow:
        #   hive_votes ordering (in the vacuums before the fills) <- hive_posts' vote
        #       aggregates, which read the votes from the order index CLUSTER rebuilt;
        #       hive_votes' other indexes and constraints <- notifications (Part 1);
        #       their builds' memory <- hive_posts' index builds (_hold_build_memory)
        #   hive_posts: vote aggregates + children (by post id ranges on several
        #       connections), root_id repair, muted parents (one thread, see
        #       _finish_hive_posts) <- vote_notifications of the initial path, which
        #       scores by vote_rshares/abs_rshares; the children counts and muted
        #       descendants those read from hive_posts alone (prepare_posts_children)
        #       are collected beside the vacuums before the fills
        #   feed cache, payout_stats_view, communities rank, BM25 index: read no
        #       column a finalization task writes, so they run beside hive_posts;
        #       the BM25 build started before the vacuums (_start_bm25_index)
        #   notification_cache, vote_notifications <- reputation scores (or their
        #       deferral to live sync)
        #   every task <- completion marker
        # Part 0 is everything without a predecessor; its critical path is the
        # hive_posts thread.
        long_snapshots: list[Future[Any]] = [] if search_index is None else [search_index]
        methods: list[tuple[str, Callable[..., Any], Sequence[Any]]] = []
        if cls._votes_order_deferred:
            # The ordering ran in the vacuums before; hive_votes' other indexes and its
            # constraints are restored beside the recompute, which needs none of them.
            # Submitted first, so it never waits for a worker behind hive_posts.
            methods.append(('hive_votes_indexes', cls._order_deferred_hive_votes, []))
        methods += [
            ('hive_feed_cache', cls._finish_hive_feed_cache, [cls.db(), last_imported_block, current_imported_block]),
            (
                'hive_posts',
                cls._finish_hive_posts,
                [cls.db(), massive_sync_preconditions, last_imported_block, current_imported_block, long_snapshots],
            ),
        ]
        if massive_sync_preconditions:
            methods += [
                ('payout_stats_view', cls._finish_payout_stats_view, [cls.db()]),
                ('communities_posts_and_rank', cls._finish_communities_posts_and_rank, [cls.db()]),
            ]
        else:
            # The initial path backfills vote notifications in Part 1; short
            # catch-ups must backfill their own range or lose it forever (#338).
            methods.append(
                (
                    'vote_notifications',
                    cls._finish_vote_notifications_ranged,
                    [cls.db(), last_imported_block, current_imported_block],
                )
            )
        cls.process_tasks_in_threads("[MASSIVE] %i threads finished filling tables. Part nr 0", methods)
        if search_index is not None:
            search_index.result()

        if massive_sync_preconditions:
            if cls._interrupted("Part 1 notification fills"):
                return False

            methods = [
                ('notification_cache', cls._finish_notification_cache, [cls.db()]),
                ('vote_notifications', cls._finish_vote_notifications, [cls.db()]),
            ]
            # Notifications are dependent on many tables, therefore it's necessary to calculate it at the end
            cls.process_tasks_in_threads("[MASSIVE] %i threads finished filling tables. Part nr 1", methods)

        # Recalculate reputation-based notification scores after all notifications are
        # flushed (and, on the initial-massive path, muted ones cleared). Runs sequentially
        # to avoid concurrent access to hive_notification_cache with the tasks above. Every
        # initial sync needs it, however short: its flushes deferred the score > 0 cut here;
        # so does a sync whose earlier finalization left it pending. reptracker syncs beside
        # hivemind and may be far behind its block: rather than hold the completion marker
        # (and go-live) for it, the rescoring is then left to live sync, which runs it once
        # reptracker reaches hivemind's block (rescore_pending_reputation_notifications).
        if (
            massive_sync_preconditions
            or last_imported_block <= SEED_LAST_COMPLETED_BLOCK
            or cls._reputation_rescore_pending(cls.db())
        ):
            if cls._reputation_rescore_due(cls.db(), current_imported_block):
                cls._finish_reputation_notification_scores(cls.db())
            else:
                cls._defer_reputation_notification_scores(cls.db(), current_imported_block)

        if cls._interrupted("completion marker"):
            return False

        # The very last write: ranged children delta (non-initial), root_id sanity
        # check, and last_completed_block_num, atomically.
        cls._finalize_completion_marker(
            cls.db(), massive_sync_preconditions, last_imported_block, current_imported_block
        )

        real_time = FOSM.stop(start_time)

        log.info("=== FILLING FINAL DATA INTO TABLES ===")
        threads_time = FOSM.log_current("Total final operations time")
        log.info(
            f"Elapsed time: {real_time:.4f}s. Calculated elapsed time: {threads_time:.4f}s. Difference: {real_time - threads_time:.4f}s"
        )
        FOSM.clear()
        log.info("=== FILLING FINAL DATA INTO TABLES ===")
        return True

    @classmethod
    def disable_autovacuum_for_massive_sync(cls) -> None:
        """Hand vacuum scheduling of the race-prone table(s) over to boundary vacuums."""
        for table in cls.MASSIVE_VACUUM_THRESHOLDS:
            cls.db().query_no_return(
                f"ALTER TABLE {SCHEMA_NAME}.{table} SET (autovacuum_enabled = off, toast.autovacuum_enabled = off)"
            )
        log.info("[MASSIVE] Autovacuum disabled on %s; boundary vacuums take over", list(cls.MASSIVE_VACUUM_THRESHOLDS))

    @classmethod
    def restore_autovacuum_after_massive_sync(cls) -> None:
        for table in cls.MASSIVE_VACUUM_THRESHOLDS:
            cls.db().query_no_return(
                f"ALTER TABLE {SCHEMA_NAME}.{table} RESET (autovacuum_enabled, toast.autovacuum_enabled)"
            )
        log.info("[MASSIVE] Autovacuum reloptions restored on %s", list(cls.MASSIVE_VACUUM_THRESHOLDS))

    @classmethod
    def run_boundary_vacuums(cls, db: Db | None = None) -> list[str]:
        """Vacuum any watched table whose dead tuples exceed its threshold.

        Called between chunks with no flush statement in flight; plain VACUUM
        (visibility map limits it to recently-churned pages, and the heavy
        indexes are dropped during massive sync anyway). The thresholds are read,
        and the vacuum connections cloned, on `db` (default: the shared connection).
        """
        db = db or cls.db()
        names = ','.join(f"'{t}'" for t in cls.MASSIVE_VACUUM_THRESHOLDS)
        rows = db.query_all(
            f"SELECT relname, n_dead_tup FROM pg_stat_user_tables WHERE schemaname = '{SCHEMA_NAME}' AND relname IN ({names})"
        )
        due = [
            row._mapping['relname']
            for row in rows
            if row._mapping['n_dead_tup'] >= cls.MASSIVE_VACUUM_THRESHOLDS[row._mapping['relname']]
        ]
        if not due:
            return []

        def vacuum_table(table, db) -> None:
            cls._run_vacuum(db, "boundary_vacuum", f"VACUUM {SCHEMA_NAME}.{table}")

        methods = [('VACUUM ' + table, vacuum_table, [table, db]) for table in due]
        cls.process_tasks_in_threads("Boundary vacuum on hivemind tables", methods, max_workers=cls.vacuum_workers)
        return due

    @classmethod
    def vacuum_tables_in_threads(
        cls,
        plain: Sequence[str] = (),
        frozen: Sequence[str] = (),
        tasks: Sequence[tuple[str, Callable[..., Any], Sequence[Any]]] = (),
    ) -> None:
        """Vacuum each table once, in parallel, with ANALYZE: plain for `plain`, FREEZE for `frozen`.

        `tasks`, vacuums of their own as (description, method, args), start first in the same pool.
        Each table's vacuum logs its start and its end, with its duration.
        """

        def vacuum_table(table: str, options: str, db: Db) -> None:
            log.info("Vacuuming table %s (%s): started", table, options)
            time_start = perf_counter()
            if cls._run_vacuum(db, "vacuum", f"VACUUM ({options}) {table}"):
                log.info("Vacuumed table %s (%s) in %.4fs", table, options, perf_counter() - time_start)

        methods = list(tasks)
        methods += [('VACUUM ' + table, vacuum_table, [table, "VERBOSE, ANALYZE", cls.db()]) for table in plain]
        methods += [
            ('VACUUM ' + table, vacuum_table, [table, "FREEZE, VERBOSE, ANALYZE", cls.db()]) for table in frozen
        ]

        cls.process_tasks_in_threads("Requesting vacuum on hivemind tables", methods, max_workers=cls.vacuum_workers)

    @classmethod
    def _run_vacuum(cls, db: Db, name: str, sql: str) -> bool:
        """Run a VACUUM statement on a connection of its own; skip it when no connection can be opened.

        Returns whether the statement ran.

        The database is shared with other HAF apps, so its connection slots may be
        exhausted (too many clients, slots reserved for superusers). A vacuum only
        speeds up what follows it, so after a few attempts it is skipped (autovacuum
        covers the table later) rather than failing finalization.
        """
        disposer = cls._vacuum_connection(db, name, sql)
        if disposer is None:
            return False
        with disposer as db_mgr:
            db_mgr.db.query_no_return_autocommit(sql)
        return True

    @classmethod
    def _vacuum_connection(cls, db: Db, name: str, sql: str) -> AutoDbDisposer | None:
        """A connection of its own to run the VACUUM `sql` on, after a few attempts; None (logged) when none opens."""
        for attempt in range(1, cls._VACUUM_CONNECT_ATTEMPTS + 1):
            try:
                return AutoDbDisposer(db, name)
            except psycopg2.OperationalError as exc:
                if attempt == cls._VACUUM_CONNECT_ATTEMPTS:
                    log.warning("Skipping %s: no connection after %d attempts: %s", sql, attempt, exc)
                    return None
                log.warning(
                    "Cannot connect for %s (attempt %d/%d): %s; retrying after backoff",
                    sql,
                    attempt,
                    cls._VACUUM_CONNECT_ATTEMPTS,
                    exc,
                )
                sleep(cls._VACUUM_CONNECT_BACKOFF_SECONDS * attempt)
        return None

    @classmethod
    def start_visibility_watch(cls) -> None:
        """Start, once per process, the background VisibilityWatch that vacuums the large tables until all-visible.

        It first compacts hive_posts when that is owed (compact_hive_posts_if_owed):
        its vacuum of hive_posts would otherwise scan the row versions the
        compaction removes, and hold a lock the compaction waits for.
        """
        if cls._visibility_watch is not None:
            return
        cls._visibility_watch = VisibilityWatch(
            cls.db(), cls._vacuum_for_visibility, before_rounds=cls.compact_hive_posts_if_owed
        )
        cls._visibility_watch.start()

    @classmethod
    def visibility_watch_connections(cls) -> tuple[str, ...]:
        """The application_names of the visibility watch's connections, once this process started the watch; else ().

        They open and close beside live sync, so they are neither a leak of a block
        nor a leftover of an earlier process.
        """
        if cls._visibility_watch is None:
            return ()
        names = (cls._VISIBILITY_VACUUM_NAME, CHECK_CONNECTION_NAME, cls._COMPACTION_NAME, cls._COMPACTION_CHECK_NAME)
        return tuple(f'hivemind_{name}' for name in names)

    @classmethod
    def stop_visibility_watch(cls, timeout: float = 30.0) -> None:
        """Stop the visibility watch, cancelling its running vacuums (a compaction's too), and wait up to `timeout` seconds."""
        watch = cls._visibility_watch
        if watch is None or not watch.is_alive():
            return
        watch.stop()
        try:
            cls.db().query_no_return(
                "SELECT pg_cancel_backend(pid) FROM pg_stat_activity "
                "WHERE application_name IN "
                f"('hivemind_{cls._VISIBILITY_VACUUM_NAME}', 'hivemind_{cls._COMPACTION_NAME}') AND usename = current_user"
            )
        except psycopg2.Error as exc:
            # Its vacuums then end with their connections, at the latest when the
            # next start terminates the leftover hivemind_* connections.
            log.warning("Cannot cancel the visibility vacuums: %s", exc)
        watch.join(timeout)
        if watch.is_alive():
            log.warning("The visibility watch did not stop within %.0fs", timeout)

    @classmethod
    def _vacuum_for_visibility(cls, tables: Sequence[str]) -> None:
        def vacuum_table(table: str, db: Db) -> None:
            time_start = perf_counter()
            if cls._run_vacuum(db, cls._VISIBILITY_VACUUM_NAME, f"VACUUM {table}"):
                log.info("[VISIBILITY] Vacuumed %s in %.4fs", table, perf_counter() - time_start)

        methods = [('VACUUM ' + table, vacuum_table, [table, cls.db()]) for table in tables]
        cls.process_tasks_in_threads("Visibility vacuum on hivemind tables", methods, max_workers=cls.vacuum_workers)

    @classmethod
    def vacuum_all_hivemind_tables_in_threads(
        cls, beside: Sequence[tuple[str, Callable[..., Any], Sequence[Any]]] = ()
    ) -> None:
        """Vacuum every hivemind table once before finalization, with the `beside` tasks first in the same pool.

        Tables finalization doesn't write are frozen here, their last vacuum of
        the sync (HAF queues no freeze for hive_post_data or hive_permlink_data,
        which have no registered indexes). The tables it writes get a plain
        vacuum so its updates reuse the freed space; they are frozen after it.
        hive_votes, when its ordering was deferred to finalization, is ordered and
        analyzed on a task of its own instead (_order_hive_votes_by_post), or that
        task waits for the ordering the index phase started (_finish_votes_ordering); the fills
        restore its other indexes beside the recompute, and live sync's
        VisibilityWatch vacuums it. hive_post_data is frozen on
        a task of its own (_freeze_post_data), unless finalization builds the BM25
        index: that build's task freezes it first, beside these vacuums. The
        recompute's scratch tables (__post_children and the like) are left out: a
        `beside` task may drop or truncate them while the round runs.
        """
        log.info("Requesting vacuum on hivemind tables")
        sql = f"""
SELECT table_schema || '.' || table_name AS table_name
FROM information_schema.tables
WHERE table_schema = '{SCHEMA_NAME}' AND table_type = 'BASE TABLE' AND table_name NOT LIKE '\\_\\_%'
"""
        rows = cls.db().query_all(sql)
        tables = [row._mapping["table_name"] for row in rows]
        written = cls._finalization_written_tables()
        post_data = cls._POST_DATA_TABLE
        own_tasks: dict[str, tuple[str, Callable[..., Any], Sequence[Any]]] = {}
        if cls._votes_order_deferred:
            own_tasks[f'{SCHEMA_NAME}.hive_votes'] = ('order hive_votes', cls._finish_votes_ordering, [cls.db()])
        if post_data in tables and not cls._bm25_build_due():
            own_tasks[post_data] = ('VACUUM ' + post_data, cls._freeze_post_data, [cls.db()])

        cls.vacuum_tables_in_threads(
            plain=[t for t in tables if t in written],
            frozen=[t for t in tables if t not in written and t != post_data and t not in own_tasks],
            tasks=[*beside, *own_tasks.values()],
        )

    @classmethod
    def _finalization_written_tables(cls) -> list[str]:
        return [f"{SCHEMA_NAME}.{table}" for table in cls._FINALIZATION_WRITTEN_TABLES]

    @classmethod
    def ensure_finalize_massive_sync(cls, last_imported_blocks, last_completed_blocks) -> bool:
        if last_imported_blocks > last_completed_blocks:
            if cls.db().is_trx_active():
                cls.db().query_no_return("COMMIT")

            # The payouts the last pipelined Stage B left, before the recompute reads is_paidout.
            cls.db().query_no_return(f"SELECT {SCHEMA_NAME}.apply_deferred_payouts()")

            # Idempotent on purpose: after a crash the process-local state is gone
            # but the reloptions persist, so always RESET them at finalization.
            cls.restore_autovacuum_after_massive_sync()

            is_initial_massive = (
                last_imported_blocks - last_completed_blocks
            ) > MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS

            # After the RESET above, which the build's own toast reloption must follow.
            with ThreadPoolExecutor(max_workers=1) as search_pool:
                search_index = cls._start_bm25_index(search_pool)
                if is_initial_massive:
                    cls.vacuum_all_hivemind_tables_in_threads(
                        beside=[('prepare_posts_children', cls._prepare_posts_children, [cls.db()])]
                    )
                else:
                    # A deferred ordering and index restore of a sync too short for the vacuums.
                    cls._order_deferred_hive_votes()

                if not cls._finish_all_tables(
                    is_initial_massive, last_completed_blocks, last_imported_blocks, search_index
                ):
                    # Interrupted by a shutdown request before the completion marker
                    # was committed; the next startup re-runs finalization with the
                    # same range. Skip the post-finalization vacuums.
                    cls._restore_deferred_indexes()
                    return True

            if is_initial_massive:
                # hive_posts is compacted, which freezes its rows, in live sync
                # (compact_hive_posts_if_owed), once no snapshot keeps the row versions
                # the recompute replaced; a vacuum now would not get past those either.
                # Its visibility map is set by the VisibilityWatch live sync starts,
                # beside live sync, rather than by one more serial pass over the whole
                # table (8.8 M pages on mainnet) before it.
                hive_posts = f"{SCHEMA_NAME}.hive_posts"
                cls.vacuum_tables_in_threads(frozen=[t for t in cls._finalization_written_tables() if t != hive_posts])

            log_coverage(cls.db(), "[MASSIVE] After finalization")
            log.info("[MASSIVE] Massive sync complete!")
            return True
        cls._restore_deferred_indexes()
        return False

    @staticmethod
    def status():
        """Basic health status: head block/time, current age (secs)."""
        sql = f"SELECT * FROM {SCHEMA_NAME}.get_head_state()"
        row = DbState.db().query_row(sql)._mapping
        return {
            'db_head_block': row['num'],
            'db_head_time': str(row['created_at']),
            'db_head_age': int(time.time() - row['age']),
        }

    @classmethod
    def _is_schema_loaded(cls) -> bool:
        """Check if the schema has been loaded into db yet."""
        return bool(cls.db().query_one(f"SELECT 1 FROM pg_catalog.pg_tables WHERE schemaname = '{SCHEMA_NAME}';"))

    @classmethod
    def _is_feed_cache_empty(cls) -> bool:
        """Check if the hive_feed_cache table is empty.

        If empty, it indicates that the massive sync has not finished.
        """
        return not cls.db().query_one(f"SELECT 1 FROM {SCHEMA_NAME}.hive_feed_cache LIMIT 1")
