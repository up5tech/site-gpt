"""Durable job delivery for `queue:jobs` (V6-20, Recorded decision D9 = C).

One row per job in `job_queue`, claimed under a lease with
`SELECT … FOR UPDATE SKIP LOCKED`, settled once, retried on the profile its type
belongs to, and moved to `dead` when the budget runs out. A producer's insert
conflicts with a **live** row for the same `(type, natural_key)` — `queued`,
`processing` or `dead` — so a tick that lands inside a retry cycle writes
nothing and counts once (D9 §8.4); settled rows do not block the next job.

This module is storage and transitions only. It is wired into the worker and
every producer: `enqueue_job` writes the row first and then pushes a wake-up
nudge. The seams the worker uses are `claim_next`, `renew_lease`, `complete` and
`fail`; the reaper is `reap_expired`, and `replay` is the operator's one way
back out of `dead` (D9 §8.6), reached through `scripts/jobs.py`.

Times are injected (`now=`), so the retry and lease arithmetic is testable
without waiting; the defaults are the wall clock in UTC.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, or_, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from site_gpt.app import models
from site_gpt.app.core.logging import scrub_text
from site_gpt.app.services import platform

#: The row states. `done` is settled; the other three keep their key.
QUEUED = "queued"
PROCESSING = "processing"
DONE = "done"
DEAD = "dead"
LIVE_STATES = (QUEUED, PROCESSING, DEAD)

#: Must match `uq_job_queue_type_natural_key_live`'s predicate, or PostgreSQL
#: cannot infer that index for `ON CONFLICT`.
_LIVE_PREDICATE = "state IN ('queued', 'processing', 'dead')"

#: D9 §8.3: a lease older than 30 minutes is reaped. The budgets (8 h 36 m and
#: 2 h 16 m) sit well past it, so a live retry is never reaped mid-cycle.
CLAIM_LEASE = timedelta(minutes=30)

#: `last_error` keeps the failure class, not an unbounded provider payload.
MAX_ERROR_CHARS = 500

#: One audit action per replay (D9 §8.6), written through the existing writer.
REPLAY_ACTION = "job.replay"

#: How many stopped rows the ops snapshot names; `scripts/jobs.py dead` pages
#: further and carries each row's `last_error`.
DEAD_SAMPLE = 5


@dataclass(frozen=True)
class RetryProfile:
    """One retry budget: total attempts and the delay after each failure."""

    name: str
    max_attempts: int
    delays: tuple[timedelta, ...]


#: Someone is waiting on the crawl; the first retries ride out a provider blip
#: and the budget ends in under 9 h (D9 §8.3).
INTERACTIVE_PROFILE = RetryProfile(
    "interactive",
    6,
    (
        timedelta(minutes=1),
        timedelta(minutes=5),
        timedelta(minutes=30),
        timedelta(hours=2),
        timedelta(hours=6),
    ),
)

#: Every periodic producer ticks once a day, so the whole budget fits inside one
#: tick and further retries would only spend provider credits (D9 §8.3).
PERIODIC_PROFILE = RetryProfile(
    "periodic",
    4,
    (timedelta(minutes=1), timedelta(minutes=15), timedelta(hours=2)),
)

#: One attempt per period: a +2 h or +6 h retry can cross the send hour and
#: deliver a stale weekly report (D9 §8.3). Unsatisfied recipients are retried
#: at the next digest hour, per recipient, not by this job.
SEND_PROFILE = RetryProfile("send", 1, ())

_PROFILES_BY_TYPE = {"ingest": INTERACTIVE_PROFILE, "digest": SEND_PROFILE}


def profile_for(job_type: str) -> RetryProfile:
    """The retry profile for `job_type`; new types get the periodic budget."""
    return _PROFILES_BY_TYPE.get(job_type, PERIODIC_PROFILE)


def _required(payload: Mapping[str, Any], field: str) -> str:
    value = str(payload.get(field) or "").strip()
    if not value:
        raise ValueError(f"{field} is required for a {payload.get('type')!r} job")
    return value


def natural_key_for(payload: Mapping[str, Any]) -> str:
    """The producer's dedupe key for a payload (D9 §8.4), or ValueError.

    One key per type: the website for the two crawl types, the company for the
    company-wide periodic types, and company + period for the two weekly ones.
    The encoding is additive across types, so the single partial unique index
    covers all six without a nullable-column tuple. A payload missing the ids its
    type needs has no key; the consumer falls back to an ad-hoc one for a hand
    push, and a producer's own call propagates the error instead of writing a
    row that can never be suppressed.
    """
    job_type = str(payload.get("type") or "").strip()
    if job_type in {"ingest", "sitemap_scan"}:
        return f"website:{_required(payload, 'website_id')}"
    if job_type in {"retention", "insights"}:
        return f"company:{_required(payload, 'company_id')}"
    if job_type in {"digest", "topic_clusters"}:
        return (
            f"company:{_required(payload, 'company_id')}:"
            f"{_required(payload, 'period_start')}"
        )
    raise ValueError(f"no natural key for job type {job_type!r}")


def backoff_for(profile: RetryProfile, attempt: int) -> timedelta | None:
    """The delay before the next attempt, clamped at the last entry.

    `attempt` is the number of failures so far (1 after the first failure), so
    the first retry waits the profile's first delay. `None` means the profile
    has no retry left, which `fail` treats as `dead`.
    """
    if not profile.delays:
        return None
    return profile.delays[min(attempt - 1, len(profile.delays) - 1)]


@dataclass(frozen=True)
class EnqueueResult:
    """What an insert did: the row it created, or the live state blocking it."""

    job: models.JobQueue | None
    blocked_by: str | None = None

    @property
    def created(self) -> bool:
        return self.job is not None


class ReplayRefused(Exception):
    """The row exists but is not `dead`, so a replay cannot grant it a budget."""

    def __init__(self, job_id: Any, state: str) -> None:
        super().__init__(f"job {job_id} is {state!r}, not {DEAD!r}")
        self.job_id = job_id
        self.state = state


@dataclass(frozen=True)
class ReplayResult:
    """What a replay changed, so the operator line and the tests can read it."""

    job: models.JobQueue
    previous_state: str
    attempt: int
    max_attempts_before: int
    max_attempts_after: int
    audit: models.PlatformAuditLog


@dataclass(frozen=True)
class FailureResult:
    """What `fail` decided: retry at `not_before`, or the terminal `dead`."""

    attempt: int
    state: str
    not_before: datetime | None


def _clock(now: datetime | None) -> datetime:
    return now or datetime.now(UTC)


def _job_id(value: Any) -> UUID:
    """The row id as a UUID, so the bind is portable across dialects.

    A string with dashes is not the representation SQLite stores for a `Uuid`
    column, so comparing it raw would update nothing there; PostgreSQL accepts
    either, and the UUID object is what both dialects bind correctly.
    """
    return value if isinstance(value, UUID) else UUID(str(value))


def enqueue(
    db: Session,
    job_type: str,
    natural_key: str,
    payload: Mapping[str, Any] | None = None,
    *,
    max_attempts: int | None = None,
    now: datetime | None = None,
    commit: bool = True,
) -> EnqueueResult:
    """Insert one job, or write nothing when its key has a live row.

    The insert is the producer's **only** write (D9 §8.4): `ON CONFLICT DO
    NOTHING` against the partial unique index means a tick during a retry cycle
    cannot disturb that row's backoff, attempt or lease. `blocked_by` names the
    state that refused it (`queued`, `processing` or `dead`) so the caller can
    split `queue.suppressed` by blocker.

    `commit=False` lets a caller put the insert in its own transaction — the
    `sitemap_scan` diff will need that — and leaves the transaction open.
    """
    if not str(job_type or "").strip():
        raise ValueError("job_type is required")
    key = str(natural_key or "").strip()
    if not key:
        raise ValueError("natural_key is required")
    profile = profile_for(job_type)
    budget = profile.max_attempts if max_attempts is None else int(max_attempts)
    if budget < 1:
        raise ValueError("max_attempts must be at least 1")

    clock = _clock(now)
    values = dict(
        id=uuid4(),
        type=job_type,
        natural_key=key,
        payload=json.dumps(
            dict(payload or {}), sort_keys=True, separators=(",", ":")
        ),
        state=QUEUED,
        attempt=0,
        max_attempts=budget,
        not_before=clock,
        created_at=clock,
        updated_at=clock,
    )
    # PostgreSQL infers the live-state partial index from `index_where`; SQLite
    # (the ordinary test suite and a local SQLite deployment) has no named
    # partial-index inference, so a bare `DO NOTHING` is the same rule there.
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        statement = (
            pg_insert(models.JobQueue)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=["type", "natural_key"],
                index_where=text(_LIVE_PREDICATE),
            )
            .returning(models.JobQueue.id)
        )
    elif dialect == "sqlite":
        statement = (
            sqlite_insert(models.JobQueue)
            .values(**values)
            .on_conflict_do_nothing()
            .returning(models.JobQueue.id)
        )
    else:
        raise ValueError(f"unsupported database dialect: {dialect}")
    inserted = db.execute(statement).scalar_one_or_none()
    if inserted is None:
        blocker = (
            db.query(models.JobQueue.state)
            .filter(
                models.JobQueue.type == job_type,
                models.JobQueue.natural_key == key,
                models.JobQueue.state.in_(LIVE_STATES),
            )
            .scalar()
        )
        if commit:
            db.commit()
        return EnqueueResult(job=None, blocked_by=blocker)

    job = db.get(models.JobQueue, inserted)
    if commit:
        db.commit()
    return EnqueueResult(job=job)


def claim_next(
    db: Session,
    owner: str,
    *,
    now: datetime | None = None,
    lease: timedelta = CLAIM_LEASE,
    commit: bool = True,
) -> models.JobQueue | None:
    """Take the oldest due row under a lease, or return None.

    `FOR UPDATE SKIP LOCKED` is the concurrency rule: a row another worker is
    claiming is skipped rather than waited for, so two workers never run one
    job. The lease is what lets `reap_expired` recover a process that died
    holding the row; claiming does not change `attempt`, which only `fail`
    increments.
    """
    if not str(owner or "").strip():
        raise ValueError("owner is required")
    clock = _clock(now)
    row = (
        db.query(models.JobQueue)
        .filter(
            models.JobQueue.state == QUEUED,
            or_(
                models.JobQueue.not_before.is_(None),
                models.JobQueue.not_before <= clock,
            ),
        )
        .order_by(
            models.JobQueue.not_before.asc().nullsfirst(),
            models.JobQueue.created_at.asc(),
        )
        .with_for_update(skip_locked=True)
        .first()
    )
    if row is None:
        return None

    row.state = PROCESSING
    row.lease_owner = owner
    row.lease_expires_at = clock + lease
    row.updated_at = clock
    if commit:
        db.commit()
    return row


def renew_lease(
    db: Session,
    job_id: Any,
    *,
    owner: str,
    now: datetime | None = None,
    lease: timedelta = CLAIM_LEASE,
) -> datetime | None:
    """Extend a running row's lease; the new expiry, or None if not ours.

    D9 §8.3: the lease is 30 minutes while the interactive budget runs to 8 h 36 m
    and the periodic one to 2 h 16 m, so a handler renews while it runs. Only the
    current lease holder may renew — the same guard as `complete`/`fail`, so a
    worker whose lease was reaped cannot take the row back from its reclaimer.
    """
    if not str(owner or "").strip():
        raise ValueError("owner is required")
    if lease <= timedelta(0):
        raise ValueError("lease must be positive")
    clock = _clock(now)
    expires_at = clock + lease
    changed = (
        db.query(models.JobQueue)
        .filter(
            models.JobQueue.id == _job_id(job_id),
            models.JobQueue.state == PROCESSING,
            models.JobQueue.lease_owner == owner,
        )
        .update(
            {
                "lease_expires_at": expires_at,
                "updated_at": clock,
            },
            synchronize_session=False,
        )
    )
    db.commit()
    return expires_at if changed else None


def complete(
    db: Session, job_id: Any, *, owner: str, now: datetime | None = None
) -> bool:
    """Settle a row this worker still holds; False if it is no longer ours.

    The `owner` must be the lease holder recorded by `claim_next`. Guarding on
    both `processing` and `lease_owner` is what makes a late completion after a
    reap — and after another worker reclaimed the row — a no-op instead of
    overwriting the row that worker now owns.
    """
    if not str(owner or "").strip():
        raise ValueError("owner is required")
    clock = _clock(now)
    changed = (
        db.query(models.JobQueue)
        .filter(
            models.JobQueue.id == _job_id(job_id),
            models.JobQueue.state == PROCESSING,
            models.JobQueue.lease_owner == owner,
        )
        .update(
            {
                "state": DONE,
                "finished_at": clock,
                "lease_owner": None,
                "lease_expires_at": None,
                "updated_at": clock,
            },
            synchronize_session=False,
        )
    )
    db.commit()
    return bool(changed)


def fail(
    db: Session,
    job_id: Any,
    exc: BaseException,
    *,
    owner: str,
    now: datetime | None = None,
) -> FailureResult | None:
    """Record one failure: retry on the type's backoff, or go `dead`.

    `attempt` counts failures, so the first failure makes it 1 and the row is
    `dead` once it reaches `max_attempts` — which a replay may have raised above
    the profile's own budget. The profile still supplies the delay, clamped at
    its last entry.

    Only the current lease holder may fail the row. Returns None when the row is
    no longer `processing` **or** `lease_owner` is not `owner` — a reaper took it
    back, or another worker has since reclaimed it — and nothing is written.
    """
    if not str(owner or "").strip():
        raise ValueError("owner is required")
    clock = _clock(now)
    row = (
        db.query(models.JobQueue)
        .filter(
            models.JobQueue.id == _job_id(job_id),
            models.JobQueue.state == PROCESSING,
            models.JobQueue.lease_owner == owner,
        )
        .with_for_update()
        .one_or_none()
    )
    if row is None:
        # A reaper already took the row back; the caller's transaction is left
        # exactly as it was, since returning None is not an error.
        return None

    profile = profile_for(row.type)
    attempt = (row.attempt or 0) + 1
    row.attempt = attempt
    row.last_error = scrub_text(
        f"{type(exc).__name__}: {exc}", limit=MAX_ERROR_CHARS
    )
    row.lease_owner = None
    row.lease_expires_at = None
    row.updated_at = clock

    if attempt >= (row.max_attempts or profile.max_attempts):
        row.state = DEAD
        row.not_before = None
        row.finished_at = clock
        result = FailureResult(attempt=attempt, state=DEAD, not_before=None)
    else:
        delay = backoff_for(profile, attempt)
        row.state = QUEUED
        row.not_before = clock + delay if delay else clock
        result = FailureResult(
            attempt=attempt, state=QUEUED, not_before=row.not_before
        )
    db.commit()
    return result


def _utc(value: datetime | None) -> datetime | None:
    """An aware UTC datetime; SQLite hands a naive one back."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _age_from(value: datetime | None, now: datetime) -> float | None:
    # An aggregate over no rows answers None; anything that is not a datetime is
    # treated the same way rather than raised, because this view must not fail.
    if not isinstance(value, datetime):
        return None
    moment = _utc(value)
    return max(0.0, (now - moment).total_seconds())


def queue_snapshot(
    db: Session,
    *,
    now: datetime | None = None,
    sample: int = DEAD_SAMPLE,
) -> dict[str, Any]:
    """The delivery view `GET /api/ops/status` serves (V6-20; R5's clause).

    A stopped job must be visible without reading a log: `dead` counts the rows a
    producer key is waiting on a replay for, `dead_jobs` names the newest few (id,
    type, natural key, attempt, stop time — `last_error` stays in the row and the
    CLI), and `stuck` counts rows still `processing` past their lease, which is a
    reaper that is not running or a database clock that disagrees.

    `oldest_queued_age_seconds` and `oldest_dead_age_seconds` say how long the
    oldest row in each set has been waiting, so "one dead row" and "one dead row
    for three days" do not read the same. Everything is best-effort: a failed
    read returns `ok: False` and the caller keeps its other evidence.
    """
    clock = _clock(now)
    snapshot: dict[str, Any] = {
        "ok": False,
        "queued": 0,
        "processing": 0,
        "dead": 0,
        "oldest_queued_age_seconds": None,
        "oldest_dead_age_seconds": None,
        "stuck": 0,
        "stuck_for_seconds": None,
        "dead_jobs": [],
    }
    expired = (
        models.JobQueue.state == PROCESSING,
        models.JobQueue.lease_expires_at.isnot(None),
        models.JobQueue.lease_expires_at <= clock,
    )
    try:
        counts = dict(
            db.query(models.JobQueue.state, func.count())
            .group_by(models.JobQueue.state)
            .all()
        )
        oldest_queued = (
            db.query(func.min(models.JobQueue.created_at))
            .filter(models.JobQueue.state == QUEUED)
            .scalar()
        )
        oldest_dead = (
            db.query(func.min(models.JobQueue.finished_at))
            .filter(models.JobQueue.state == DEAD)
            .scalar()
        )
        stuck = (
            db.query(func.count()).select_from(models.JobQueue).filter(*expired).scalar()
        )
        oldest_expired = (
            db.query(func.min(models.JobQueue.lease_expires_at))
            .filter(*expired)
            .scalar()
        )
        dead_rows = (
            db.query(models.JobQueue)
            .filter(models.JobQueue.state == DEAD)
            .order_by(
                models.JobQueue.finished_at.desc().nullslast(),
                models.JobQueue.created_at.desc(),
            )
            .limit(max(0, int(sample)))
            .all()
        )
    except Exception:  # noqa: BLE001 - a snapshot reports, it never raises
        return snapshot

    snapshot.update(
        ok=True,
        queued=int(counts.get(QUEUED) or 0),
        processing=int(counts.get(PROCESSING) or 0),
        dead=int(counts.get(DEAD) or 0),
        oldest_queued_age_seconds=_age_from(oldest_queued, clock),
        oldest_dead_age_seconds=_age_from(oldest_dead, clock),
        stuck=int(stuck or 0),
        stuck_for_seconds=_age_from(oldest_expired, clock),
        dead_jobs=[
            {
                "id": str(row.id),
                "type": row.type,
                "natural_key": row.natural_key,
                "attempt": int(row.attempt or 0),
                "max_attempts": int(row.max_attempts or 0),
                "stopped_at": (
                    _utc(row.finished_at).isoformat() if row.finished_at else None
                ),
            }
            for row in dead_rows
        ],
    )
    return snapshot


def replay(
    db: Session,
    job_id: Any,
    *,
    actor_label: str,
    now: datetime | None = None,
    commit: bool = True,
) -> ReplayResult:
    """Re-arm one `dead` row with a fresh budget (D9 §8.6).

    A replay **grants a budget; it does not zero the counter.** `attempt` stays,
    because it rides in the delivery envelope and the gate pairs `job_id`,
    `attempt` and `job_type` across the received and failed events, and because
    a zeroed counter would erase how hard that key has been tried. `max_attempts`
    becomes `attempt + the profile's attempt count`, so a row replayed at its
    limit gets the profile's backoff table again instead of one try and an
    immediate second death. `backoff_for` clamps at the last entry, so the fifth
    periodic attempt waits 2 h again rather than reading past the table.

    The row goes to `queued` with `not_before = now`: the first replayed attempt
    is immediate, because the operator has just fixed the cause, and every later
    one follows the table. `last_error` is kept as the record of why it stopped.

    One `platform_audit_logs` row records the actor and the transition in the
    same transaction, so two grants read as two grants. Only a `dead` row can be
    replayed (`ReplayRefused`); a missing row is a `LookupError`. The row is
    locked for the update, so two operators replaying at once cannot grant twice.
    """
    if not str(actor_label or "").strip():
        raise ValueError("actor_label is required")
    clock = _clock(now)
    row = (
        db.query(models.JobQueue)
        .filter(models.JobQueue.id == _job_id(job_id))
        .with_for_update()
        .one_or_none()
    )
    if row is None:
        raise LookupError(f"no job {job_id}")
    if row.state != DEAD:
        raise ReplayRefused(job_id, row.state)

    profile = profile_for(row.type)
    attempt = int(row.attempt or 0)
    ceiling_before = int(row.max_attempts or profile.max_attempts)
    row.max_attempts = attempt + profile.max_attempts
    row.state = QUEUED
    row.not_before = clock
    row.finished_at = None
    row.lease_owner = None
    row.lease_expires_at = None
    row.updated_at = clock
    audit = platform.record_audit(
        db,
        action=REPLAY_ACTION,
        target_type="job_queue",
        target_id=str(row.id),
        actor_label=str(actor_label).strip(),
        detail={
            "job_type": row.type,
            "natural_key": row.natural_key,
            "previous_state": DEAD,
            "attempt": attempt,
            "max_attempts_before": ceiling_before,
            "max_attempts_after": row.max_attempts,
        },
        commit=False,
    )
    if commit:
        db.commit()
    return ReplayResult(
        job=row,
        previous_state=DEAD,
        attempt=attempt,
        max_attempts_before=ceiling_before,
        max_attempts_after=row.max_attempts,
        audit=audit,
    )


def reap_expired(
    db: Session, *, now: datetime | None = None
) -> int:
    """Return rows whose lease expired to `queued`; never changes `attempt`.

    This is the job-level recovery: the dead process's own row is revived, with
    its `not_before` untouched, so a retry keeps the budget and backoff the row
    already had. Returns how many rows moved.
    """
    clock = _clock(now)
    changed = (
        db.query(models.JobQueue)
        .filter(
            models.JobQueue.state == PROCESSING,
            models.JobQueue.lease_expires_at.isnot(None),
            models.JobQueue.lease_expires_at <= clock,
        )
        .update(
            {
                "state": QUEUED,
                "lease_owner": None,
                "lease_expires_at": None,
                "updated_at": clock,
            },
            synchronize_session=False,
        )
    )
    db.commit()
    return int(changed or 0)
