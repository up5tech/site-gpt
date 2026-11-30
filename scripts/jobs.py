#!/usr/bin/env python
"""List the dead queue and replay one job — out of band only (V6-20, D9 §8.6).

A replay **grants a budget; it does not zero the counter.** The row keeps its
`attempt`, its `max_attempts` rises by one profile's attempt count, it goes back
to `queued` with `not_before = now`, and one `platform_audit_logs` row records who
asked and what changed. There is deliberately no HTTP route: the caller needs the
database URL, not a tenant session, and no tenant role can resend a period.

Usage (from the repo root, with the deployment's `DATABASE_URL` exported):

    uv run python scripts/jobs.py dead --limit 20
    uv run python scripts/jobs.py replay --job-id <uuid> \
        --actor "on-call SRE (OPS-12)"

`--actor` is required and is written to the audit row: an out-of-band action has
no session, but it still has to say who took it. The worker polls `queue:jobs`
with a short timeout, so a replayed row is picked up within
`WORKER_QUEUE_POP_TIMEOUT_SECONDS` (5 s by default) — nothing is pushed here, and
no nudge is needed.
"""

import argparse
import sys

from site_gpt.app import models
from site_gpt.app.db.session import SessionLocal
from site_gpt.app.services import job_queue


def cmd_replay(args) -> int:
    db = SessionLocal()
    try:
        try:
            result = job_queue.replay(db, args.job_id, actor_label=args.actor)
        except (LookupError, job_queue.ReplayRefused, ValueError) as exc:
            db.rollback()
            print(f"refused: {exc}")
            return 1
        print(
            f"replayed {result.job.id} ({result.job.type} "
            f"{result.job.natural_key}): {result.previous_state} -> queued, "
            f"attempt {result.attempt} kept, max_attempts "
            f"{result.max_attempts_before} -> {result.max_attempts_after}"
        )
        return 0
    finally:
        db.close()


def cmd_dead(args) -> int:
    db = SessionLocal()
    try:
        rows = (
            db.query(models.JobQueue)
            .filter(models.JobQueue.state == job_queue.DEAD)
            .order_by(
                models.JobQueue.finished_at.desc().nullslast(),
                models.JobQueue.created_at.desc(),
            )
            .limit(args.limit)
            .all()
        )
        print(f"{len(rows)} dead job(s)")
        for row in rows:
            stopped = (
                f"{row.finished_at:%Y-%m-%d %H:%M}" if row.finished_at else "unknown"
            )
            error = f" — {row.last_error}" if row.last_error else ""
            print(
                f"  {row.id}  {row.type} {row.natural_key}  "
                f"attempt {row.attempt}/{row.max_attempts}  stopped {stopped}{error}"
            )
        return 0
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    dead = sub.add_parser("dead", help="list rows that stopped without settling")
    dead.add_argument("--limit", type=int, default=20)
    dead.set_defaults(func=cmd_dead)

    replay = sub.add_parser("replay", help="grant one dead row a new budget")
    replay.add_argument("--job-id", required=True, help="the job_queue row id")
    replay.add_argument("--actor", required=True, help="who is replaying (audited)")
    replay.set_defaults(func=cmd_replay)

    args = parser.parse_args(argv)
    if getattr(args, "limit", 1) < 1:
        parser.error("--limit must be at least 1")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
