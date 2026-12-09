"""Conf handles reading run-time config and app-level settings."""

import argparse
import logging
import re
from typing import Any, Final

import configargparse

from hive.db.adapter import Db
from hive.utils.normalize import int_log_level, strtobool

log = logging.getLogger(__name__)

SCHEMA_NAME: Final[str] = 'hivemind_app'
REPTRACKER_SCHEMA_NAME = 'reptracker_app'
SWAGGER_URL = '{hivemind-host}'
SCHEMA_OWNER_NAME: Final[str] = 'hivemind'
# The name hivemind locks as and registers under in the HAF application registry;
# HAF's lock helpers find the registry row by the lock name.
APP_NAME: Final[str] = 'hivemind'
ONE_WEEK_IN_BLOCKS = 7 * 24 * 1200

# Distance behind head at which a catch-up enters MASSIVE_WITHOUT_INDEXES (drop
# indexes for the catch-up; also gates the full-recompute finalization path).
# An initial sync (no massive sync completed yet) stays in MASSIVE_WITHOUT_INDEXES up
# to the head instead: it rebuilds every index in finalization whatever the distance.
# Empirical basis (hbt5, 2026-08, measurements in hivemind#339): the machinery's
# fixed overhead was ~12,100s (index rebuild 3,692s; UNLOGGED round-trip 6,566s,
# since removed, and BM25 rebuild ~1,860s, since gated to initial sync only), while the
# per-block saving is ~4.5ms (sustained 137 bps with indexes vs ~355 bps
# without), putting break-even at ~2.3-2.7M blocks (~3 months behind). Real
# whole-stack outages are bound by hived's p2p delivery (~47 bps) anyway, so
# the threshold errs low only for hivemind-only resyncs. If this number looks
# wrong in the future, re-measure those rates before retuning.
# Keep in sync with the context stages in hive/indexer/hive_db/haf_functions.py and
# their update in hive/db/sql_scripts/upgrade/upgrade_runtime_migration.sql.
MASSIVE_WITHOUT_INDEXES_THRESHOLD_BLOCKS = 2_000_000

# Default block limit of a MASSIVE_WITHOUT_INDEXES batch (--massive-sync-batch-blocks).
# Each batch pays a fixed cost regardless of its size; see
# docs/measurements/massive-sync-batch-size/README.md for the measurements behind it.
# Keep in sync with the context-stages update in
# hive/db/sql_scripts/upgrade/upgrade_runtime_migration.sql.
MASSIVE_SYNC_BATCH_BLOCKS = 10_000

# A MASSIVE_WITH_INDEXES catch-up drops the foreign keys only when at least this many
# blocks behind HAF's head (default of --catch-up-fk-drop-blocks). Dropping and
# re-adding them takes table locks on hive_posts and hive_votes that queue behind
# every reader of those tables (other HAF apps, the post-sync vacuums), up to 10
# minutes on mainnet, while a short backlog processes in seconds with the FKs in
# place (massive_sync.sql then inserts a batch's posts in one partition).
CATCH_UP_FK_DROP_BLOCKS = 50_000

# hive_posts' VACUUM FULL after an initial sync's recompute removes no row version a
# snapshot older than the recompute's writes can still see, and another HAF app's
# transaction (HAF's own index builds) may hold one for hours. Once live, the
# compaction waits for such snapshots to end (at most --compaction-horizon-wait
# seconds when given; 0 decides at once), checking every this many seconds.
HIVE_POSTS_COMPACTION_HORIZON_POLL_SECONDS = 15


def _sanitized_conf(parser):
    """Formats parser config, redacting database url password."""
    out = parser.format_values()
    return re.sub(r'(?<=:)\w+(?=@)', '<redacted>', out)


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f'expected an integer >= 1, got {value}')
    return number


def _non_negative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError(f'expected an integer >= 0, got {value}')
    return number


def _memory_size(value: str) -> str:
    size = value.strip()
    if size != '0' and not re.fullmatch(r'[1-9][0-9]*(kB|MB|GB|TB)', size):
        raise argparse.ArgumentTypeError(f'expected 0 or a whole number with a unit of kB, MB, GB or TB, got {value}')
    return size


