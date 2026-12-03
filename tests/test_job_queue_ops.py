"""V6-20: a dead or stuck job row is visible from `GET /api/ops/status`.

What is pinned here:

* `job_queue.queue_snapshot` counts the live states, names the newest stopped
  rows with their attempt and stop time, and measures how long the oldest queued
  and stopped rows have waited;
* a `processing` row past its lease is counted as stuck, with the seconds it has
  been stuck, because that is a reaper that is not running;
* the snapshot is read-only and best-effort: an unusable database returns
  `ok: False` instead of raising;
* `evaluate` raises `queue.dead_rows` (warning) and `queue.lease_expired`
  (critical) from that view, and says nothing when it is clean or unreadable;
* the endpoint carries the view and its alerts, so the operator does not need a
  log to see that a job stopped (R5's visibility clause);
* the same endpoint carries V6-20a's `digest.send_unknown` view for recipients
  stuck in `sending` (its own cases are in `tests/test_digest.py`).
"""

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from site_gpt.app import models
from site_gpt.app.api import ops
from site_gpt.app.core import telemetry
from site_gpt.app.db.base import Base
from site_gpt.app.db.session import get_db
from site_gpt.app.services import job_queue

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

CLEAN_REDIS = {
    "ok": True,
    "heartbeat_age_seconds": 5.0,
    "heartbeat_loops": ["queue"],
    "queue_depth": 0,
    "queue_age_seconds": None,
    "job_failures": 0,
    "durability": {"ok": True, "problems": []},
}


def _snapshot(**overrides):
    """A D8 snapshot with the queue view passed in, and nothing else alerting."""
    redis = {**CLEAN_REDIS, **overrides.pop("redis", {})}
    kwargs = {
        "db_ok": True,
        "redis": redis,
        "api": {"requests": 0, "errors_5xx": 0, "error_rate": 0.0},
        "now": NOW,
    }
    kwargs.update(overrides)
    return telemetry.build_snapshot(**kwargs)


class QueueSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite+pysqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine, tables=[models.JobQueue.__table__])
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, autocommit=False
        )
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _job(self, key="company:c1", job_type="retention", *, now=NOW):
        return job_queue.enqueue(
            self.db,
            job_type,
            key,
            {"company_id": key.split(":")[-1]},
            now=now,
        ).job

    def _dead(self, key, *, minutes=0, attempt=4):
        job = self._job(key)
        job.state = job_queue.DEAD
        job.attempt = attempt
        job.max_attempts = attempt
        job.finished_at = NOW - timedelta(minutes=minutes)
        job.not_before = None
        self.db.commit()
        return job

    def test_a_clean_queue_reports_zeroes_and_no_stopped_rows(self):
        self._job("company:c1")

        snapshot = job_queue.queue_snapshot(self.db, now=NOW)

        self.assertTrue(snapshot["ok"])
        self.assertEqual(snapshot["queued"], 1)
        self.assertEqual(snapshot["processing"], 0)
        self.assertEqual(snapshot["dead"], 0)
        self.assertEqual(snapshot["stuck"], 0)
        self.assertEqual(snapshot["dead_jobs"], [])
        self.assertEqual(snapshot["oldest_queued_age_seconds"], 0.0)

    def test_a_dead_row_is_named_with_its_attempt_and_age(self):
        self._dead("company:c1", minutes=30, attempt=4)

        snapshot = job_queue.queue_snapshot(self.db, now=NOW)

        self.assertEqual(snapshot["dead"], 1)
        self.assertEqual(snapshot["oldest_dead_age_seconds"], 1800.0)
        self.assertEqual(
            snapshot["dead_jobs"],
            [
                {
                    "id": str(self.db.query(models.JobQueue).one().id),
                    "type": "retention",
                    "natural_key": "company:c1",
                    "attempt": 4,
                    "max_attempts": 4,
                    "stopped_at": (NOW - timedelta(minutes=30)).isoformat(),
                }
            ],
        )

    def test_the_newest_stopped_rows_are_named_up_to_the_sample(self):
        for index in range(7):
            self._dead(f"company:c{index}", minutes=index)

        snapshot = job_queue.queue_snapshot(self.db, now=NOW, sample=5)

        self.assertEqual(snapshot["dead"], 7)
        self.assertEqual(len(snapshot["dead_jobs"]), 5)
        self.assertEqual(
            [row["natural_key"] for row in snapshot["dead_jobs"]],
            [f"company:c{index}" for index in range(5)],
        )

    def test_a_row_processing_past_its_lease_is_stuck(self):
        job = self._job("company:c1")
        job.state = job_queue.PROCESSING
        job.lease_owner = "worker-1"
        job.lease_expires_at = NOW - timedelta(seconds=90)
        self.db.commit()

        snapshot = job_queue.queue_snapshot(self.db, now=NOW)

        self.assertEqual(snapshot["processing"], 1)
        self.assertEqual(snapshot["stuck"], 1)
        self.assertEqual(snapshot["stuck_for_seconds"], 90.0)

    def test_a_live_lease_is_not_stuck(self):
        job = self._job("company:c1")
        job.state = job_queue.PROCESSING
        job.lease_owner = "worker-1"
        job.lease_expires_at = NOW + timedelta(minutes=10)
        self.db.commit()

        snapshot = job_queue.queue_snapshot(self.db, now=NOW)

        self.assertEqual(snapshot["processing"], 1)
        self.assertEqual(snapshot["stuck"], 0)
        self.assertIsNone(snapshot["stuck_for_seconds"])

    def test_an_unreadable_database_is_reported_not_raised(self):
        db = MagicMock()
        db.query.side_effect = RuntimeError("database is gone")

        snapshot = job_queue.queue_snapshot(db, now=NOW)

        self.assertFalse(snapshot["ok"])
        self.assertEqual(snapshot["dead"], 0)
        self.assertEqual(snapshot["dead_jobs"], [])


