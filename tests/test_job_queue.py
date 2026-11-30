"""Direct PostgreSQL tests for the durable job queue (V6-20 stage 2).

These exercise the real `SELECT … FOR UPDATE SKIP LOCKED` claim and the partial
unique index, which SQLite cannot represent, so the module skips unless
`JOB_QUEUE_TEST_DATABASE_URL` names a throwaway PostgreSQL database:

    JOB_QUEUE_TEST_DATABASE_URL=postgresql+psycopg://…/job_queue_test \\
        uv run python -m unittest tests.test_job_queue -v

It creates and drops only `job_queue` in that database; do not point it at a
database whose rows you care about. Nothing here touches the worker, Redis or a
producer — the service is not wired in yet.
"""

import json
import os
import unittest
from datetime import UTC, datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from site_gpt.app import models
from site_gpt.app.services import job_queue

URL = os.getenv("JOB_QUEUE_TEST_DATABASE_URL", "").strip()
REASON = (
    "set JOB_QUEUE_TEST_DATABASE_URL to a throwaway PostgreSQL database "
    "(the claim uses FOR UPDATE SKIP LOCKED and a partial unique index)"
)

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


@unittest.skipUnless(URL.startswith("postgresql"), REASON)
class JobQueueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(URL)
        models.JobQueue.__table__.drop(cls.engine, checkfirst=True)
        models.JobQueue.__table__.create(cls.engine)
        cls.Session = sessionmaker(
            bind=cls.engine, autoflush=False, autocommit=False
        )

    @classmethod
    def tearDownClass(cls):
        models.JobQueue.__table__.drop(cls.engine, checkfirst=True)
        cls.engine.dispose()

    def setUp(self):
        self.db = self.Session()
        self.db.query(models.JobQueue).delete()
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def _enqueue(self, job_type="retention", key="company:1", *, now=NOW, **kwargs):
        return job_queue.enqueue(
            self.db, job_type, key, {"company_id": "c1"}, now=now, **kwargs
        )

    def _claim(self, *, now=NOW, db=None, owner="worker-1", commit=True):
        return job_queue.claim_next(
            db or self.db, owner, now=now, commit=commit
        )

    def _row(self, job_id):
        return self.db.get(models.JobQueue, job_id)

    # -- enqueue ---------------------------------------------------------

    def test_enqueue_inserts_a_queued_job_on_the_periodic_profile(self):
        result = self._enqueue()

        self.assertTrue(result.created)
        self.assertIsNone(result.blocked_by)
        job = result.job
        self.assertEqual(job.type, "retention")
        self.assertEqual(job.natural_key, "company:1")
        self.assertEqual(job.state, job_queue.QUEUED)
        self.assertEqual(job.attempt, 0)
        self.assertEqual(job.max_attempts, 4)
        self.assertEqual(json.loads(job.payload), {"company_id": "c1"})
        self.assertIsNone(job.lease_owner)

    def test_a_live_row_suppresses_a_second_enqueue(self):
        self._enqueue()
        second = self._enqueue()

        self.assertFalse(second.created)
        self.assertEqual(second.blocked_by, "queued")
        self.assertEqual(self.db.query(models.JobQueue).count(), 1)

    def test_a_settled_row_does_not_block_the_next_job(self):
        job = self._enqueue().job
        claimed = self._claim()
        self.assertTrue(
            job_queue.complete(self.db, claimed.id, owner="worker-1", now=NOW)
        )

        again = self._enqueue()

        self.assertTrue(again.created)
        self.assertNotEqual(again.job.id, job.id)
        self.assertEqual(self.db.query(models.JobQueue).count(), 2)

    def test_enqueue_rejects_an_empty_key(self):
        with self.assertRaises(ValueError):
            self._enqueue(key="  ")

    # -- claim -----------------------------------------------------------

    def test_claim_takes_a_due_row_under_a_lease_without_bumping_attempt(self):
        job = self._enqueue().job

        claimed = self._claim()

        self.assertEqual(claimed.id, job.id)
        self.assertEqual(claimed.state, job_queue.PROCESSING)
        self.assertEqual(claimed.lease_owner, "worker-1")
        self.assertEqual(
            claimed.lease_expires_at, NOW + job_queue.CLAIM_LEASE
        )
        self.assertEqual(claimed.attempt, 0)

    def test_claim_ignores_a_row_whose_not_before_is_in_the_future(self):
        self._enqueue(now=NOW + timedelta(minutes=5))

        self.assertIsNone(self._claim(now=NOW))
        claimed = self._claim(now=NOW + timedelta(minutes=5))
        self.assertIsNotNone(claimed)

    def test_a_second_worker_skips_the_row_a_first_worker_holds(self):
        first = self._enqueue(key="company:a", now=NOW).job
        second = self._enqueue(
            key="company:b", now=NOW + timedelta(seconds=1)
        ).job
        holder = self.Session()
        other = self.Session()
        try:
            held = self._claim(
                db=holder, owner="worker-a", now=NOW + timedelta(minutes=1),
                commit=False,
            )
            # The row is locked but uncommitted; SKIP LOCKED must take the other.
            claimed = self._claim(
                db=other, owner="worker-b", now=NOW + timedelta(minutes=1)
            )
            # Read the ids while each session still owns its instance.
            held_id, claimed_id = held.id, claimed.id
        finally:
            holder.rollback()
            holder.close()
            other.close()

        self.assertEqual(held_id, first.id)
        self.assertEqual(claimed_id, second.id)

    # -- settle ----------------------------------------------------------

    def test_complete_settles_only_a_processing_row(self):
        self._enqueue()
        claimed = self._claim()

        self.assertTrue(
            job_queue.complete(self.db, claimed.id, owner="worker-1", now=NOW)
        )
        row = self._row(claimed.id)
        self.assertEqual(row.state, job_queue.DONE)
        self.assertEqual(row.finished_at, NOW)
        self.assertIsNone(row.lease_owner)

        self.assertFalse(
            job_queue.complete(self.db, claimed.id, owner="worker-1", now=NOW)
        )

    def test_a_reaped_row_refuses_the_old_owner_after_a_new_claim(self):
        job = self._enqueue().job
        self._claim(now=NOW, owner="worker-a")
        reaped_at = NOW + job_queue.CLAIM_LEASE

        self.assertEqual(job_queue.reap_expired(self.db, now=reaped_at), 1)
        reclaimed = self._claim(now=reaped_at, owner="worker-b")
        self.assertEqual(reclaimed.id, job.id)
        self.assertEqual(reclaimed.lease_owner, "worker-b")

        # The first worker's lease was reaped and the row reclaimed; its late
        # completion and failure must both be refused.
        self.assertFalse(
            job_queue.complete(
                self.db, job.id, owner="worker-a", now=reaped_at
            )
        )
        self.assertIsNone(
            job_queue.fail(
                self.db,
                job.id,
                RuntimeError("late failure from the reaped worker"),
                owner="worker-a",
                now=reaped_at,
            )
        )

        row = self._row(job.id)
        self.assertEqual(row.state, job_queue.PROCESSING)
        self.assertEqual(row.lease_owner, "worker-b")
        self.assertEqual(row.attempt, 0)
        self.assertIsNone(row.last_error)

        self.assertTrue(
            job_queue.complete(self.db, job.id, owner="worker-b", now=reaped_at)
        )

    def test_renew_lease_extends_only_for_the_current_owner(self):
        job = self._enqueue().job
        claimed = self._claim(now=NOW, owner="worker-a")
        first_expiry = claimed.lease_expires_at

        renewed = job_queue.renew_lease(
            self.db, job.id, owner="worker-a", now=NOW + timedelta(minutes=20)
        )
        self.assertEqual(renewed, first_expiry + timedelta(minutes=20))

        self.assertIsNone(
            job_queue.renew_lease(
                self.db,
                job.id,
                owner="worker-b",
                now=NOW + timedelta(minutes=21),
            )
        )
        row = self._row(job.id)
        self.assertEqual(row.lease_owner, "worker-a")
        self.assertEqual(row.lease_expires_at, renewed)

        # The reaper honours the extended lease, not the original one.
        self.assertEqual(
            job_queue.reap_expired(self.db, now=NOW + timedelta(minutes=49)), 0
        )
        self.assertEqual(job_queue.reap_expired(self.db, now=renewed), 1)

        # Once reaped the old owner cannot renew it either.
        self.assertIsNone(
            job_queue.renew_lease(
                self.db, job.id, owner="worker-a", now=renewed
            )
        )

    # -- retry, dead and the reaper --------------------------------------

    def test_periodic_failure_backs_off_then_goes_dead(self):
        job = self._enqueue().job
        clock = NOW
        delays = (1, 15, 120)
        for index, minutes in enumerate(delays, start=1):
            claimed = self._claim(now=clock)
            result = job_queue.fail(
                self.db,
                claimed.id,
                ValueError("provider said person@example.com"),
                owner="worker-1",
                now=clock,
            )
            self.assertEqual(result.state, job_queue.QUEUED)
            self.assertEqual(result.attempt, index)
            self.assertEqual(
                result.not_before, clock + timedelta(minutes=minutes)
            )
            clock = result.not_before

        row = self._row(job.id)
        self.assertEqual(row.attempt, 3)
        self.assertIn("ValueError", row.last_error)
        self.assertNotIn("person@example.com", row.last_error)
        self.assertIn("[redacted]", row.last_error)

        claimed = self._claim(now=clock)
        result = job_queue.fail(
            self.db,
            claimed.id,
            RuntimeError("last one"),
            owner="worker-1",
            now=clock,
        )
        self.assertEqual(result.state, job_queue.DEAD)
        self.assertEqual(result.attempt, 4)
        self.assertIsNone(result.not_before)
        row = self._row(job.id)
        self.assertEqual(row.state, job_queue.DEAD)
        self.assertEqual(row.finished_at, clock)

        suppressed = self._enqueue(key="company:1")
        self.assertFalse(suppressed.created)
        self.assertEqual(suppressed.blocked_by, "dead")

    def test_ingest_uses_the_interactive_profile(self):
        job = self._enqueue(job_type="ingest", key="website:1").job
        self.assertEqual(job.max_attempts, 6)

        clock = NOW
        delays = (1, 5, 30, 120, 360)
        for index, minutes in enumerate(delays, start=1):
            claimed = self._claim(now=clock)
            result = job_queue.fail(
                self.db,
                claimed.id,
                RuntimeError("crawl"),
                owner="worker-1",
                now=clock,
            )
            self.assertEqual(result.attempt, index)
            self.assertEqual(
                result.not_before, clock + timedelta(minutes=minutes)
            )
            clock = result.not_before

        claimed = self._claim(now=clock)
        result = job_queue.fail(
            self.db,
            claimed.id,
            RuntimeError("crawl"),
            owner="worker-1",
            now=clock,
        )
        self.assertEqual(result.state, job_queue.DEAD)
        self.assertEqual(result.attempt, 6)

    def test_digest_goes_dead_on_its_first_failure(self):
        job = self._enqueue(
            job_type="digest", key="company:1:2026-11-23"
        ).job
        self.assertEqual(job.max_attempts, 1)

        claimed = self._claim()
        result = job_queue.fail(
                            self.db,
                claimed.id,
                RuntimeError("smtp"),
                owner="worker-1",
                now=NOW,
            )

        self.assertEqual(result.state, job_queue.DEAD)
        self.assertEqual(result.attempt, 1)

    def test_reap_requeues_only_expired_leases_and_keeps_attempt(self):
        job = self._enqueue().job
        claimed = self._claim(now=NOW)
        job_queue.fail(
            self.db,
            claimed.id,
            RuntimeError("boom"),
            owner="worker-1",
            now=NOW,
        )
        reclaimed = self._claim(now=NOW + timedelta(minutes=1))
        self.assertEqual(reclaimed.attempt, 1)

        self.assertEqual(
            job_queue.reap_expired(self.db, now=NOW + timedelta(minutes=10)), 0
        )
        reaped_at = reclaimed.lease_expires_at
        self.assertEqual(job_queue.reap_expired(self.db, now=reaped_at), 1)

        row = self._row(job.id)
        self.assertEqual(row.state, job_queue.QUEUED)
        self.assertEqual(row.attempt, 1)
        self.assertIsNone(row.lease_owner)
        self.assertIsNone(row.lease_expires_at)
