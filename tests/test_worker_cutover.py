"""V6-20 stage 3: rows are the queue, Redis is only a wake-up nudge.

These run the real `worker()` and the real `SqlDelivery` against an in-memory
SQLite job table, so the cutover path is exercised end to end without Redis or
PostgreSQL: a row claimed with no message (a lost nudge), a nudge for a row a
producer already wrote, a legacy message drained into a row, a failed drain or
claim putting the raw message back, a handler failure left as a retry, a lease
renewed while the handler runs, and the reaper loop.
"""

import asyncio
import json
import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from site_gpt.app import models, worker
from site_gpt.app.db.base import Base
from site_gpt.app.services import job_queue
from site_gpt.app.services.delivery import NUDGE_TYPE


class _Queue:
    """The Redis surface the loop touches: `brpop`, `lpush` and telemetry keys."""

    def __init__(self, pops):
        self._pops = list(pops)
        self.calls = []
        self.pushes = []

    async def brpop(self, key, timeout=None):
        self.calls.append((key, timeout))
        if not self._pops:
            await asyncio.sleep(0)
            return None
        return self._pops.pop(0)

    async def lpush(self, key, value):
        self.pushes.append((key, value))
        return 1

    async def set(self, *args, **kwargs):
        return True

    async def incr(self, *args, **kwargs):
        return 1

    async def expire(self, *args, **kwargs):
        return True


def _raw(payload):
    return ("queue:jobs", json.dumps(payload))


class CutoverTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite+pysqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(
            self.engine, tables=[models.JobQueue.__table__]
        )
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, autocommit=False
        )
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _insert(self, payload, *, max_attempts=4):
        job = job_queue.enqueue(
            self.db,
            payload["type"],
            job_queue.natural_key_for(payload),
            payload,
            max_attempts=max_attempts,
        ).job
        return job.id

    def _run(self, pops, handlers, stop):
        queue = _Queue(pops)
        patches = [
            patch.object(worker, "SessionLocal", self.Session),
            patch.object(worker, "redis_client", queue),
            patch.object(worker, "configure_logging", MagicMock()),
            patch.object(worker, "requeue_stuck_ingests", AsyncMock()),
            patch.object(worker, "start_background_loops", lambda: []),
            patch.object(worker, "note_queue_pop", AsyncMock(return_value=True)),
            patch.object(worker, "note_job_failure", AsyncMock(return_value=1)),
            patch.object(worker, "close_client", AsyncMock(return_value=True)),
            patch.object(worker, "dispose_engine", MagicMock()),
            patch.object(worker, "_JOB_HANDLERS", handlers),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        asyncio.run(worker.worker(stop=stop))
        return queue

    def test_a_row_is_claimed_with_no_message_and_settled(self):
        # The producer's nudge was lost (or Redis was down): the poll still runs
        # the job, because the row is the job.
        self._insert({"type": "retention", "company_id": "c1"})
        stop = asyncio.Event()
        seen = []

        async def handler(data):
            seen.append(data)
            stop.set()

        queue = self._run([], {"retention": handler}, stop)

        self.assertEqual(seen[0]["company_id"], "c1")
        self.db.expire_all()
        row = self.db.query(models.JobQueue).one()
        self.assertEqual(row.state, "done")
        self.assertTrue(queue.calls)

    def test_a_nudge_claims_the_row_a_producer_already_wrote(self):
        self._insert({"type": "retention", "company_id": "c1"})
        stop = asyncio.Event()
        seen = []

        async def handler(data):
            seen.append(data)
            stop.set()

        self._run([_raw({"type": NUDGE_TYPE})], {"retention": handler}, stop)

        # The nudge carries no job; the payload the handler saw came from the row.
        self.assertEqual(seen[0]["company_id"], "c1")
        self.db.expire_all()
        self.assertEqual(self.db.query(models.JobQueue).one().state, "done")

    def test_a_legacy_message_is_requeued_when_its_drain_fails(self):
        # The pop removed the only copy: if the row cannot be written, the raw
        # message must go back so a transient database error loses nothing.
        stop = asyncio.Event()
        raw = json.dumps({"type": "insights", "company_id": "c1"})

        def failing_enqueue(*args, **kwargs):
            stop.set()
            raise RuntimeError("database is down")

        with patch.object(job_queue, "enqueue", failing_enqueue), patch.object(
            worker, "ERROR_RETRY_SECONDS", 0
        ):
            queue = self._run([("queue:jobs", raw)], {}, stop)

        self.assertEqual(queue.pushes, [("queue:jobs", raw)])
        self.db.expire_all()
        self.assertEqual(self.db.query(models.JobQueue).count(), 0)

    def test_a_legacy_message_is_requeued_when_the_claim_fails_after_draining(self):
        # The row exists, but the message is still put back: the drain is
        # idempotent (its natural key suppresses the second insert), and leaving
        # the only Redis copy dropped would be the one irreversible step.
        stop = asyncio.Event()
        raw = json.dumps({"type": "insights", "company_id": "c1"})

        def failing_claim(*args, **kwargs):
            stop.set()
            raise RuntimeError("database is down")

        with patch.object(job_queue, "claim_next", failing_claim), patch.object(
            worker, "ERROR_RETRY_SECONDS", 0
        ):
            queue = self._run([("queue:jobs", raw)], {}, stop)

        self.assertEqual(queue.pushes, [("queue:jobs", raw)])
        self.db.expire_all()
        row = self.db.query(models.JobQueue).one()
        self.assertEqual(row.state, "queued")

    def test_a_legacy_message_is_drained_into_a_row_and_run(self):
        # A message a producer pushed before the cutover (or by hand with
        # redis-cli): it must not be lost with the pop.
        stop = asyncio.Event()
        seen = []

        async def handler(data):
            seen.append(data)
            stop.set()

        self._run(
            [_raw({"type": "insights", "company_id": "c1"})],
            {"insights": handler},
            stop,
        )

        self.assertEqual(seen[0]["company_id"], "c1")
        self.db.expire_all()
        row = self.db.query(models.JobQueue).one()
        self.assertEqual(row.type, "insights")
        self.assertEqual(row.natural_key, "company:c1")
        self.assertEqual(row.state, "done")

    def test_a_raising_handler_leaves_a_retry_row(self):
        job_id = self._insert({"type": "retention", "company_id": "c1"})
        stop = asyncio.Event()

        async def handler(_data):
            stop.set()
            raise RuntimeError("purge exploded")

        self._run([], {"retention": handler}, stop)

        self.db.expire_all()
        row = self.db.get(models.JobQueue, job_id)
        self.assertEqual(row.state, "queued")
        self.assertEqual(row.attempt, 1)
        self.assertIsNotNone(row.not_before)
        self.assertIn("RuntimeError", row.last_error)

    def test_a_running_handler_renews_its_lease(self):
        job_id = self._insert({"type": "retention", "company_id": "c1"})
        stop = asyncio.Event()
        renew = MagicMock(return_value=datetime.now(UTC))

        async def handler(_data):
            await asyncio.sleep(0.06)
            stop.set()

        with patch.object(worker, "LEASE_RENEW_SECONDS", 0.01), patch.object(
            job_queue, "renew_lease", renew
        ):
            self._run([], {"retention": handler}, stop)

        self.assertGreaterEqual(renew.call_count, 1)
        self.assertEqual(renew.call_args.args[1], str(job_id))
        self.assertEqual(renew.call_args.kwargs["owner"], worker.worker_identity())

    def test_the_reaper_loop_calls_reap_expired(self):
        reaped = MagicMock(return_value=1)

        async def scenario():
            task = asyncio.create_task(worker.reaper_loop())
            await asyncio.sleep(0.03)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        with patch.object(worker, "SessionLocal", self.Session), patch.object(
            worker, "REAPER_INTERVAL_SECONDS", 0.01
        ), patch.object(job_queue, "reap_expired", reaped):
            asyncio.run(scenario())

        self.assertGreaterEqual(reaped.call_count, 1)
