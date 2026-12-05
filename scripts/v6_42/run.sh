#!/usr/bin/env bash
# Run the V6-42 backup and restore rehearsal.
#
# The rehearsal creates two throwaway PostgreSQL databases (both names must keep
# the `v6_backup_` prefix, because the script drops them) and restores a backup
# of one into the other. It never touches a database the team cares about, and
# it drops both of its own when it ends.
#
#   V6_42_BACKUP_PASSPHRASE='…' bash scripts/v6_42/run.sh
#   V6_42_BACKUP_PASSPHRASE='…' bash scripts/v6_42/run.sh --keep
#
# The passphrase is read from the environment and handed to `openssl enc` by
# name, so it is in no process list, no artifact, no log and no report. The
# server is `V6_42_DATABASE_URL` (or `DATABASE_URL`, or the repository's
# `.env`); it is never stopped.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

if [[ -z "${V6_42_BACKUP_PASSPHRASE:-}" ]]; then
    echo "Refusing: V6_42_BACKUP_PASSPHRASE is not set." >&2
    echo "The backup artifacts are encrypted with it, and it is read from the" >&2
    echo "environment so it never appears in a process list." >&2
    exit 2
fi

if [[ -n "${V6_42_PYTHON:-}" ]]; then
    RUN=("$V6_42_PYTHON")
elif command -v uv >/dev/null 2>&1; then
    RUN=(uv run python)
elif [[ -x .venv/bin/python ]]; then
    RUN=(.venv/bin/python)
else
    RUN=(python3)
fi

"${RUN[@]}" scripts/v6_42/rehearse.py "$@"