class Conf:
    """Manages sync configuration via args, ENVs, and hive.conf."""

    def __init__(self) -> None:
        self._args: Any = None
        self._env: Any = None
        self._db: Db | None = None
        self.arguments: Any = None

    def init_argparse(self, strict: bool = True, **kwargs: Any) -> None:
        """Read hive config (CLI arg > ENV var > config)"""

        # pylint: disable=line-too-long
        parser = configargparse.get_arg_parser(default_config_files=['./hive.conf'], **kwargs)
        add = parser.add

        # runmodes: sync, status
        add('mode', nargs='*', default=['sync'])

        # common
        add('--database-url', env_var='DATABASE_URL', required=False, help='database connection url', default='')

        # server
        add('--http-server-port', type=int, env_var='HTTP_SERVER_PORT', default=8080)
        add(
            '--prometheus-port',
            type=int,
            env_var='PROMETHEUS_PORT',
            required=False,
            help='if specified, runs prometheus deamon on specified port, which provide statistic and performance data',
        )

        # sync
        add('--max-workers', type=int, env_var='MAX_WORKERS', help='max workers for batch requests', default=6)
        add('--max-batch', type=int, env_var='MAX_BATCH', help='max chunk size for batch requests', default=None)
        add(
            '--massive-vote-workers',
            type=_positive_int,
            env_var='MASSIVE_VOTE_WORKERS',
            help='connections that resolve a batch\'s voted posts and upsert its votes into hive_votes '
            'concurrently during massive sync, each on its own share (1 = a single connection, as in live sync)',
            default=4,
        )
        add(
            '--massive-post-workers',
            type=_positive_int,
            env_var='MASSIVE_POST_WORKERS',
            help='connections that write a batch\'s posts into hive_posts concurrently during massive sync, '
            'each on its own share of the posts, after one connection has reserved their ids and resolved '
            'their parents (1 = the whole posts phase on one connection in one transaction, as in live sync)',
            default=4,
        )
        add(
            '--massive-payout-workers',
            type=_positive_int,
            env_var='MASSIVE_PAYOUT_WORKERS',
            help='connections that apply a batch\'s payouts to hive_posts concurrently during massive sync, '
            'each on its own share of the posts (1 = a single connection, as in live sync)',
            default=4,
        )
        add(
            '--massive-sync-batch-blocks',
            type=_positive_int,
            env_var='MASSIVE_SYNC_BATCH_BLOCKS',
            help='blocks HAF hands one batch of the MASSIVE_WITHOUT_INDEXES stage; applied to the context '
            'when sync starts (MASSIVE_WITH_INDEXES, near the head, keeps 1000)',
            default=MASSIVE_SYNC_BATCH_BLOCKS,
        )
        add(
            '--catch-up-fk-drop-blocks',
            type=_non_negative_int,
            env_var='CATCH_UP_FK_DROP_BLOCKS',
            help='a MASSIVE_WITH_INDEXES catch-up drops the foreign keys for its batches only when at least this many '
            'blocks behind HAF\'s head; a shorter backlog is processed with them in place (0 = always drop them)',
            default=CATCH_UP_FK_DROP_BLOCKS,
        )
        add(
            '--massive-sync-pipelined',
            type=strtobool,
            env_var='MASSIVE_SYNC_PIPELINED',
            help='during massive sync, run the votes, payouts, follows, post data flush and notifications of a '
            'batch (Stage B) beside the load, accounts, posts and community phases of the next one (Stage A); '
            'on by default, --massive-sync-pipelined=false runs each batch\'s phases one after the other',
            default=True,
        )
        add(
            '--vacuum-workers',
            type=_positive_int,
            env_var='VACUUM_WORKERS',
            help='vacuums of hivemind tables run at most this many at a time, each on a connection of its own',
            default=4,
        )
        add(
            '--finalization-workers',
            type=_positive_int,
            env_var='FINALIZATION_WORKERS',
            help='after an initial massive sync, the connections that recompute the posts\' vote aggregates and '
            'children counts, each on its own range of posts',
            default=4,
        )
        add(
            '--compaction-horizon-wait',
            type=_non_negative_int,
            env_var='COMPACTION_HORIZON_WAIT',
            help='after an initial massive sync, once live, the seconds hive_posts\' compaction (VACUUM FULL) waits '
            'for the snapshots older than the recompute\'s writes, which keep the row versions it replaced, to end; '
            'when one is still open then, the compaction is left owed to the next start (default: no limit; '
            '0 = decide at once)',
            default=None,
        )
        add(
            '--post-live-compaction',
            type=strtobool,
            env_var='POST_LIVE_COMPACTION',
            help='after an initial massive sync, once live, compact hive_posts (VACUUM FULL, which locks it out of '
            'live blocks and API reads for minutes) when no older snapshot keeps the row versions the recompute '
            'replaced; on by default, --post-live-compaction=false leaves it owed to a later start with it on',
            default=True,
        )
        add(
            '--votes-order-maintenance-work-mem',
            type=_memory_size,
            env_var='VOTES_ORDER_MAINTENANCE_WORK_MEM',
            help='when an initial sync orders hive_votes by post, its session raises the database server\'s '
            'maintenance_work_mem to at least this, at most to an eighth of the server\'s shared_buffers, and '
            'max_parallel_maintenance_workers to at most half its max_parallel_workers; a higher server value stays '
            '(0 = keep both server values)',
            default='1GB',
        )
        add(
            '--massive-sync-prefetch-work-mem',
            type=_memory_size,
            env_var='MASSIVE_SYNC_PREFETCH_WORK_MEM',
            help='during massive sync, the transaction that loads a batch\'s operations into the prefetch table '
            '(prefetch_ops_staging) raises work_mem to at least this, so its sorts and hashes do not spill to temporary '
            'files; live sync and other transactions keep the server value (0 = keep the server value)',
            default='256MB',
        )

        # --sync-to-s3 seems to be unnecessary
        add(
            '--sync-to-s3',
            type=strtobool,
            env_var='SYNC_TO_S3',
            help='alternative healthcheck for background sync service',
            default=False,
        )

        # test/debug
        add('--log-level', env_var='LOG_LEVEL', default='INFO')
        add(
            '--test-max-block',
            type=int,
            env_var='TEST_MAX_BLOCK',
            help='(debug) only sync to given block, for running sync test',
            default=None,
        )
        add(
            '--test-pipeline-kill',
            type=str,
            env_var='TEST_PIPELINE_KILL',
            help='(debug) POINT:BLOCK exits the sync at once at POINT of the massive batch starting at BLOCK, '
            'for crash replay tests: stage_a_committed (the next batch\'s Stage A has committed and this '
            'batch\'s Stage B has not started; refused with --massive-sync-pipelined=false), post_keys_resolved '
            '(this batch\'s posts phase in partitions has looked up its authors and permlinks and drawn its post, '
            'permlink and category ids, before resolving its posts), posts_prepared (it has resolved its posts, '
            'and applied none), '
            'posts_partitioned (its partitions have committed, its last step not; all three refused '
            'with --massive-post-workers=1), payouts_committed '
            '(this batch\'s payout partitions have committed, its reblogs and follows maybe not), tags_committed '
            '(this batch\'s post tags have committed, its other Phase 4 lanes maybe not) or flush_committed '
            '(this batch\'s post data flush has committed)',
            default=None,
        )
        add('--test-profile', type=strtobool, env_var='TEST_PROFILE', help='(debug) profile execution', default=False)
        add(
            '--log-request-times',
            env_var='LOG_REQUEST_TIMES',
            help='(debug) allows to generate log containing request processing times',
            action='store_true',
        )
        add(
            '--log-request-times-path',
            env_var='LOG_REQUEST_TIMES_PATH',
            help='(debug) specifies path for the log containing request processing times (requires --log-request-times)',
            action='store',
            default='./request_process_times.log',
        )
        add(
            '--log-op-calls',
            env_var='LOG_OP_CALLS',
            help='(debug) log operations calls and responses',
            action='store_true',
        )
        add(
            '--log-virtual-op-calls',
            env_var='LOG_VIRTUAL_OP_CALLS',
            help='(debug) log virtual op calls and responses',
            action='store_true',
        )
        add(
            '--mock-block-data-path',
            type=str,
            nargs='+',
            env_var='MOCK_BLOCK_DATA_PATH',
            help='(debug/testing) load additional data from block data file',
        )
        add(
            '--mock-vops-data-path',
            type=str,
            env_var='MOCK_VOPS_DATA_PATH',
            help='(debug/testing) load additional data from virtual operations data file',
        )
        add('--community-start-block', type=int, env_var='COMMUNITY_START_BLOCK', default=37500000)
        add(
            '--log_explain_queries',
            type=strtobool,
            env_var='LOG_EXPLAIN_QUERIES',
            help='(debug) Adds to log output of EXPLAIN ANALYZE for specific queries - only for db super user',
            default=False,
        )

        # logging
        add('--log-timestamp', help='Output timestamp in log', action='store_true')
        add('--log-epoch', help='Output unix epoch in log', action='store_true')
        add('--log-mask-sensitive-data', help='Mask sensitive data, e.g. passwords', action='store_true')

        add(
            '--pid-file',
            type=str,
            env_var='PID_FILE',
            help='Allows to dump current process pid into specified file',
            default=None,
        )

        add(
            '--auto-http-server-port',
            nargs='+',
            type=int,
            help='Hivemind will listen on first available port from this range',
        )

        add(
            '--reptracker-schema-name',
            type=str,
            env_var='REPTRACKER_SCHEMA_NAME',
            help='reputation tracker schema name',
            default='reptracker_app',
        )

        add(
            '--swagger-url',
            type=str,
            env_var='SWAGGER_URL',
            help='host for swagger UI, e.g. http://localhost:8080',
            default='{hivemind-host}',
        )

        # needed for e.g. tests - other args may be present
        args = parser.parse_args() if strict else parser.parse_known_args()[0]

        self._args = vars(args)
        self.arguments = parser._actions

        # configure logger and print config
        root = logging.getLogger()
        root.setLevel(self.log_level())

        try:
            if 'auto_http_server_port' in vars(args) and vars(args)['auto_http_server_port'] is not None:
                port_range = vars(args)['auto_http_server_port']
                port_range_len = len(port_range)
                if port_range_len == 0 or port_range_len > 2:
                    raise ValueError("auto-http-server-port expect maximum two values, minimum one")
                if port_range_len == 2 and port_range[0] > port_range[1]:
                    raise ValueError("port min value is greater than port max value")
        except Exception as ex:
            root.error(f"Value error: {ex}")
            exit(1)

        # Print command line args, but on continuous integration server
        # hide db connection string.
        from sys import argv

        if self.get('log_mask_sensitive_data'):
            my_args = []
            upcoming_connection_string = False
            for elem in argv[1:]:
                if upcoming_connection_string:
                    upcoming_connection_string = False
                    my_args.append('MASKED')
                    continue
                if elem == '--database-url':
                    upcoming_connection_string = True
                my_args.append(elem)
            root.info("Used command line args: %s", " ".join(my_args))
        else:
            root.info("Used command line args: %s", " ".join(argv[1:]))

        global REPTRACKER_SCHEMA_NAME
        REPTRACKER_SCHEMA_NAME = self.get('reptracker_schema_name')
        # uncomment for full list of program args
        # args_list = ["--" + k + " " + str(v) for k,v in vars(args).items()]
        # root.info("Full command line args: %s", " ".join(args_list))

        if self.mode() == 'server':
            # DbStats.SLOW_QUERY_MS = 750
            # DbStats.SLOW_QUERY_MS = 200  # TODO
            raise ValueError("server mode is not longer supported - postgrest server is used instead")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, value, traceback):
        self.disconnect()

    def args(self):
        """Get the raw Namespace object as generated by configargparse"""
        return self._args

    def db(self):
        """Get a configured instance of Db."""
        if self._db is None:
            url = self.get('database_url')
            enable_autoexplain = self.get('log_explain_queries')
            assert url, '--database-url (or DATABASE_URL env) not specified'
            self._db = Db(url, "root", enable_autoexplain)
            log.info("The database instance is created...")

        return self._db

    def get(self, param: str) -> Any:
        """Reads a single property, e.g. `database_url`."""
        assert self._args, "run init_argparse()"
        return self._args[param]

    def mode(self) -> str:
        """Get the CLI runmode.

        - `sync`: db sync process
        - `status`: status info dump
        """
        return '/'.join(self.get('mode'))

    def log_level(self) -> int:
        """Get `logger`s internal int level from config string."""
        return int_log_level(self.get('log_level'))

    def pid_file(self):
        """Get optional pid_file name to put current process pid in"""
        return self._args.get("pid_file", None)

    def generate_completion(self):
        arguments = []
        for arg in self.arguments:
            arguments.extend(arg.option_strings)
        arguments = " ".join(arguments)
        with open('hive-completion.bash', 'w') as file:
            file.writelines(
                [
                    "#!/bin/bash\n",
                    "# to run type: source hive-completion.bash\n\n",
                    "# if you want to have completion everywhere, execute theese commands\n",
                    "# ln $PWD/hive-completion.bash $HOME/.local/\n",
                    '# echo "source $HOME/.local/hive-completion.bash" >> $HOME/.bashrc\n',
                    f"# source $HOME/.bashrc\n\ncomplete -f -W \"{arguments}\" hive\n",
                    "\n",
                ]
            )

    def disconnect(self):
        if self._db is not None:
            self._db.close()
            self._db.close_engine()
            self._db = None
            log.info("The database is disconnected...")
