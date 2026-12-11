"""Hive sync manager."""

import ast
import logging
import sys
import time
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from time import perf_counter as perf
from types import TracebackType
from typing import Any

import psycopg2

from hive.conf import APP_NAME, SCHEMA_NAME, Conf
from hive.db.adapter import Db
from hive.db.db_state import DbState, TableSchemaBehindError
from hive.indexer.accounts import Accounts
from hive.indexer.blocks import Blocks
from hive.indexer.community import Community
from hive.indexer.db_adapter_holder import DbLiveContextHolder
from hive.indexer.hive_db.haf_functions import set_synchronization_stages, stage_batch_blocks
from hive.indexer.ops_prefetch import OpsPrefetch, join_operation_stage
from hive.signals import (
    can_continue_thread,
    restore_default_signal_handlers,
    set_custom_signal_handlers,
    set_exception_thrown,
)
from hive.utils.normalize import secs_to_str
from hive.utils.payout_stats import PayoutStats
from hive.utils.stats import BroadcastObject
from hive.utils.stats import FlushStatusManager as FSM
from hive.utils.stats import OPStatusManager as OPSM
from hive.utils.stats import PrometheusClient as PC
from hive.utils.stats import WaitingStatusManager as WSM
from hive.utils.timer import Timer

log = logging.getLogger(__name__)


class MassiveSyncFailed(Exception):
    """A massive sync stopped because a thread processing its batches raised; the cause is that exception."""


