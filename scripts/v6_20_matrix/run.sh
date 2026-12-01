#!/usr/bin/env bash
# Run V6-20's seven-scenario matrix against a throwaway Redis.
#
# The matrix kills workers while they hold a queue row, flushes its keyspace and
# LPUSHes duplicate deliveries onto `queue:jobs`. That must never be the Redis
# this checkout shares, so this wrapper starts its own container on a random
# loopback port and removes it afterwards — on success, on failure and on
# Ctrl-C. PostgreSQL is a database the matrix creates, migrates and drops on the
# server named by MATRIX_PG (default `postgresql://postgres:postgres@127.0.0.1:5432`);
# the server itself is never stopped.
#
#   bash scripts/v6_20_matrix/run.sh                       # every type, in order
#   bash scripts/v6_20_matrix/run.sh --type retention      # one type at a time
#   bash scripts/v6_20_matrix/run.sh --type ingest --scenario 3
#
# MATRIX_REDIS_IMAGE (default redis:6.2) picks the server image,
# MATRIX_REDIS_DB (default 14) the index on it, MATRIX_PYTHON the interpreter.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

IMAGE="${MATRIX_REDIS_IMAGE:-redis:6.2}"
DB="${MATRIX_REDIS_DB:-14}"
NAME="v6-20-matrix-redis-$$"

if [[ -n "${MATRIX_REDIS:-}" ]]; then
    echo "Refusing: MATRIX_REDIS=${MATRIX_REDIS} is already set. This script starts" >&2
    echo "its own instance and never points the matrix at a server it did not create;" >&2
    echo "unset MATRIX_REDIS to use it." >&2
    exit 2
fi
if [[ "$DB" == "0" ]]; then
    echo "Refusing MATRIX_REDIS_DB=0: it is the development keyspace." >&2
    exit 2
fi
if ! command -v docker >/dev/null 2>&1; then
    echo "Refusing: docker is required (this checkout has no redis-server binary)." >&2
    exit 2
fi

if [[ -n "${MATRIX_PYTHON:-}" ]]; then
    RUN=("$MATRIX_PYTHON")
elif command -v uv >/dev/null 2>&1; then
    RUN=(uv run python)
elif [[ -x .venv/bin/python ]]; then
    RUN=(.venv/bin/python)
else
    RUN=(python3)
fi

cleanup() {
    if docker inspect "$NAME" >/dev/null 2>&1; then
        docker rm -f "$NAME" >/dev/null 2>&1 || true
        echo "removed throwaway Redis $NAME"
    fi
}
trap cleanup EXIT INT TERM

echo "starting throwaway $IMAGE as $NAME (loopback, random port)"
docker run -d --rm --name "$NAME" -p 127.0.0.1::6379 "$IMAGE" >/dev/null

published="$(docker port "$NAME" 6379/tcp 2>/dev/null | head -n 1)"
port="${published##*:}"
host="${published%:*}"
if [[ -z "$port" || "$host" != "127.0.0.1" ]]; then
    echo "could not read a loopback port from 'docker port': ${published:-<none>}" >&2
    exit 2
fi

ready=""
for _ in $(seq 1 30); do
    if docker exec "$NAME" redis-cli ping 2>/dev/null | grep -q PONG; then
        ready=1
        break
    fi
    sleep 1
done
if [[ -z "$ready" ]]; then
    echo "throwaway Redis $NAME did not answer PING within 30 s" >&2
    exit 2
fi

echo "throwaway Redis ready on 127.0.0.1:${port}/${DB}"

MATRIX_REDIS="redis://127.0.0.1:${port}/${DB}" \
    "${RUN[@]}" -u scripts/v6_20_matrix/matrix.py "$@"