class QueueAlertTests(unittest.TestCase):
    def _codes(self, snapshot):
        return [alert["code"] for alert in snapshot["alerts"]]

    def test_a_dead_row_raises_a_warning_with_its_count_and_age(self):
        snapshot = _snapshot(
            queue={
                "ok": True,
                "dead": 2,
                "oldest_dead_age_seconds": 7200.0,
                "stuck": 0,
                "stuck_for_seconds": None,
            }
        )

        alerts = [a for a in snapshot["alerts"] if a["code"] == "queue.dead_rows"]

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["severity"], "warning")
        self.assertEqual(alerts[0]["evidence"]["dead"], 2)
        self.assertEqual(alerts[0]["evidence"]["oldest_dead_age_seconds"], 7200.0)

    def test_an_expired_lease_is_critical(self):
        snapshot = _snapshot(
            queue={
                "ok": True,
                "dead": 0,
                "stuck": 1,
                "stuck_for_seconds": 900.0,
            }
        )

        alerts = [a for a in snapshot["alerts"] if a["code"] == "queue.lease_expired"]

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["severity"], "critical")
        self.assertEqual(alerts[0]["evidence"]["stuck"], 1)
        self.assertEqual(alerts[0]["evidence"]["stuck_for_seconds"], 900.0)

    def test_a_clean_queue_raises_nothing(self):
        snapshot = _snapshot(
            queue={"ok": True, "dead": 0, "stuck": 0, "dead_jobs": []}
        )

        self.assertEqual(snapshot["alerts"], [])
        self.assertIn("job_queue", snapshot)

    def test_an_unreadable_queue_view_does_not_alert_twice(self):
        # The database alert already names the cause; a second, emptier queue
        # alert would only add noise.
        snapshot = _snapshot(
            db_ok=False, queue={"ok": False, "dead": 0, "stuck": 0}
        )

        self.assertEqual(self._codes(snapshot), ["api.database_unreachable"])

    def test_a_snapshot_without_the_view_still_builds(self):
        snapshot = _snapshot()

        self.assertNotIn("job_queue", snapshot)
        self.assertEqual(self._codes(snapshot), [])