class SyncHiveDb:
    time_start: float | None = None

    def __init__(self, conf: Conf, enter_sync: bool, upgrade_schema: bool) -> None:
        self._conf = conf
        self._db = conf.db()
        self._enter_sync = enter_sync
        self._upgrade_schema = upgrade_schema

        # Might be lower or higher than actual block number stored in HAF database
        self._last_block_to_process = self._conf.get('test_max_block')
        self._max_batch = conf.get('max_batch')
        self._massive_batch_blocks = conf.get('massive_sync_batch_blocks')

        self._lbound: int | None = None
        self._ubound: int | None = None
        self._databases = None
        self._live_prepared = False
        self._haf_ready = False

        self._massive_consume_blocks_futures: Future[int] | None = None
        self._massive_consume_blocks_thread_pool = ThreadPoolExecutor(max_workers=1)
        self._ops_prefetch: OpsPrefetch | None = None
        self._massive_sync_error: Exception | None = None
        self.rate: dict[str, Any] = {}

    def __enter__(self):
        if self._enter_sync:
            log.info("Entering HAF mode synchronization")

        set_custom_signal_handlers()

        # Coordinate with other hivemind processes via Postgres advisory locks.
        # The lock is held on self._db's persistent connection for the lifetime
        # of this process; on shutdown / crash the connection drops and Postgres
        # releases the lock automatically.
        if self._enter_sync:
            # Block-processor: take a SHARED lock on hivemind itself and on
            # every upstream app whose schema this sync reads at runtime --
            # currently reputation_tracker (reptracker_app referenced from
            # massive_sync.sql and hive_post_operations.sql). Blocks (with
            # NOTICE logging every minute) until any active installer of
            # those apps releases its EXCLUSIVE lock.
            self._db.query_no_return_autocommit(
                f"SELECT hive.acquire_app_block_processor_locks(ARRAY['{APP_NAME}', 'reputation_tracker'])"
            )
        else:
            # Installer (build_schema / upgrade_schema): try EXCLUSIVE lock.
            # If a block-processor is holding the shared lock the function
            # NOTICEs the holder and returns false; skip rather than racing.
            if not self._db.query_one(f"SELECT hive.try_acquire_app_install_lock('{APP_NAME}')"):
                self._skip_locked_out_install()

        Community.start_block = self._conf.get("community_start_block")
        DbState.vacuum_workers = self._conf.get("vacuum_workers")
        DbState.finalization_workers = self._conf.get("finalization_workers")
        DbState.compaction_horizon_wait = self._conf.get("compaction_horizon_wait")
        DbState.post_live_compaction = self._conf.get("post_live_compaction")
        DbState.catch_up_fk_drop_blocks = self._conf.get("catch_up_fk_drop_blocks")
        DbState.votes_order_maintenance_work_mem = self._conf.get("votes_order_maintenance_work_mem")
        DbState.massive_sync_batch_blocks = self._massive_batch_blocks
        try:
            DbState.initialize(self._enter_sync, self._upgrade_schema)
        except TableSchemaBehindError as exc:
            log.error("Refusing to sync: %s", exc)
            sys.exit(1)

        Blocks.setup(conf=self._conf)

        if self._enter_sync:
            self._set_synchronization_stages()

        self._show_info(self._db)

        self._check_log_explain_queries()

        if self._enter_sync:
            Accounts.load_ids()  # prefetch id->name and id->rank memory maps

        return self

    def _set_synchronization_stages(self) -> None:
        # From durable state, so a restart (or an upgrade) in the middle of an
        # initial sync gives it its stages back.
        set_synchronization_stages(self._db, self._massive_batch_blocks, DbState.is_initial_sync())

    def __exit__(
        self, exc_type: type[BaseException] | None, value: BaseException | None, traceback: TracebackType | None
    ):
        if self._enter_sync:
            log.info("Exiting HAF mode synchronization")

            DbState.stop_visibility_watch()

            try:
                PayoutStats.generate(self._db, separate_transaction=True)
            except Exception:
                # A failed cleanup (typically a dead DB connection — often the
                # very thing that brought us here) must not mask the original
                # exception with an unrelated traceback.
                if exc_type is None:
                    raise
                log.warning("Skipping payout_stats_view refresh during abnormal shutdown", exc_info=True)

            last_imported_block = Blocks.last_imported()
            log.info(f'LAST IMPORTED BLOCK IS: {last_imported_block}')
            log.info(f'LAST COMPLETED BLOCK IS: {Blocks.last_completed()}')

            self._close_ops_prefetch()
            Blocks.close_own_db_access()

        if self._databases:
            self._databases.close()

    @staticmethod
    def _skip_locked_out_install() -> None:
        """Exit an install the lock holders keep out: 0 when it had nothing to do, 1 when they block pending work.

        A compose `service_completed_successfully` dependency must not take a
        skipped install for a done one.
        """
        holders = DbState.install_lock_holders(APP_NAME)
        pending = DbState.pending_install_work()
        if pending:
            log.error(
                "Cannot install hivemind: its lock is held by %s, and the install has pending work: %s. "
                "Stop those processes and rerun the install.",
                holders,
                '; '.join(pending),
            )
            sys.exit(1)
        log.info("Skipping hivemind schema install: its lock is held by %s and the database is up to date.", holders)
        sys.exit(0)

    def build_database_schema(self) -> None:
        # whole code building it is already placed inside __enter__ handler, here was added only explicit messaging
        log.info("Attempting to build Hivemind database schema if needed")

    def run(self) -> None:
        start_time = perf()
        Blocks.set_head_date()

        # Kill leftover connections from previous process before opening new ones.
        # Must run before _replay_crashed_batch, which calls setup_own_db_access
        # to open flush connections — otherwise we'd kill our own fresh connections.
        self._terminate_stale_connections()

        # Detect data loss from tables an older hivemind left UNLOGGED, after a
        # PostgreSQL crash. Must run before _replay_crashed_batch: if PostgreSQL truncated the
        # UNLOGGED tables while a batch was in flight, replaying that batch
        # against empty tables fails before the reset logic would ever run,
        # crash-looping the process.
        self._check_unlogged_data_consistency()

        # A stop during the hive_votes ordering may have left the table without the
        # unique constraint a replayed batch's vote upsert names.
        DbState.ensure_votes_constraints(self._db)

        # Check for unfinished batch from prior crash
        self._replay_crashed_batch()

        # Detect (and when safe, heal) a live block skipped by a pre-#336-fix
        # process. Must run before ensure_finalize_massive_sync, which erases
        # the last_imported/last_completed mismatch that is the only evidence.
        self._recover_skipped_live_blocks()

        prev_application_stage = None

        def report_enter_to_stage(current_stage) -> bool:
            nonlocal prev_application_stage
            if prev_application_stage is None or prev_application_stage != current_stage:
                last_imported = self._db.query_one(f"SELECT hive.app_get_current_block_num( '{SCHEMA_NAME}' );")
                log.info(
                    f"Switched to `{current_stage}` mode | block: {last_imported} | processing time: {secs_to_str(perf() - start_time)}"
                )
                prev_application_stage = current_stage
                return True
            prev_application_stage = current_stage
            return False

        log.info(f"Using HAF database as block data provider, pointed by url: '{self._conf.get('database_url')}'")

        active_connections_before = self._get_active_db_connections()
        SyncHiveDb.time_start = OPSM.start()

        while True:
            try:
                self._main_loop(report_enter_to_stage, active_connections_before)
                self._raise_massive_sync_error()
                return
            except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
                # Massive sync flushes batches from separate threads and
                # connections; resuming it in-process is not safe. A process
                # restart replays the unfinished batch via _batch_queue instead.
                if DbState.is_massive_sync():
                    raise
                self._recover_from_disconnect(e)

    def _main_loop(self, report_enter_to_stage, active_connections_before) -> None:
        while True:
            # Wait for previous massive consumption BEFORE modifying context state.
            # This prevents race condition where flush threads access context while
            # app_next_iteration is modifying it. Pipelined, that is the previous
            # batch's Stage A: its Stage B, which reads no context view, runs on
            # beside the next iteration and the next batch's Stage A.
            try:
                self._wait_for_massive_consume()
                Blocks.raise_stage_b_error()
            except Exception as exc:
                # Exception from massive sync thread (deadlock, FK violation, etc).
                # Clear the future so _break_requested's _wait_for_massive_consume()
                # won't re-raise, allowing _on_stop_synchronization() to run with
                # sigint_during_massive=True (skipping FK/index restore); run()
                # raises it afterwards so the process exits non-zero.
                log.warning("Exception from massive sync thread — deferring to shutdown handler")
                self._record_massive_sync_error(exc)
                self._massive_consume_blocks_futures = None

            last_imported_block = Blocks.last_imported()

            # SqlAlchemy will not use autocommit when there is a pending transaction
            # hive.app_next_iteration issues COMMIT, and autocommit is not desired
            # because it save current block before the decision if new range of blocks will be processed or not
            if self._db.is_trx_active():
                self._db.query_no_return("COMMIT")
            self._db.query_no_return("START TRANSACTION")
            self._lbound, self._ubound = self._query_for_app_next_block()

            application_stage = self._db.query_one(f"SELECT hive.get_current_stage_name('{SCHEMA_NAME}')")

            if self._break_requested(last_imported_block, active_connections_before):
                return

            if self._lbound is None or self._ubound is None:
                if application_stage == 'wait_for_haf':
                    report_enter_to_stage(application_stage)
                if application_stage == 'live' and not self._live_prepared and not self._is_haf_ready():
                    # Caught up with a HAF that hands out no block while it restores
                    # its indexes: finalize now, beside that restore, rather than
                    # after the first block it hands out once it is ready.
                    if self._leave_massive_sync():
                        self._prepare_live(report_enter_to_stage, application_stage, last_imported_block)
                    continue
                self._idle_until_new_block(application_stage)
                continue

            # app_next_iteration updated the HAF context and recreated the
            # operations_view / blocks_view, but all of that is still inside an
            # uncommitted transaction on self._db.
            #
            # Massive sync MUST commit here because it runs load_ops_staging on a
            # *separate* DB connection (the cloned massive_instance) which cannot
            # see uncommitted DDL changes from this session — without this commit
            # the operations_view would show the old block range and the batch
            # would find no ops.  The block range is inserted into _batch_queue
            # BEFORE committing so the context advancement and the crash-recovery
            # marker are committed atomically; a crash mid-batch is then replayed
            # from _batch_queue on restart.
            #
            # Live sync must NOT commit here: the block's entire work runs on
            # this same connection, and process_live_block_sql's final COMMIT
            # makes the context advancement, the block's work, and
            # last_completed_block durable atomically.  Committing the pointer
            # early opened a window where a mid-block connection loss skipped
            # the block forever (#336).
            if application_stage in ("MASSIVE_WITHOUT_INDEXES", "MASSIVE_WITH_INDEXES"):
                self._db.query_no_return(
                    f"INSERT INTO {SCHEMA_NAME}._batch_queue (first_block, last_block) "
                    f"VALUES ({self._lbound}, {self._ubound})"
                )
                self._db.query_no_return("COMMIT")
            if application_stage == "MASSIVE_WITHOUT_INDEXES":
                DbState.set_massive_sync(True)
                report_enter_to_stage(application_stage)

                DbState.ensure_off_synchronous_commit()
                DbState.disable_wal_safety_for_massive_sync()
                DbState.ensure_fk_are_disabled()
                DbState.ensure_indexes_are_disabled()

                self._process_massive_blocks(self._lbound, self._ubound, application_stage)
            elif application_stage == "MASSIVE_WITH_INDEXES":
                DbState.set_massive_sync(True)
                if report_enter_to_stage(application_stage):
                    self.print_summary()

                DbState.ensure_off_synchronous_commit()

                DbState.ensure_fk_for_catch_up(self._lbound)
                if not DbState.are_indexes_enabled():
                    self._wait_for_massive_consume()
                    if not self._drain_massive_pipeline():
                        continue
                    # Batches run the SQL of the stage without indexes, plus an rshares
                    # update by primary key, so hive_posts' registered indexes can wait
                    # for finalization's recompute. So can the hive_votes ordering, the
                    # hive_post_data freeze and the BM25 build: finalization runs them
                    # beside HAF's index phase, where HAF's replay does not wait for them.
                    # The batches find their voted posts and sum those posts' votes
                    # through the two hive_votes indexes built here.
                    DbState.ensure_indexes_are_enabled(defer_to_finalization=True, massive_batches_follow=True)

                self._process_massive_blocks(self._lbound, self._ubound, application_stage)
            elif application_stage == "live":
                if not self._leave_massive_sync():
                    continue

                if not self._live_prepared or last_imported_block > Blocks.last_completed():
                    self._prepare_live(report_enter_to_stage, application_stage, last_imported_block)
                    continue

                if self._wait_while_haf_restores_indexes():
                    report_enter_to_stage("live: waiting for HAF to restore its indexes")
                    continue
                report_enter_to_stage(application_stage)

                log.info("[SINGLE] *** SINGLE block processing***")

                self._process_live_blocks(self._lbound, self._ubound, active_connections_before)
            else:
                self._on_stop_synchronization(active_connections_before)
                raise AssertionError(f'Unknown application stage {application_stage}')

    def _leave_massive_sync(self) -> bool:
        """Wait for the last massive batch and leave massive sync mode; False (rolled back) when it failed."""
        self._wait_for_massive_consume()  # wait for flushing massive data in thread
        if not self._drain_massive_pipeline():
            self._db.query_no_return("ROLLBACK")
            return False
        self._close_ops_prefetch()
        DbState.set_massive_sync(False)
        return True

    def _prepare_live(
        self, report_enter_to_stage: Callable[[str], bool], application_stage: str, last_imported_block: int
    ) -> None:
        """First live iteration (fresh start or massive→live transition): finalize the massive sync.

        last_imported_block is the context position read before this iteration's
        app_next_iteration, so it is the same whether or not the iteration took a range.
        """
        # While HAF restores its indexes, finalization runs beside that
        # restore: it reads only hivemind's and reptracker's tables.
        report_enter_to_stage(
            application_stage if self._is_haf_ready() else "live: finalizing while HAF restores its indexes"
        )
        # The ensure_*/finalization steps below run DDL and COMMIT on the
        # shared connection.  Roll back the open pointer advance first so it
        # can never become durable ahead of the block's work (#336); the same
        # range is re-taken on the next iteration and processed atomically.
        self._db.query_no_return("ROLLBACK")

        DbState.ensure_on_synchronous_commit()
        Blocks.set_stage_b_handoff(self._db, False)
        DbState.ensure_indexes_are_enabled(defer_to_finalization=True)
        DbState.restore_wal_safety_after_massive_sync()
        DbState.close_admin_db()  # No longer needed after massive sync

        if DbState.ensure_finalize_massive_sync(last_imported_block, Blocks.last_completed()):
            self.print_summary()

        DbState.ensure_fk_are_enabled()
        DbState.start_visibility_watch()
        self._live_prepared = True

    RECONNECT_DELAY_SECONDS = 5

    def _recover_from_disconnect(self, cause: Exception) -> None:
        """Re-establish the shared DB connection after the server dropped it.

        Losing the session rolls back the in-flight transaction INCLUDING the
        HAF context advancement done by hive.app_next_iteration (in live mode
        the pointer is only committed together with the block's work — see the
        massive-only COMMIT in _main_loop, #336), so after reconnecting the
        loop resumes exactly after the last committed block — the same
        guarantee the run_with_reconnect.sh wrapper relies on for the SQL-loop
        HAF apps (see haf#321). Postgres drops sessions on a restart and via
        idle_in_transaction_session_timeout when this process stalls (e.g. the
        swap-thrash freezes observed on API nodes); both land here.
        """
        log.warning("Database connection lost; reconnecting...", exc_info=True)
        attempt = 0
        while can_continue_thread():
            attempt += 1
            try:
                self._db.reconnect()
                # The advisory locks acquired in __enter__ died with the old
                # session; re-acquire them before touching hivemind state again.
                self._db.query_no_return_autocommit(
                    f"SELECT hive.acquire_app_block_processor_locks(ARRAY['{APP_NAME}', 'reputation_tracker'])"
                )
                log.warning(f"Reconnected to the database after {attempt} attempt(s); resuming synchronization")
                return
            except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
                log.warning(f"Reconnect attempt {attempt} failed: {e}; retrying in {self.RECONNECT_DELAY_SECONDS}s")
                time.sleep(self.RECONNECT_DELAY_SECONDS)
        # Interrupted while reconnecting — surface the original disconnection.
        raise cause

    def _replay_crashed_batch(self) -> None:
        """Check for and replay any unfinished batch from a prior crash.

        The _batch_queue table records the block range of each in-flight batch
        (two while pipelined massive sync runs a batch's Stage B beside the next
        one's Stage A). If an entry exists, the prior process crashed mid-batch
        and we must replay it. The batches are replayed in block order, one after
        the other: a batch whose Stage A committed (stage_a_applied) runs its
        Stage B only, as the next batch's Stage A may have run on top of it; any
        other runs whole. The idempotent SQL (vote num_changes, author_rewards
        guards) and the reuse of a committed posts phase, post data flush and
        follows phase (the _batch_queue markers) ensure replayed data does not
        double-count.
        """
        leftover = self._db.query_all(
            f"SELECT first_block, last_block, stage_a_applied FROM {SCHEMA_NAME}._batch_queue ORDER BY first_block"
        )
        if not leftover:
            return

        DbLiveContextHolder.set_live_context(False)
        Blocks.setup_own_db_access(shared_db_adapter=self._db)
        Blocks.set_end_of_sync_lib()
        Blocks.set_stage_b_handoff(self._db, Blocks.is_pipelined())

        for first_block, last_block, stage_a_applied in leftover:
            if stage_a_applied:
                log.info(f"Crash recovery: replaying Stage B of unfinished batch {first_block}..{last_block}")
                Blocks.process_stage_b_of_batch(first_block, last_block)
            else:
                log.info(f"Crash recovery: replaying unfinished batch {first_block}..{last_block}")
                Blocks.process_multi_sql(first_block, last_block)

            self._db.query_no_return("START TRANSACTION")
            self._db.query_no_return(f"DELETE FROM {SCHEMA_NAME}._batch_queue WHERE first_block = {first_block:d}")
            self._db.query_no_return("COMMIT")
            log.info(f"Crash recovery: batch {first_block}..{last_block} replayed successfully")

    def _recover_skipped_live_blocks(self) -> None:
        """Detect a live block whose work was lost while the context advanced past it.

        Before the pointer commit was made massive-only (#336), a mid-block
        connection loss in live sync committed the HAF context advancement
        while the block's work rolled back; on restart the block was silently
        skipped forever. The mismatch (last_imported > last_completed with no
        pending batch) is that failure's only durable signal — and the first
        live iteration erases it via ensure_finalize_massive_sync — so this
        must run before the main loop.

        When the gap is unambiguously the live-skip signature, rewind the
        context to last_completed so the lost blocks are re-processed; the
        lost work rolled back atomically, so re-processing collides with
        nothing. Rewind failures are logged and ignored — the WARNING is
        always emitted and startup is never blocked.
        """
        last_imported = Blocks.last_imported()
        last_completed = Blocks.last_completed()
        gap = last_imported - last_completed
        if gap <= 0:
            return

        if self._db.query_one(f"SELECT EXISTS(SELECT 1 FROM {SCHEMA_NAME}._batch_queue)"):
            return  # in-flight massive batch: _replay_crashed_batch owns this gap

        # During massive sync last_completed legitimately lags by huge amounts
        # (it only advances at finalization); only a small gap while the app is
        # in the live stage is the skipped-block signature.
        stage = self._db.query_one(f"SELECT hive.get_current_stage_name('{SCHEMA_NAME}')")
        if stage != 'live' or gap > (self._max_batch or 1000):
            return

        log.warning(
            "Detected %d live block(s) whose work was never committed: the HAF "
            "context is at block %d but the last completed block is %d. Blocks "
            "%d..%d were skipped by a previous process (see hivemind#336).",
            gap,
            last_imported,
            last_completed,
            last_completed + 1,
            last_imported,
        )

        try:
            was_attached = self._db.query_one(
                "SELECT hca.is_attached FROM hafd.contexts_attachment hca "
                f"JOIN hafd.contexts hc ON hc.id = hca.context_id WHERE hc.name = '{SCHEMA_NAME}'"
            )
            if was_attached:
                self._db.query_no_return(f"SELECT hive.app_context_detach('{SCHEMA_NAME}')")
            self._db.query_no_return(f"SELECT hive.app_set_current_block_num('{SCHEMA_NAME}', {last_completed})")
            if was_attached:
                self._db.query_no_return(f"SELECT hive.app_context_attach('{SCHEMA_NAME}')")
            log.warning(
                "Rewound the HAF context to block %d; blocks %d..%d will be re-processed.",
                last_completed,
                last_completed + 1,
                last_imported,
            )
        except Exception:
            log.warning(
                "Could not rewind the HAF context to block %d; blocks %d..%d remain "
                "missing from hivemind data and need a manual backfill.",
                last_completed,
                last_completed + 1,
                last_imported,
                exc_info=True,
            )

    def _check_unlogged_data_consistency(self) -> None:
        """Detect and recover from UNLOGGED table data loss after a PostgreSQL crash.

        Older hivemind versions converted several tables (hive_accounts,
        hive_posts, hive_votes, etc.) to UNLOGGED for massive sync, and a
        database they left mid-sync keeps them UNLOGGED until
        DbState.ensure_indexes_are_enabled converts them. If PostgreSQL crashes
        meanwhile, crash recovery truncates them — but the HAF context (in a
        LOGGED table) survives, creating a mismatch: the context says
        "processed up to block N" while the data tables are empty. Crash
        recovery keeps them UNLOGGED, so the check runs only while some are.

        Detection: the seed account with id=0 is inserted during initial schema
        setup and is never deleted during normal operation. If it's missing AND
        the context is ahead of last_completed_block, data was lost.

        Recovery: truncate all data tables, reset the HAF context to block 0,
        re-insert seed data, and let the sync restart from the beginning.
        """
        from hive.db.schema import unlogged_tables

        context_block = Blocks.last_imported()
        completed_block = Blocks.last_completed()

        if context_block <= completed_block:
            return

        if not unlogged_tables(self._db):
            return

        has_seed_account = self._db.query_one(f"SELECT EXISTS(SELECT 1 FROM {SCHEMA_NAME}.hive_accounts WHERE id = 0)")
        if has_seed_account:
            return

        log.warning(
            "UNLOGGED table data loss detected: HAF context at block %d but seed "
            "account missing (last_completed_block=%d). This typically happens when "
            "PostgreSQL crashes while hivemind tables are UNLOGGED during massive sync. "
            "Resetting all data and restarting sync from block 0.",
            context_block,
            completed_block,
        )

        # All hivemind data tables — order matters for FK constraints:
        # dependent tables first, then referenced tables.
        data_tables = [
            'hive_notification_cache',
            'hive_moderation_log',
            'hive_feed_cache',
            'hive_reblogs',
            'hive_mentions',
            'hive_post_tags',
            'hive_replies',
            'hive_votes',
            'hive_post_data',
            'hive_roles',
            'hive_subscriptions',
            'follows',
            'muted',
            'blacklisted',
            'follow_muted',
            'follow_blacklisted',
            'hive_posts',
            'hive_communities',
            'hive_accounts',
            'hive_permlink_data',
            'hive_category_data',
            'hive_tag_data',
            # Staging/internal tables
            '_batch_queue',
            '_batch_post_results',
            '_batch_deleted_posts',
            '_deferred_payouts',
            '_reputation_rescore_pending',
            '_ops_staging',
            '_comment_staging',
            '_post_results',
            '_deleted_posts',
            '_vote_folded',
            '_reblog_ops',
            '_reblog_final',
            '_follow_notification_events',
            '_batch_mute_changes',
        ]

        self._db.query_no_return("START TRANSACTION")

        for table in data_tables:
            self._db.query_no_return(f"TRUNCATE {SCHEMA_NAME}.{table} CASCADE")

        # Reset hive_state to initial values
        self._db.query_no_return(f"TRUNCATE {SCHEMA_NAME}.hive_state")

        self._db.query_no_return("COMMIT")

        # Reset the HAF context to block 0
        from hive.indexer.hive_db.haf_functions import prepare_app_context

        self._db.query_no_return(f"SELECT hive.app_remove_context('{SCHEMA_NAME}')")
        prepare_app_context(self._db, self._massive_batch_blocks)

        # Re-insert seed data
        from hive.db.schema import insert_seed_data

        insert_seed_data(self._db)

        log.info(
            "Data recovery complete. All tables truncated, context reset to block 0, "
            "seed data re-inserted. Sync will restart from the beginning."
        )

    def _wait_for_massive_consume(self) -> None:
        """Wait for the batch the massive sync thread runs; pipelined, for its Stage A only (see _drain_massive_pipeline)."""
        if self._massive_consume_blocks_futures is None:
            return

        self._massive_consume_blocks_futures.result()
        self._massive_consume_blocks_futures = None

        if Blocks.is_pipelined():
            return  # the batch's Stage B deletes its row when it has committed
        # Batch completed successfully — remove crash recovery marker
        self._db.query_no_return("START TRANSACTION")
        self._db.query_no_return(f"DELETE FROM {SCHEMA_NAME}._batch_queue")
        self._db.query_no_return("COMMIT")

    def _drain_massive_pipeline(self) -> bool:
        """Wait for pipelined massive sync's running Stage B; False when it failed.

        On failure its batch stays in _batch_queue for the replay, and as the Stage B
        thread flagged the exception, the next _break_requested stops the sync.
        """
        try:
            Blocks.wait_for_stage_b()
        except Exception as exc:
            log.warning("Exception from Stage B of massive sync — deferring to shutdown handler")
            self._record_massive_sync_error(exc)
            return False
        return True

    def _record_massive_sync_error(self, exc: Exception) -> None:
        """Keep the first exception a massive sync thread raised, as the reason the sync stops."""
        if self._massive_sync_error is None:
            self._massive_sync_error = exc

    def _raise_massive_sync_error(self) -> None:
        """Raise MassiveSyncFailed when the sync stopped because a massive sync thread raised."""
        error = self._massive_sync_error
        if error is not None:
            raise MassiveSyncFailed(
                f"massive sync stopped because its worker thread raised {type(error).__name__}: {error}"
            ) from error

    def _break_requested(self, last_imported_block, active_connections_before) -> bool:
        if not can_continue_thread():
            self._db.query_no_return("ROLLBACK")
            self._wait_for_massive_consume()
            self._drain_massive_pipeline()
            restore_default_signal_handlers()
            self._on_stop_synchronization(
                active_connections_before,
                sigint_during_massive=DbState.is_massive_sync(),
            )
            return True

        if self._last_block_to_process and (last_imported_block >= self._last_block_to_process):
            self._db.query_no_return("ROLLBACK")
            self._wait_for_massive_consume()
            if not self._drain_massive_pipeline():
                restore_default_signal_handlers()
                self._on_stop_synchronization(active_connections_before, sigint_during_massive=True)
                return True
            DbState.ensure_indexes_are_enabled(defer_to_finalization=True)
            DbState.ensure_finalize_massive_sync(last_imported_block, Blocks.last_completed())
            # No live sync follows to run a rescore finalization left to it, or the hive_votes vacuum.
            DbState.vacuum_ordered_hive_votes()
            DbState.finish_pending_reputation_rescore()
            log.info(f"REACHED test_max_block of {self._last_block_to_process}")
            self._on_stop_synchronization(active_connections_before)
            return True

        return False

    def _query_for_app_next_block(self) -> tuple[int | None, int | None]:
        limit = "NULL"
        batch = "NULL"
        if self._last_block_to_process:
            limit = self._last_block_to_process

        if self._max_batch:
            batch = self._max_batch

        # _wait => FALSE: an empty iteration returns at once instead of waiting
        # inside the database for the next block; _idle_until_new_block waits on
        # this side, with the backend idle and no transaction open (haf#341).
        result = self._db.query_one(
            f"CALL hive.app_next_iteration( _contexts => ARRAY['{SCHEMA_NAME}' ]::hive.contexts_group, _blocks_range => (0,0), _limit => {limit}, _override_max_batch => {batch}, _wait => FALSE )"
        )

        self._db._trx_active = True
        (lbound, ubound) = None, None
        if result is None:
            return lbound, ubound

        try:
            blocks_range = ast.literal_eval(result)
        except SyntaxError:  # SqlAlchemy return (,) when OUT _blocks_range == NULL
            return lbound, ubound

        (lbound, ubound) = blocks_range
        log.info(f"Next block range from hive.app_next_iteration is: <{lbound}:{ubound}>")

        return lbound, ubound

    IDLE_POLL_SECONDS = 0.5  # while HAF is not ready / massive sync starves
    LIVE_SAFETY_WAIT_SECONDS = 15.0  # live: NOTIFY wakes us; this is the fallback

    def _idle_until_new_block(self, application_stage) -> None:
        """Wait for the next block after an empty iteration (haf#341).

        Nothing is done in the database while waiting: the empty iteration's
        transaction is rolled back (it only carried the heartbeat and no
        position change), and in live sync the connection idles on the socket
        until HAF's NOTIFY for a new block. Outside live sync (waiting for HAF,
        or massive sync momentarily ahead of the irreversible head) a short
        sleep is used instead - those states do not notify.
        """
        if self._db.is_trx_active():
            self._db.query_no_return("ROLLBACK")
        if application_stage == 'live':
            self._db.listen_for_blocks()
            self._db.wait_for_block_notification(self.LIVE_SAFETY_WAIT_SECONDS)
        else:
            time.sleep(self.IDLE_POLL_SECONDS)

    HAF_INDEX_RESTORE_POLL_SECONDS = 10.0

    def _is_haf_ready(self) -> bool:
        """hive.is_instance_ready(), asked until it first holds: HAF does not drop its indexes again."""
        if not self._haf_ready:
            self._haf_ready = bool(self._db.query_one("SELECT hive.is_instance_ready()"))
        return self._haf_ready

    def _wait_while_haf_restores_indexes(self) -> bool:
        """Hold off live block processing while HAF restores its core indexes; True when it waited.

        hived sets its sync state to LIVE before it rebuilds the indexes it
        dropped or deferred for its massive sync, which takes hours on mainnet.
        A context opted in to early block processing gets blocks during that
        restore, and app_next_iteration then picks the stage from the distance
        to the irreversible head, so hivemind, caught up with the replay, sees
        `live`. Finalization runs then, beside the restore, since it reads no
        HAF table but hafd.blocks by its primary key (#391's audit); live block
        processing waits: the range is rolled back and re-taken once
        hive.is_instance_ready() holds. Never true unless the context opted in:
        otherwise HAF delivers no block before the instance is ready, and
        finalization runs after HAF's restore, as before.
        """
        if self._is_haf_ready():
            return False
        self._db.query_no_return("ROLLBACK")
        time.sleep(self.HAF_INDEX_RESTORE_POLL_SECONDS)
        return True

    def _process_live_blocks(self, lbound, ubound, active_connections_before) -> None:
        log.info(f"[SINGLE] Attempting to process blocks in range: <{lbound}:{ubound}>")

        if not DbLiveContextHolder.is_live_context():
            DbLiveContextHolder.set_live_context(True)
            Blocks.close_own_db_access()
            self._terminate_stale_connections()
            # Wait for pg_stat_activity to reflect closed connections before
            # establishing baseline (see hivemind issues #207 and #343)
            active_connections_before = self._wait_for_stable_connections()
            Blocks.setup_own_db_access(shared_db_adapter=self._db)

        Blocks.process_live_block_sql(lbound, ubound)
        active_connections_after_live = self._get_active_db_connections()
        self._assert_connections_closed(active_connections_before, active_connections_after_live)

    def _process_massive_blocks(self, lbound: int, ubound: int, application_stage: str) -> None:
        if DbLiveContextHolder.is_live_context() or DbLiveContextHolder.is_live_context() is None:
            DbLiveContextHolder.set_live_context(False)
            Blocks.setup_own_db_access(shared_db_adapter=self._db)

        if self._ops_prefetch is None:
            join_operation_stage(self._db, lbound)
            self._ops_prefetch = OpsPrefetch(
                self._db.clone("OpsPrefetch"), self._conf.get("massive_sync_prefetch_work_mem")
            )
        Blocks.set_stage_b_handoff(self._db, Blocks.is_pipelined())

        # _batch_queue is already populated (committed atomically with the
        # context advancement in the main loop, before we reach here). The
        # prefetch of the next range writes no marker: that range enters
        # _batch_queue only when app_next_iteration hands it out.

        # SQL path: no data fetching needed, SQL functions read directly from operations_view
        self._massive_consume_blocks_futures = self._massive_consume_blocks_thread_pool.submit(
            self._consume_massive_blocks_sql, lbound, ubound, self._expected_next_range(ubound, application_stage)
        )

    def _expected_next_range(self, ubound: int, application_stage: str) -> tuple[int, int] | None:
        """The range app_next_iteration is expected to hand out after `ubound`, as far as the sync may go.

        HAF may hand out a shorter one (a stage change, the irreversible head);
        OpsPrefetch.take then serves it from the prefetched rows still.
        """
        last = ubound + (self._max_batch or stage_batch_blocks(application_stage, self._massive_batch_blocks))
        if self._last_block_to_process:
            last = min(last, self._last_block_to_process)
        if last <= ubound:
            return None
        return ubound + 1, last

    def _close_ops_prefetch(self) -> None:
        if self._ops_prefetch is not None:
            self._ops_prefetch.close()
            self._ops_prefetch = None

    def _on_stop_synchronization(self, active_connections_before, sigint_during_massive=False) -> None:
        # Restore WAL safety settings (fsync, full_page_writes) that were disabled
        # via ALTER SYSTEM during massive sync. These persist in postgresql.auto.conf
        # and survive PostgreSQL restarts, so they must always be restored on shutdown.
        DbState.restore_wal_safety_after_massive_sync()
        DbState.ensure_on_synchronous_commit()

        if sigint_during_massive:
            # During massive sync, skip expensive index/FK rebuild — the _batch_queue
            # table ensures crash recovery will replay the interrupted batch on restart,
            # and massive sync will continue without indexes anyway.
            if self._massive_sync_error is not None:
                log.error(
                    "Massive sync thread raised %s: %s — relying on batch queue for crash recovery, "
                    "skipping index/FK rebuild",
                    type(self._massive_sync_error).__name__,
                    self._massive_sync_error,
                )
            else:
                log.info(
                    "SIGINT during massive sync — relying on batch queue for crash recovery, skipping index/FK rebuild"
                )
        else:
            # Leave the database with its indexes and foreign keys, as the API and
            # live sync need them (and with any table an older hivemind left
            # UNLOGGED converted, which crash recovery would truncate).
            DbState.ensure_indexes_are_enabled()
            DbState.ensure_fk_are_enabled()

        DbState.close_admin_db()
        self.print_summary()

    def _check_log_explain_queries(self) -> None:
        if self._conf.get("log_explain_queries"):
            is_superuser = self._db.query_one("SELECT is_superuser()")
            assert is_superuser, (
                'The parameter --log_explain_queries=true can be used only when connect to the database with SUPERUSER privileges'
            )

    @staticmethod
    def _show_info(database: Db) -> None:
        from hive.utils.misc import BlocksInfo, PatchLevelInfo, show_app_version

        blocks_info = BlocksInfo(
            last=Blocks.head_num(),
            last_imported=Blocks.last_imported(),
            last_completed=Blocks.last_completed(),
        )

        sql = f"SELECT * FROM {SCHEMA_NAME}.hive_db_patch_level ORDER BY level DESC LIMIT 1"
        patch_level_info = PatchLevelInfo(**database.query_row(sql)._mapping)

        show_app_version(log, blocks_info, patch_level_info)

    def print_summary(self) -> None:
        import json as json_module

        if SyncHiveDb.time_start is None:
            return

        stop = OPSM.stop(SyncHiveDb.time_start)
        log.info("=== TOTAL STATS ===")
        wtm = WSM.log_global("Total waiting times")
        ftm = FSM.log_global("Total flush times")
        otm = OPSM.log_global("All operations present in the processed blocks")
        ttm = ftm + otm + wtm
        log.info("Elapsed time: %.4fs. Calculated elapsed time: %.4fs. Difference: %.4fs", stop, ttm, stop - ttm)

        if self.rate:
            log.info(
                "Highest block processing rate: %.4f bps. %d:%d",
                self.rate['max'],
                self.rate['max_from'],
                self.rate['max_to'],
            )
            log.info(
                "Lowest block processing rate: %.4f bps. %d:%d",
                self.rate['min'],
                self.rate['min_from'],
                self.rate['min_to'],
            )
        log.info("=== TOTAL STATS ===")

        log.info("=== SYNC_TIMING_JSON ===")
        log.info(
            json_module.dumps(
                {
                    "elapsed_s": round(stop, 3),
                    "waiting_s": round(wtm, 3),
                    "flushing_s": round(ftm, 3),
                    "ops_s": round(otm, 3),
                }
            )
        )
        log.info("=== SYNC_TIMING_JSON ===")

        self.rate = {}

    def _consume_massive_blocks_sql(self, lbound: int, ubound: int, next_range: tuple[int, int] | None) -> int:
        """Consume a block range using pure SQL processing (no Python dispatch loop)."""
        from hive.utils.stats import minmax

        num_blocks = ubound - lbound + 1
        is_debug = log.isEnabledFor(10)

        self.rate = minmax(self.rate, 0, 1.0, 0)

        try:
            Blocks.set_end_of_sync_lib()
            timer = Timer(num_blocks, entity='block', laps=['rps', 'wps'])

            time_before = perf()
            timer.batch_start()

            block_start = perf()
            if Blocks.is_pipelined():
                Blocks.process_multi_sql_pipelined(lbound, ubound, self._ops_prefetch, next_range)
            else:
                Blocks.process_multi_sql(lbound, ubound, self._ops_prefetch, next_range)
            block_end = perf()

            timer.batch_lap()
            timer.batch_finish(num_blocks)
            time_current = perf()

            prefix = f"[MASSIVE-SQL] Got block {ubound}"

            log.info(timer.batch_status(prefix))
            self.rate = minmax(self.rate, num_blocks, time_current - time_before, lbound)

            if block_end - block_start > 1.0 or is_debug:
                otm = OPSM.log_current("Operations present in the processed blocks")
                ftm = FSM.log_current("Flushing times")
                wtm = WSM.log_current("Waiting times")
                log.info(f"Calculated time: {otm + ftm + wtm:.4f} s.")

            OPSM.next_blocks()
            FSM.next_blocks()
            WSM.next_blocks()

            PC.broadcast(BroadcastObject('sync_current_block', ubound + 1, 'blocks'))
        except Exception:
            log.exception("Exception caught during SQL processing of blocks...")
            set_exception_thrown()
            raise

        return 1

    def _query_hivemind_connections(self, exclude_pid=None) -> list:
        """Return the application_name of every hivemind_* backend, from a fresh read.

        pg_stat_activity is served from a per-transaction cache: the first read
        inside a transaction is frozen until COMMIT/ROLLBACK.  Live mode keeps
        the app_next_iteration transaction open across the massive->live
        handoff (#336), so without clearing the snapshot every poll in the
        stale-connection sweep and the baseline capture would return the same
        stale rows -- a worker backend still tearing down a millisecond after
        close() would be frozen into the baseline and then "vanish" (#343).
        A separate statement on purpose: bundling pg_stat_clear_snapshot()
        into the SELECT gives no evaluation-order guarantee.
        The visibility watch's connections are left out
        (_visibility_watch_filter).
        """
        self._db.query_no_return("SELECT pg_stat_clear_snapshot()")
        sql = (
            "SELECT application_name FROM pg_stat_activity "
            "WHERE datname = current_database() AND application_name LIKE 'hivemind_%'"
        )
        if exclude_pid is not None:
            sql += f" AND pid != {exclude_pid}"
        names: list[str] = self._db.query_col(sql + self._visibility_watch_filter())
        return names

    @staticmethod
    def _visibility_watch_filter() -> str:
        """A condition leaving out the visibility watch's connections, once this process started the watch.

        The watch vacuums beside live blocks on connections it opens and closes on
        its own schedule, so they are neither a block's leak nor a leftover of an
        earlier process; before it starts, a connection of that name is one.
        """
        names = DbState.visibility_watch_connections()
        if not names:
            return ""
        return " AND application_name NOT IN (" + ", ".join(f"'{name}'" for name in names) + ")"

    def _get_active_db_connections(self) -> list[str]:
        return self._query_hivemind_connections()

    def _terminate_stale_connections(self) -> None:
        """Terminate lingering hivemind connections from previous crashed instances.

        When hivemind crashes, its PostgreSQL connections remain in pg_stat_activity
        until TCP keepalive timeout (~2h). These zombies cause the connection
        assertion to fail when compared against the post-processing snapshot.
        """
        our_pid = self._db.query_one("SELECT pg_backend_pid();")
        # Fresh read, so backends that already disconnected are not "terminated"
        # (see _query_hivemind_connections).
        self._db.query_no_return("SELECT pg_stat_clear_snapshot()")
        terminated = self._db.query_all(
            f"SELECT pg_terminate_backend(pid), application_name "
            f"FROM pg_stat_activity "
            f"WHERE datname = current_database() AND application_name LIKE 'hivemind_%%' "
            f"AND pid != {our_pid}{self._visibility_watch_filter()};"
        )
        if terminated:
            log.info(f"Terminated {len(terminated)} stale hivemind connection(s): {[t[1] for t in terminated]}")
            # Wait for terminated backends to fully disappear from pg_stat_activity
            for _ in range(50):
                time.sleep(0.1)
                remaining = self._query_hivemind_connections(exclude_pid=our_pid)
                if not remaining:
                    break
            if remaining:
                log.warning(f"Connections still present after termination: {remaining}")

    @staticmethod
    def _assert_connections_closed(connections_before: Iterable, connections_after: Iterable) -> None:
        """Fail if block processing left behind a connection that was not in the baseline.

        Only *new* names are a leak.  A name that was in the baseline and is
        gone afterwards is not: a backend that finished tearing down during the
        block, or an orderly full disconnect at shutdown, must not abort the
        process (#343).
        """
        leaked = set(connections_after) - set(connections_before)
        assert not leaked, (
            f'Db connections opened during '
            f'{"LIVE" if DbLiveContextHolder.is_live_context() else "MASSIVE"} sync were not closed!\n'
            f'leaked: {sorted(leaked)}\n'
            f'before: {connections_before}\n'
            f'after: {connections_after}'
        )

    def _wait_for_stable_connections(self, timeout_seconds: float = 1.0) -> list:
        """Poll pg_stat_activity until connection state stabilizes.

        After closing connections, pg_stat_activity may briefly show stale entries.
        Waits until two consecutive reads agree, then returns the stable snapshot.
        """
        previous = self._get_active_db_connections()
        interval = 0.1
        elapsed = 0.0

        while elapsed < timeout_seconds:
            time.sleep(interval)
            elapsed += interval
            current = self._get_active_db_connections()
            if set(current) == set(previous):
                return current
            log.info(f'Waiting for pg_stat_activity to stabilize (elapsed: {elapsed:.1f}s): {current}')
            previous = current

        log.warning(f'pg_stat_activity did not stabilize within {timeout_seconds}s, using last snapshot: {previous}')
        return previous
