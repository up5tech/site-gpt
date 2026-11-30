"""The queue's delivery seam (V6-20).

D9 chose C, the durable job record (`docs/preflight-v6.md` → Recorded decision
D9), so the row is the job and Redis is only a wake-up nudge. Two
implementations sit behind the same three calls:

* `SqlDelivery` is the shipped one: `claim` drains any legacy payload it is
  handed into a row and takes the next due row under a lease, `complete`/`fail`
  are transitions on that row for this worker's lease.
* `NullDelivery` is kept for tests and for the seam's history: it records
  nothing, retries nothing and reproduces the pre-D9 loop exactly.

The three transitions every mechanism needs:

* `claim(job)` — `job` is the payload popped from Redis, if any. It is only a
  nudge: a real legacy payload is first written as a row, then the next due row
  is claimed. `None` means "nothing to do here" (nothing due, or a row another
  worker holds).
* `complete(claim)` — the handler returned.
* `fail(claim, exc)` — the handler raised; the mechanism decides retry or dead.

The envelope is additive and still used for a hand-pushed payload: `type` and
every producer field stay where they were, and a payload with no `job_id`/
`attempt` is normalised when it is read.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Callable, Protocol
from uuid import uuid4

from site_gpt.app.services import job_queue
from site_gpt.app.core.logging import log_exception
from site_gpt.app.core.telemetry import note_job_failure

#: The envelope's own keys. A reader that does not know them can ignore them.
JOB_ID_KEY = "job_id"
ATTEMPT_KEY = "attempt"

#: The payload a producer pushes to wake a consumer. It is not a job: the row the
#: producer just wrote is. A message with any other `type` is a legacy payload
#: from before the cutover (or a hand push) and is drained into a row.
NUDGE_TYPE = "wake"


@dataclass(frozen=True)
class Claim:
    """One delivery attempt: identity, attempt number and the row's payload."""

    job_id: str
    attempt: int
    job_type: str | None = None
    payload: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class Outcome:
    """What `fail` decided about this attempt."""

    claim: Claim
    retry: bool = False
    parked: bool = False


def envelope(payload: Mapping[str, Any]) -> dict[str, Any]:
    """`payload` with a job id and attempt number, minted only where absent.

    A legacy or hand-pushed payload keeps its exact fields and gains the two the
    seam needs. An existing `job_id` is preserved verbatim (a redelivery keeps
    its identity) and an attempt that is not a non-negative integer is read as 0.
    """
    job = dict(payload)
    job_id = job.get(JOB_ID_KEY)
    if not isinstance(job_id, str) or not job_id:
        job_id = str(uuid4())
    job[JOB_ID_KEY] = job_id
    attempt = job.get(ATTEMPT_KEY)
    job[ATTEMPT_KEY] = attempt if isinstance(attempt, int) and attempt >= 0 else 0
    return job


def claim_of(job: Mapping[str, Any]) -> Claim:
    """The `Claim` a normalised envelope describes."""
    raw_type = job.get("type")
    return Claim(
        job_id=str(job.get(JOB_ID_KEY) or ""),
        attempt=int(job.get(ATTEMPT_KEY) or 0),
        job_type=raw_type if isinstance(raw_type, str) else None,
        payload=dict(job),
    )


def next_attempt(claim: Claim) -> Claim:
    """The claim a redelivery carries — for a mechanism, never for `NullDelivery`."""
    return replace(claim, attempt=claim.attempt + 1)


class Delivery(Protocol):
    """The seam. Both implementations provide exactly these three calls."""

    async def claim(self, job: Mapping[str, Any] | None) -> Claim | None: ...

    async def complete(self, claim: Claim) -> None: ...

    async def fail(self, claim: Claim, exc: BaseException) -> Outcome: ...


def is_legacy_payload(job: Mapping[str, Any] | None) -> bool:
    """Whether a popped message carries a job, rather than only waking us.

    Public because the consumer needs the same rule to decide whether a failed
    claim must put the popped message back: a legacy message is the only copy of
    its job, while a nudge's row is already durable.
    """
    if not job:
        return False
    job_type = str(job.get("type") or "").strip()
    return bool(job_type) and job_type != NUDGE_TYPE


