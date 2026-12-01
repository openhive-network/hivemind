#!/usr/bin/env bash
# Time the hive_votes ordering together with the restore of the table's registered indexes
# that follows it, on run.sh's synthetic votes and container, by either method given:
#
#   cluster  as before #554: CLUSTER rebuilds the primary key and unique constraint;
#   rebuild  as #554 does: both dropped before CLUSTER, their unique indexes built beside
#            the registered indexes' restore, then made the constraints (USING INDEX);
#   all      as rebuild, with every one of the five indexes built on a session of its own.
#
# Each step reports its seconds, the heap blocks it read from outside shared_buffers and
# the bytes the container read from disk (its cgroup's io.stat), both in heap sizes. See README.md.
#
#   ./constraints.sh cluster rebuild cluster rebuild
set -euo pipefail
cd "$(dirname "$0")"
container=${CONTAINER:-hv-ordering-bench}
settings=${SETTINGS:--c maintenance_work_mem=256MB -c max_parallel_maintenance_workers=8}

./run.sh

sql() { docker exec -i -e PGOPTIONS="$settings" "$container" psql -U postgres -v ON_ERROR_STOP=1 -Atq -c "$1"; }
reads() { sleep 2; sql "SELECT heap_blks_read FROM pg_statio_user_tables WHERE relname = 'hv'"; }
disk() { docker exec "$container" cat /sys/fs/cgroup/io.stat | awk -F'rbytes=' 'NF > 1 { split($2, a, " "); s += a[1] } END { print s + 0 }'; }

step() {
    local name=$1 before disk_before start end after disk_after
    shift
    before=$(reads)
    disk_before=$(disk)
    start=$(date +%s.%N)
    "$@"
    end=$(date +%s.%N)
    after=$(reads)
    disk_after=$(disk)
    awk -v n="$name" -v s="$start" -v e="$end" -v b="$before" -v a="$after" -v p="$pages" \
        -v db="$disk_before" -v da="$disk_after" \
        'BEGIN { printf "%-34s %8.1f s  heap reads %5.2f  disk reads %5.2f\n", n, e - s, (a - b) / p, (da - db) / (p * 8192) }'
    total=$(awk -v t="$total" -v s="$start" -v e="$end" 'BEGIN { print t + e - s }')
}

registered() {
    sql "CREATE INDEX hv_voter_last_update ON hv (voter_id, last_update)"
    sql "CREATE INDEX hv_block ON hv (block_num)"
    sql "CREATE INDEX hv_post_block ON hv (post_id, block_num, rshares, is_effective)"
}

restore_beside_constraints() {
    registered &
    local restore=$!
    sql "CREATE UNIQUE INDEX hv_pkey ON hv (id)" &
    local pkey=$!
    sql "CREATE UNIQUE INDEX hv_uk ON hv (voter_id, author_id, permlink_id)" &
    local uk=$!
    wait $restore $pkey $uk
    sql "ALTER TABLE hv ADD CONSTRAINT hv_pkey PRIMARY KEY USING INDEX hv_pkey"
    sql "ALTER TABLE hv ADD CONSTRAINT hv_uk UNIQUE USING INDEX hv_uk"
}

all_beside_constraints() {
    local pids=() statement
    for statement in "CREATE INDEX hv_voter_last_update ON hv (voter_id, last_update)" \
        "CREATE INDEX hv_block ON hv (block_num)" \
        "CREATE INDEX hv_post_block ON hv (post_id, block_num, rshares, is_effective)" \
        "CREATE UNIQUE INDEX hv_pkey ON hv (id)" \
        "CREATE UNIQUE INDEX hv_uk ON hv (voter_id, author_id, permlink_id)"; do
        sql "$statement" &
        pids+=($!)
    done
    wait "${pids[@]}"
    sql "ALTER TABLE hv ADD CONSTRAINT hv_pkey PRIMARY KEY USING INDEX hv_pkey"
    sql "ALTER TABLE hv ADD CONSTRAINT hv_uk UNIQUE USING INDEX hv_uk"
}

for method in "$@"; do
    echo "##### $method ($settings)"
    sql "DROP TABLE IF EXISTS hv"
    sql "CREATE TABLE hv (LIKE votes_src INCLUDING DEFAULTS) WITH (fillfactor = 90)"
    sql "INSERT INTO hv SELECT * FROM votes_src ORDER BY id"
    sql "ALTER TABLE hv ADD PRIMARY KEY (id), ADD CONSTRAINT hv_uk UNIQUE (voter_id, author_id, permlink_id)"
    sql "VACUUM (FREEZE, ANALYZE) hv"
    sql "CHECKPOINT"
    pages=$(sql "SELECT relpages FROM pg_class WHERE relname = 'hv'")
    total=0
    case $method in
        cluster) ;;
        rebuild | all) step "drop constraints" sql "ALTER TABLE hv DROP CONSTRAINT hv_pkey, DROP CONSTRAINT hv_uk" ;;
        *) echo "unknown method $method" >&2; exit 2 ;;
    esac
    step "order index build" sql "CREATE INDEX hv_order ON hv (post_id, voter_id)"
    step "CLUSTER" sql "CLUSTER hv USING hv_order"
    step "VACUUM" sql "VACUUM (FREEZE, ANALYZE) hv"
    case $method in
        cluster) step "restore" registered ;;
        rebuild) step "restore beside constraints" restore_beside_constraints ;;
        all) step "all five builds at once" all_beside_constraints ;;
    esac
    step "checkpoint" sql "CHECKPOINT"
    awk -v t="$total" 'BEGIN { printf "%-34s %8.1f s\n", "total", t }'
    sql "SELECT string_agg(pg_get_indexdef(indexrelid), E'\n' ORDER BY indexrelid::regclass::text) FROM pg_index WHERE indrelid = 'hv'::regclass" \
        | sed 's/^/  /'
done
