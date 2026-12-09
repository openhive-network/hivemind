import logging

from hive.conf import (
    APP_NAME,
    MASSIVE_SYNC_BATCH_BLOCKS,
    MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS,
    REPTRACKER_SCHEMA_NAME,
    SCHEMA_NAME,
)
from hive.db.adapter import Db

log = logging.getLogger(__name__)

# MASSIVE_WITH_INDEXES runs within MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS of the
# head, where a smaller batch keeps sync responsive.
_MASSIVE_WITH_INDEXES_BATCH_BLOCKS = 1000
# The distance from the head below which HAF hands out the live stage.
_LIVE_DISTANCE_BLOCKS = 101


def _synchronization_stages(massive_batch_blocks: int, initial_sync: bool = False) -> str:
    # An initial sync stays in MASSIVE_WITHOUT_INDEXES up to the head: its finalization
    # rebuilds every index whatever the distance, so MASSIVE_WITH_INDEXES would only
    # process the last blocks slower. A catch-up drops and rebuilds the indexes only
    # beyond MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS, where that pays.
    # Existing contexts get the default stages via the UPDATE in
    # upgrade/upgrade_runtime_migration.sql — keep the two in sync.
    if initial_sync:
        return f"""ARRAY[
          hive.stage( 'MASSIVE_WITHOUT_INDEXES', {_LIVE_DISTANCE_BLOCKS}, {int(massive_batch_blocks)}, '20 seconds' )
        , hive.live_stage()
    ]::hive.application_stages"""
    return f"""ARRAY[
          hive.stage( 'MASSIVE_WITHOUT_INDEXES', {MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS}, {int(massive_batch_blocks)}, '20 seconds' )
        , hive.stage( 'MASSIVE_WITH_INDEXES', {_LIVE_DISTANCE_BLOCKS}, {_MASSIVE_WITH_INDEXES_BATCH_BLOCKS}, '20 seconds' )
        , hive.live_stage()
    ]::hive.application_stages"""


def stage_batch_blocks(stage: str, massive_batch_blocks: int) -> int:
    """The blocks HAF hands one batch of a massive stage of the context, set up with `massive_batch_blocks`."""
    if stage == 'MASSIVE_WITHOUT_INDEXES':
        return int(massive_batch_blocks)
    return _MASSIVE_WITH_INDEXES_BATCH_BLOCKS


def blocks_behind_head(db: Db, block_num: int) -> int:
    """Blocks from `block_num`, included, to the head HAF measures the context's stage against.

    That head is the estimated chain head while hived replays and the irreversible head once it is
    live: the greater of the two, so a sync never takes itself for nearer the head than its stage says.
    """
    head = db.query_one("SELECT GREATEST(hive.app_get_irreversible_block(), hive.get_estimated_hive_head_block())")
    return max(0, int(head or 0) - block_num + 1)


def prepare_app_context(db: Db, massive_batch_blocks: int = MASSIVE_SYNC_BATCH_BLOCKS) -> None:
    log.info(f"Looking for '{SCHEMA_NAME}' and '{REPTRACKER_SCHEMA_NAME}' contexts.")
    ctx_present = db.query_one(f"SELECT hive.app_context_exists('{SCHEMA_NAME}') as ctx_present;")
    if not ctx_present:
        # A new context starts at block 0: the sync it serves is an initial one.
        synchronization_stages = _synchronization_stages(massive_batch_blocks, initial_sync=True)
        log.info(f"No application context present. Attempting to create a '{SCHEMA_NAME}' context...")
        db.query_no_return(
            f"SELECT hive.app_create_context('{SCHEMA_NAME}', '{SCHEMA_NAME}', _is_forking => FALSE, _stages => {synchronization_stages} );"
        )  # is-forking=FALSE, only process irreversible blocks
        log.info("Application context creation done.")
    else:
        log.info("Found existing context, set to non-forking.")
        db.query_no_return(
            f"SELECT hive.app_context_set_non_forking('{SCHEMA_NAME}');"
        )  # if existing context, make it non-forking
        is_forking = db.query_one(f"SELECT hive.app_is_forking('{SCHEMA_NAME}') as is_forking;")
        log.info(f"is_forking={is_forking}")

    _enable_early_block_processing(db)

    # Registration in the HAF application registry (register_application) is
    # done by setup_runtime_code, after the runtime SQL it depends on exists.