class OpsStatusRouteTests(unittest.TestCase):
    """The endpoint serves the view and turns it into an alert."""

    def setUp(self):
        telemetry.reset_request_window()
        app = FastAPI()
        app.include_router(ops.router)
        db = MagicMock()
        db.execute.return_value = 1
        app.dependency_overrides[get_db] = lambda: db
        self.client = TestClient(app)

    def tearDown(self):
        telemetry.reset_request_window()

    def _get(self):
        return self.client.get(
            "/api/ops/status", headers={"X-Ops-Token": "right-token"}
        )

    def test_the_endpoint_carries_the_job_queue_state(self):
        view = {
            "ok": True,
            "queued": 3,
            "processing": 0,
            "dead": 1,
            "oldest_queued_age_seconds": 12.0,
            "oldest_dead_age_seconds": 3600.0,
            "stuck": 0,
            "stuck_for_seconds": None,
            "dead_jobs": [
                {
                    "id": "c0ffee00-0000-4000-8000-000000000000",
                    "type": "digest",
                    "natural_key": "company:c1:2026-11-24",
                    "attempt": 1,
                    "max_attempts": 1,
                    "stopped_at": "2026-11-30T11:00:00+00:00",
                }
            ],
        }
        with (
            patch.object(ops, "OPS_STATUS_TOKEN", "right-token"),
            patch.object(
                ops.telemetry, "redis_snapshot", AsyncMock(return_value=CLEAN_REDIS)
            ),
            patch.object(ops.telemetry, "fleet_window", AsyncMock(return_value={"ok": False})),
            patch.object(ops, "redis_durability", AsyncMock(return_value={"ok": True, "problems": []})),
            patch.object(
                ops.job_queue, "queue_snapshot", MagicMock(return_value=view)
            ),
        ):
            response = self._get()

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["job_queue"], view)
        alert = [a for a in body["alerts"] if a["code"] == "queue.dead_rows"][0]
        self.assertEqual(alert["evidence"]["dead"], 1)

    def test_the_endpoint_reports_a_stuck_row_as_critical(self):
        view = {
            "ok": True,
            "queued": 0,
            "processing": 1,
            "dead": 0,
            "stuck": 1,
            "stuck_for_seconds": 600.0,
            "dead_jobs": [],
        }
        with (
            patch.object(ops, "OPS_STATUS_TOKEN", "right-token"),
            patch.object(
                ops.telemetry, "redis_snapshot", AsyncMock(return_value=CLEAN_REDIS)
            ),
            patch.object(ops.telemetry, "fleet_window", AsyncMock(return_value={"ok": False})),
            patch.object(ops, "redis_durability", AsyncMock(return_value={"ok": True, "problems": []})),
            patch.object(
                ops.job_queue, "queue_snapshot", MagicMock(return_value=view)
            ),
        ):
            response = self._get()

        alerts = [a for a in response.json()["alerts"] if a["code"] == "queue.lease_expired"]
        self.assertEqual(alerts[0]["severity"], "critical")

    def test_the_endpoint_carries_the_stuck_recipient_view(self):
        view = {
            "ok": True,
            "sending": 2,
            "unknown": 1,
            "oldest_unknown_age_seconds": 25200.0,
            "threshold_seconds": 21600,
            "unknown_rows": [
                {
                    "id": "c0ffee00-0000-4000-8000-000000000001",
                    "company_id": "c0ffee00-0000-4000-8000-000000000002",
                    "period_start": "2026-11-24T00:00:00+00:00",
                    "attempt": 1,
                    "age_seconds": 25200.0,
                }
            ],
        }
        with (
            patch.object(ops, "OPS_STATUS_TOKEN", "right-token"),
            patch.object(
                ops.telemetry, "redis_snapshot", AsyncMock(return_value=CLEAN_REDIS)
            ),
            patch.object(ops.telemetry, "fleet_window", AsyncMock(return_value={"ok": False})),
            patch.object(ops, "redis_durability", AsyncMock(return_value={"ok": True, "problems": []})),
            patch.object(
                ops.job_queue,
                "queue_snapshot",
                MagicMock(return_value={"ok": True, "dead": 0, "stuck": 0}),
            ),
            patch.object(
                ops.digest, "send_unknown_snapshot", MagicMock(return_value=view)
            ),
        ):
            response = self._get()

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["digest"], view)
        alert = [a for a in body["alerts"] if a["code"] == "digest.send_unknown"][0]
        self.assertEqual(alert["evidence"]["unknown"], 1)
        self.assertEqual(body["thresholds"]["digest_send_unknown_seconds"], 21600)
        self.assertNotIn("recipient", view["unknown_rows"][0])


if __name__ == "__main__":
    unittest.main()