class SqlDelivery:
    """D9's durable record behind the seam: rows in, leases out.

    `session_factory` is the worker's `SessionLocal`; `owner` is this process's
    lease identity (`<host>:<pid>`), so a reaped process cannot settle or fail a
    row another worker has since claimed. `client`/`note_failure` are the V6-21
    failure counter, injected exactly as `NullDelivery` takes them.
    """

    name = "sql"

    def __init__(
        self,
        session_factory: Callable[[], Any],
        *,
        owner: str,
        client: Any = None,
        note_failure=note_job_failure,
    ):
        self.session_factory = session_factory
        self.owner = owner
        self.client = client
        self.note_failure = note_failure

    def _session(self):
        return self.session_factory()

    def _drain(self, job: Mapping[str, Any]) -> None:
        """Write a legacy/hand-pushed payload as a row before claiming.

        This is what keeps `queue:jobs` drained through the cutover: a message a
        producer pushed before the row existed (or an operator pushed by hand)
        becomes a durable job instead of being lost with the pop. A payload whose
        ids are missing still gets a row — the handler reports it as incomplete —
        under an ad-hoc key that suppresses nothing.
        """
        job_type = str(job.get("type") or "").strip()
        try:
            key = job_queue.natural_key_for(job)
        except ValueError:
            key = f"adhoc:{uuid4()}"
        db = self._session()
        try:
            job_queue.enqueue(db, job_type, key, job)
        finally:
            db.close()

    async def claim(self, job: Mapping[str, Any] | None) -> Claim | None:
        if is_legacy_payload(job):
            self._drain(job)
        db = self._session()
        try:
            row = job_queue.claim_next(db, self.owner)
            if row is None:
                return None
            return Claim(
                job_id=str(row.id),
                attempt=row.attempt,
                job_type=row.type,
                payload=json.loads(row.payload or "{}"),
            )
        finally:
            db.close()

    async def complete(self, claim: Claim) -> None:
        db = self._session()
        try:
            job_queue.complete(db, claim.job_id, owner=self.owner)
        finally:
            db.close()

    async def fail(self, claim: Claim, exc: BaseException) -> Outcome:
        db = self._session()
        try:
            result = job_queue.fail(
                db, claim.job_id, exc, owner=self.owner
            )
        finally:
            db.close()
        if result is None:
            # The lease was reaped and the row reclaimed: the old worker's
            # failure is not the row's anymore, so it is neither logged as one
            # job's failure nor counted against the alert.
            return Outcome(claim=claim)
        # The same event and counter the pre-D9 loop wrote, now with the row's
        # own attempt number; V6-21's repeated-failure alert reads this counter.
        log_exception(
            "worker.job.failed",
            exc,
            job_type=claim.job_type,
            job_id=claim.job_id,
            attempt=claim.attempt,
        )
        if self.client is not None:
            await self.note_failure(self.client)
        return Outcome(
            claim=claim,
            retry=result.state == job_queue.QUEUED,
            parked=result.state == job_queue.DEAD,
        )


class NullDelivery:
    """The pre-D9 behaviour behind the seam: no record, no retry, same log/count.

    Kept for tests (and for a caller that wants the loop without a database).
    `client` is the worker's Redis client, because the failure counter lives in
    its telemetry keys (V6-21); `None` keeps the implementation silent.
    """

    name = "null"

    def __init__(self, client: Any = None, *, note_failure=note_job_failure):
        self.client = client
        self.note_failure = note_failure

    async def claim(self, job: Mapping[str, Any] | None) -> Claim | None:
        if job is None:
            return None
        return claim_of(job)

    async def complete(self, claim: Claim) -> None:
        return None

    async def fail(self, claim: Claim, exc: BaseException) -> Outcome:
        log_exception(
            "worker.job.failed",
            exc,
            job_type=claim.job_type,
            job_id=claim.job_id,
            attempt=claim.attempt,
        )
        if self.client is not None:
            await self.note_failure(self.client)
        return Outcome(claim=claim)