def set_synchronization_stages(db: Db, massive_batch_blocks: int, initial_sync: bool) -> bool:
    """Give the context the stages of an initial sync or of a catch-up, MASSIVE_WITHOUT_INDEXES batches of `massive_batch_blocks` blocks.

    An initial sync (no massive sync completed yet) gets MASSIVE_WITHOUT_INDEXES up
    to the head, then live; any other sync also MASSIVE_WITH_INDEXES within
    MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS of the head. Rewrites the context's
    stages only when they differ, and returns whether it did. Runs in the caller's
    transaction, if one is open. The batch in flight keeps the range HAF already
    gave it; the next stage analysis uses the new stages.
    """
    stages = _synchronization_stages(massive_batch_blocks, initial_sync)
    changed = bool(
        db.query_one(
            f"""
            WITH updated AS (
                UPDATE hafd.contexts SET stages = {stages}
                WHERE name = '{SCHEMA_NAME}' AND stages IS DISTINCT FROM {stages}
                RETURNING 1
            )
            SELECT EXISTS(SELECT 1 FROM updated)
            """
        )
    )
    verb = "now take" if changed else "take"
    if initial_sync:
        path = (
            "initial sync (no massive sync completed yet): MASSIVE_WITHOUT_INDEXES up to the head, then live;"
            " no MASSIVE_WITH_INDEXES, finalization builds every index"
        )
    else:
        path = (
            f"catch-up: MASSIVE_WITHOUT_INDEXES beyond {MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS} blocks from the head,"
            f" MASSIVE_WITH_INDEXES ({_MASSIVE_WITH_INDEXES_BATCH_BLOCKS}-block batches) within it, then live"
        )
    log.info(
        f"'{SCHEMA_NAME}' context stages {verb}: {path}; MASSIVE_WITHOUT_INDEXES batches of {massive_batch_blocks} blocks"
    )
    return changed


def _enable_early_block_processing(db: Db) -> None:
    """Let HAF deliver blocks to hivemind while hived still replays (haf#379).

    With hived's psql-massive-index-policy = keep-monotonic, the block-number
    and operation-id indexes stay during the replay, and an opted-in context
    starts its massive sync before hive.is_instance_ready(). Hivemind's block
    processing reads hafd only by block range (operations_view, blocks_view)
    and looks accounts up by name, so it needs no index HAF defers. It cannot
    leave massive sync early either: the stage comes from hive.app_next_iteration,
    which measures the distance to the estimated chain head while hived replays.
    """
    available = db.query_one(
        "SELECT to_regprocedure('hive.app_context_set_early_block_processing(hive.contexts_group, boolean)') IS NOT NULL"
    )
    if not available:
        log.warning("HAF has no early block processing (hive.app_context_set_early_block_processing); not opting in")
        return
    db.query_no_return(
        f"SELECT hive.app_context_set_early_block_processing(ARRAY['{SCHEMA_NAME}']::hive.contexts_group);"
    )
    log.info(f"'{SCHEMA_NAME}' context processes blocks while hived replays (early block processing)")


def register_application(db: Db) -> None:
    """Register hivemind in the HAF application registry (haf#341).

    Hivemind drives its own loop (no process procedure), so the registration
    exists for other applications: hivesense and proxy-whitelist declare a
    dependency on it, and HAF then withholds from them every block hivemind has
    not committed yet. It is registered under APP_NAME, the name it locks as,
    because HAF's lock helpers find the registry row by the lock name.

    That gating normally reads a dependency's hafd.contexts.current_block_num,
    which is right for loops that commit the position together with the block's
    work - hivemind's live sync does (#336). Massive sync however commits the
    position (and the _batch_queue crash-recovery marker) BEFORE the batch is
    flushed on the massive connection, so the committed data trails the position
    by the in-flight batch: completed_block_num() reports the position minus
    that batch, and is registered as the completed-block function.
    """
    db.query_no_return(
        f"""CREATE OR REPLACE FUNCTION {SCHEMA_NAME}.completed_block_num()
            RETURNS INTEGER
            LANGUAGE sql
            STABLE
            AS $$
                SELECT LEAST(
                    hive.app_get_current_block_num('{SCHEMA_NAME}'),
                    COALESCE((SELECT MIN(first_block) - 1 FROM {SCHEMA_NAME}._batch_queue), 2147483647)
                )
            $$;"""
    )
    # By name, not signature: hive.app_register gained arguments with defaults (hive/haf#454).
    registry_available = db.query_one(
        "SELECT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
        " WHERE n.nspname = 'hive' AND p.proname = 'app_register')"
    )
    if not registry_available:
        log.warning("HAF application registry not available (hive.app_register); skipping hivemind registration")
        return
    _refuse_registration_under_another_name(db)
    db.query_no_return(
        f"SELECT hive.app_register('{APP_NAME}', ARRAY['{SCHEMA_NAME}']::hive.contexts_group, NULL, '{SCHEMA_NAME}.completed_block_num');"
    )
    log.info(
        f"Registered '{APP_NAME}' in the HAF application registry (self-driven, completed block via {SCHEMA_NAME}.completed_block_num)"
    )


def _refuse_registration_under_another_name(db: Db) -> None:
    """Fail when the context is registered under a name other than APP_NAME.

    Such a row is a registration by an older hivemind (as 'hivemind_app').
    hive.app_register would see the context as embedded in that application,
    NOTICE and return, so the lock name would never find a row. It is not
    migrated in place: hivemind is replayed from scratch.
    """
    other = db.query_one(
        f"SELECT name FROM hafd.applications WHERE name != '{APP_NAME}' AND contexts @> ARRAY['{SCHEMA_NAME}'] LIMIT 1"
    )
    if other is not None:
        raise RuntimeError(
            f"Context '{SCHEMA_NAME}' is registered in the HAF application registry as '{other}', not '{APP_NAME}'. "
            f"Replay hivemind from scratch, or run SELECT hive.app_unregister('{other}'); and reinstall."
        )
