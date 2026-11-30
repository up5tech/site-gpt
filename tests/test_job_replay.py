"""The D9 replay transition and its operator CLI (V6-20).

These run the real `job_queue.replay` against an in-memory SQLite job table, so
the grant is exercised without PostgreSQL: the row keeps its `attempt`, the
ceiling rises by one profile's attempt count, the delay is read clamped, the row
goes back to `queued` with `not_before = now`, one `platform_audit_logs` row
records the transition, and only a `dead` row can be replayed. `scripts/jobs.py`
is driven through its `main()` for the success, refusal and listing paths.
"""

import contextlib
import importlib.util
import io
import pathlib
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from site_gpt.app import models
from site_gpt.app.db.base import Base
from site_gpt.app.services import job_queue

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "jobs.py"


def _load_cli():
    spec = importlib.util.spec_from_file_location("jobs_cli", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _ReplayCase(unittest.TestCase):
    """An in-memory job table plus the audit table, and the fixtures both use."""

    def setUp(self):
        self.engine = create_engine(
            "sqlite+pysqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(
            self.engine,
            tables=[
                models.JobQueue.__table__,
                models.PlatformAuditLog.__table__,
            ],
        )
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, autocommit=False
        )
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _dead(
        self,
        job_type="retention",
        key="company:c1",
        payload=None,
        *,
        attempt=4,
        max_attempts=4,
    ):
        payload = payload or {"type": job_type, "company_id": "c1"}
        job = job_queue.enqueue(
            self.db, job_type, key, payload, max_attempts=max_attempts
        ).job
        job.state = job_queue.DEAD
        job.attempt = attempt
        job.max_attempts = max_attempts
        job.not_before = None
        job.finished_at = NOW
        job.last_error = "RuntimeError: purge exploded"
        self.db.commit()
        return job.id

    def _row(self, job_id):
        self.db.expire_all()
        return self.db.get(models.JobQueue, job_id)

    def _audits(self):
        self.db.expire_all()
        return self.db.query(models.PlatformAuditLog).all()

    @staticmethod
    def _naive(value):
        """SQLite drops the tzinfo; compare the instant, not the representation."""
        return value.replace(tzinfo=None) if value.tzinfo else value


