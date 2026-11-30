#!/usr/bin/env bash
# Time the hive_votes ordering (order index build, CLUSTER, VACUUM) on synthetic votes in
# block order, under each "maintenance_work_mem max_parallel_maintenance_workers" pair given,
# in a PostgreSQL 18 container capped at 3 GB. See README.md.
#
#   ./run.sh "64MB 2" "1GB 8" ...
set -euo pipefail
cd "$(dirname "$0")"
container=${CONTAINER:-hv-ordering-bench}
rows=${ROWS:-40000000}

if ! docker inspect "$container" >/dev/null 2>&1; then
    docker run -d --name "$container" --memory 3g --shm-size 1g -e POSTGRES_HOST_AUTH_METHOD=trust postgres:18 \
        -c shared_buffers=256MB -c max_wal_size=16GB -c max_worker_processes=16 -c max_parallel_workers=16 \
        -c fsync=off -c full_page_writes=off -c autovacuum=off >/dev/null
    until docker exec "$container" pg_isready -U postgres >/dev/null 2>&1; do sleep 1; done
    docker exec -i "$container" psql -U postgres -v ON_ERROR_STOP=1 -v rows="$rows" <setup.sql
    docker exec "$container" psql -U postgres -c 'VACUUM (FREEZE, ANALYZE) votes_src'
fi

for pair in "$@"; do
    read -r mwm workers <<<"$pair"
    echo "##### maintenance_work_mem=$mwm max_parallel_maintenance_workers=$workers"
    docker exec -i "$container" psql -U postgres -v ON_ERROR_STOP=1 -v mwm="$mwm" -v workers="$workers" <run.sql \
        | grep -E '^===|^Time:'
done
