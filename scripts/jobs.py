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
    uv run python scripts/jobs.py recipients --state sending --older-than 1h
    uv run python scripts/jobs.py replay-recipient --row-id <uuid> \
        --actor "on-call SRE (OPS-12)" --reason "OPS-12: provider outage cleared"

`--actor` is required and is written to the audit row: an out-of-band action has
no session, but it still has to say who took it. The worker polls `queue:jobs`
with a short timeout, so a replayed row is picked up within
`WORKER_QUEUE_POP_TIMEOUT_SECONDS` (5 s by default) — nothing is pushed here, and
no nudge is needed.

`recipients` and `replay-recipient` are the per-recipient pair (V6-20a Stage 1,
D-3). A recipient replay is **not** a job replay: it sends one digest email from
one `digest_recipients` row that already carries an outcome, so it needs no job
row and no lease. `--row-id` is the row `recipients` printed; `--reason` is
required for a `dead` row. A `pending` row is refused because the next digest
hour owns it, and a `sent` row because it is already delivered.
"""

import argparse
import asyncio
import sys
from datetime import UTC, datetime, timedelta

from site_gpt.app import models
from site_gpt.app.db.session import SessionLocal
from site_gpt.app.services import digest, job_queue

_AGE_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _parse_age(text: str) -> timedelta:
    """`30m`, `1h`, `2d` or plain seconds."""
    value = str(text or "").strip().lower()
    if not value:
        raise ValueError("empty age")
    if value.isdigit():
        return timedelta(seconds=int(value))
    unit = _AGE_UNITS.get(value[-1:])
    if unit is None or not value[:-1].isdigit():
        raise ValueError(f"unrecognised age {text!r} (use 30m, 1h, 2d)")
    return timedelta(seconds=int(value[:-1]) * unit)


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


def cmd_recipients(args) -> int:
    """The stuck rows, so an operator can pick one to replay.

    The address is printed here and nowhere else: this is the operator's own
    terminal, and the audit row, the failure log and the row itself after a
    successful send never carry it.
    """
    db = SessionLocal()
    try:
        query = db.query(models.DigestRecipient)
        if args.state:
            query = query.filter(models.DigestRecipient.state == args.state)
        if args.older_than:
            try:
                cutoff = datetime.now(UTC) - _parse_age(args.older_than)
            except ValueError as exc:
                print(f"refused: {exc}")
                return 1
            query = query.filter(models.DigestRecipient.updated_at <= cutoff)
        rows = (
            query.order_by(models.DigestRecipient.updated_at.asc())
            .limit(args.limit)
            .all()
        )
        print(f"{len(rows)} digest recipient row(s)")
        for row in rows:
            error = f" — {row.last_error}" if row.last_error else ""
            print(
                f"  {row.id}  company {row.company_id}  "
                f"period {row.period_start:%Y-%m-%d}  {row.state}  "
                f"attempt {row.attempt}  {row.recipient or '-'}{error}"
            )
        return 0
    finally:
        db.close()


def cmd_replay_recipient(args) -> int:
    db = SessionLocal()
    try:
        try:
            result = asyncio.run(
                digest.replay_recipient(
                    db,
                    args.row_id,
                    actor=args.actor,
                    reason=args.reason,
                )
            )
        except (LookupError, digest.RecipientReplayRefused, ValueError) as exc:
            db.rollback()
            print(f"refused: {exc}")
            return 1
        print(
            f"replayed {result.row_id} ({result.state_before} -> "
            f"{result.outcome}, attempt {result.attempt_before} -> "
            f"{result.attempt_after})"
        )
        if result.period_completed:
            print("period completed: sent_at stamped, digest.generated emitted")
        else:
            print("period still open: another recipient row is outstanding")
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

    recipients = sub.add_parser(
        "recipients", help="list per-recipient digest rows"
    )
    recipients.add_argument(
        "--state",
        choices=["pending", "sending", "sent", "dead"],
        help="only rows in this state",
    )
    recipients.add_argument(
        "--older-than", help="only rows untouched for this long (30m, 1h, 2d)"
    )
    recipients.add_argument("--limit", type=int, default=50)
    recipients.set_defaults(func=cmd_recipients)

    replay_recipient = sub.add_parser(
        "replay-recipient", help="send one digest email again from its row"
    )
    replay_recipient.add_argument(
        "--row-id", required=True, help="the digest_recipients row id"
    )
    replay_recipient.add_argument(
        "--actor", required=True, help="who is replaying (audited)"
    )
    replay_recipient.add_argument(
        "--reason",
        required=True,
        help="why (required for every replay, audited)",
    )
    replay_recipient.set_defaults(func=cmd_replay_recipient)

    args = parser.parse_args(argv)
    if getattr(args, "limit", 1) < 1:
        parser.error("--limit must be at least 1")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