class ReplayTests(_ReplayCase):
    def test_a_dead_row_returns_to_queued_with_its_attempt_kept(self):
        job_id = self._dead(attempt=4, max_attempts=4)

        result = job_queue.replay(self.db, job_id, actor_label="ops", now=NOW)
        row = self._row(job_id)

        self.assertEqual(row.state, job_queue.QUEUED)
        self.assertEqual(row.attempt, 4)
        self.assertEqual(row.max_attempts, 8)
        self.assertEqual(self._naive(row.not_before), NOW.replace(tzinfo=None))
        self.assertIsNone(row.finished_at)
        self.assertIsNone(row.lease_owner)
        self.assertEqual(row.last_error, "RuntimeError: purge exploded")
        self.assertEqual(result.previous_state, job_queue.DEAD)
        self.assertEqual(result.attempt, 4)
        self.assertEqual(result.max_attempts_before, 4)
        self.assertEqual(result.max_attempts_after, 8)

    def test_the_ceiling_rises_by_one_profile_not_by_one_attempt(self):
        # D9 8.6: max_attempts = attempt + attempts_in(profile) — 6 interactive,
        # 4 periodic, 1 for a send — so a row replayed at its limit gets the
        # profile's backoff table again instead of one try and a second death.
        cases = [
            ("ingest", "website:w1", {"type": "ingest", "website_id": "w1"}, 6, 12),
            (
                "digest",
                "company:c1:2026-11-24",
                {"company_id": "c1", "period_start": "2026-11-24"},
                1,
                2,
            ),
            ("retention", "company:c1", {"company_id": "c1"}, 4, 8),
        ]
        for job_type, key, payload, attempt, expected in cases:
            with self.subTest(job_type=job_type):
                job_id = self._dead(
                    job_type,
                    key,
                    payload,
                    attempt=attempt,
                    max_attempts=attempt,
                )
                job_queue.replay(self.db, job_id, actor_label="ops", now=NOW)
                self.assertEqual(self._row(job_id).max_attempts, expected)

    def test_a_replayed_row_retries_on_the_clamped_backoff(self):
        job_id = self._dead(attempt=4, max_attempts=4)
        job_queue.replay(self.db, job_id, actor_label="ops", now=NOW)

        claimed = job_queue.claim_next(self.db, "worker-1", now=NOW)
        self.assertEqual(claimed.id, job_id)
        failed = job_queue.fail(
            self.db, job_id, RuntimeError("still broken"), owner="worker-1", now=NOW
        )

        # 5 of the granted 8, and the fifth periodic failure reads the table's
        # last delay (2 h) rather than walking past it.
        self.assertEqual(failed.attempt, 5)
        self.assertEqual(failed.state, job_queue.QUEUED)
        row = self._row(job_id)
        self.assertEqual(row.max_attempts, 8)
        self.assertEqual(
            self._naive(row.not_before),
            (NOW + timedelta(hours=2)).replace(tzinfo=None),
        )

    def test_a_replay_writes_one_audit_row_with_the_transition(self):
        job_id = self._dead(attempt=4, max_attempts=4)

        job_queue.replay(
            self.db, job_id, actor_label="on-call SRE (OPS-12)", now=NOW
        )

        audits = self._audits()
        self.assertEqual(len(audits), 1)
        audit = audits[0]
        self.assertEqual(audit.action, "job.replay")
        self.assertEqual(audit.target_type, "job_queue")
        self.assertEqual(audit.target_id, str(job_id))
        self.assertEqual(audit.actor_label, "on-call SRE (OPS-12)")
        self.assertEqual(
            audit.detail,
            {
                "job_type": "retention",
                "natural_key": "company:c1",
                "previous_state": "dead",
                "attempt": 4,
                "max_attempts_before": 4,
                "max_attempts_after": 8,
            },
        )

    def test_commit_false_leaves_the_grant_to_the_caller(self):
        job_id = self._dead(attempt=4, max_attempts=4)

        job_queue.replay(self.db, job_id, actor_label="ops", now=NOW, commit=False)
        self.db.rollback()

        row = self._row(job_id)
        self.assertEqual(row.state, job_queue.DEAD)
        self.assertEqual(row.max_attempts, 4)
        self.assertEqual(self._audits(), [])

    def test_a_live_or_settled_row_cannot_be_replayed(self):
        queued = job_queue.enqueue(
            self.db, "retention", "company:c1", {"company_id": "c1"}
        ).job
        done = job_queue.enqueue(
            self.db, "insights", "company:c2", {"company_id": "c2"}
        ).job
        done.state = job_queue.DONE
        done.finished_at = NOW
        self.db.commit()

        for job, state in ((queued, job_queue.QUEUED), (done, job_queue.DONE)):
            with self.subTest(state=state):
                with self.assertRaises(job_queue.ReplayRefused) as caught:
                    job_queue.replay(self.db, job.id, actor_label="ops", now=NOW)
                self.assertEqual(caught.exception.state, state)
                self.assertEqual(self._row(job.id).state, state)
        self.assertEqual(self._audits(), [])

    def test_an_unknown_job_is_refused(self):
        with self.assertRaises(LookupError):
            job_queue.replay(
                self.db, "6f1c6a2e-0000-4000-8000-000000000000", actor_label="ops"
            )
        self.assertEqual(self._audits(), [])

    def test_a_replay_requires_an_actor(self):
        job_id = self._dead(attempt=4, max_attempts=4)

        with self.assertRaises(ValueError):
            job_queue.replay(self.db, job_id, actor_label="  ", now=NOW)

        self.assertEqual(self._row(job_id).state, job_queue.DEAD)
        self.assertEqual(self._audits(), [])


class CliTests(_ReplayCase):
    """`scripts/jobs.py` over the same SQLite database."""

    def setUp(self):
        super().setUp()
        self.cli = _load_cli()
        patcher = patch.object(self.cli, "SessionLocal", self.Session)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.cli.main(list(argv))
        return code, out.getvalue()

    def test_the_cli_replays_a_dead_row(self):
        job_id = self._dead(attempt=4, max_attempts=4)

        code, output = self._run(
            "replay", "--job-id", str(job_id), "--actor", "on-call SRE"
        )

        self.assertEqual(code, 0)
        self.assertIn(str(job_id), output)
        self.assertIn("attempt 4 kept", output)
        self.assertIn("max_attempts 4 -> 8", output)
        self.assertEqual(self._row(job_id).state, job_queue.QUEUED)
        self.assertEqual(len(self._audits()), 1)

    def test_the_cli_refuses_a_row_that_is_not_dead(self):
        job = job_queue.enqueue(
            self.db, "retention", "company:c1", {"company_id": "c1"}
        ).job

        code, output = self._run(
            "replay", "--job-id", str(job.id), "--actor", "on-call SRE"
        )

        self.assertEqual(code, 1)
        self.assertIn("refused", output)
        self.assertEqual(self._row(job.id).state, job_queue.QUEUED)
        self.assertEqual(self._audits(), [])

    def test_the_cli_lists_dead_rows(self):
        self._dead(attempt=4, max_attempts=4)

        code, output = self._run("dead", "--limit", "5")

        self.assertEqual(code, 0)
        self.assertIn("1 dead job(s)", output)
        self.assertIn("attempt 4/4", output)
        self.assertIn("RuntimeError: purge exploded", output)
