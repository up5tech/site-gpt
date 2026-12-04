"""Direct PostgreSQL tests for `digest_recipients` (V6-20a, B9).

Two properties of Stage 0/Stage 1 are only real on a server: the row lock
`replay_recipient` takes with `SELECT … FOR UPDATE` before it rebuilds and
grants a send, and the `uq_digest_recipients_period_recipient` unique index that
keeps one row per recipient per period. SQLite accepts the same DDL but ignores
`FOR UPDATE` and serialises writers, so neither can be shown there.

The module skips unless `JOB_QUEUE_TEST_DATABASE_URL` names a throwaway
PostgreSQL database (the same pattern as `tests/test_job_queue.py`):

    JOB_QUEUE_TEST_DATABASE_URL=postgresql+psycopg://…/job_queue_test \\
        uv run python -m unittest tests.test_digest_recipients_postgres -v

It creates and drops `digest_recipients` and the `companies` row it depends on
in that database; do not point it at a database whose rows you care about. No
SMTP call is made — the lock test stops before the send.
"""

import asyncio
import os
import unittest
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker

from site_gpt.app import models
from site_gpt.app.db.base import Base
from site_gpt.app.services import digest

URL = os.getenv("JOB_QUEUE_TEST_DATABASE_URL", "").strip()
REASON = (
    "set JOB_QUEUE_TEST_DATABASE_URL to a throwaway PostgreSQL database "
    "(the replay takes FOR UPDATE and the unique index is the concurrency truth)"
)

PERIOD = datetime(2026, 11, 23, tzinfo=UTC)
TABLES = [models.Company.__table__, models.DigestRecipient.__table__]


@unittest.skipUnless(URL.startswith("postgresql"), REASON)
class DigestRecipientConcurrencyTests(unittest.TestCase):
    """The lock and the unique index, on the server that actually has them."""

    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(URL)
        Base.metadata.drop_all(cls.engine, tables=list(reversed(TABLES)))
        Base.metadata.create_all(cls.engine, tables=TABLES)
        cls.Session = sessionmaker(
            bind=cls.engine, autoflush=False, autocommit=False
        )

    @classmethod
    def tearDownClass(cls):
        Base.metadata.drop_all(cls.engine, tables=list(reversed(TABLES)))
        cls.engine.dispose()

    def setUp(self):
        self.db = self.Session()
        self.db.query(models.DigestRecipient).delete()
        self.db.query(models.Company).delete()
        self.db.commit()
        self.company = models.Company(name="Acme", description="", started_at=PERIOD)
        self.db.add(self.company)
        self.db.commit()
        self.company_id = self.company.id

    def tearDown(self):
        self.db.close()

    # -- helpers ---------------------------------------------------------

    def _row(self, *, recipient="owner@example.com", state="pending", **kwargs):
        row = models.DigestRecipient(
            company_id=kwargs.pop("company_id", self.company_id),
            period_start=kwargs.pop("period_start", PERIOD),
            recipient=recipient,
            state=state,
            attempt=kwargs.pop("attempt", 0),
            **kwargs,
        )
        self.db.add(row)
        self.db.commit()
        return row

    def _count(self):
        return self.db.query(models.DigestRecipient).count()

    def _state(self, row_id):
        fresh = self.Session()
        try:
            row = fresh.get(models.DigestRecipient, row_id)
            return row.state, row.attempt
        finally:
            fresh.close()

    # -- the schema ------------------------------------------------------

    def test_the_model_carries_the_unique_index_and_the_state_check(self):
        inspector = inspect(self.engine)

        unique = {
            constraint["name"]: constraint["column_names"]
            for constraint in inspector.get_unique_constraints("digest_recipients")
        }
        self.assertEqual(
            unique["uq_digest_recipients_period_recipient"],
            ["company_id", "period_start", "recipient"],
        )
        checks = {
            constraint["name"]
            for constraint in inspector.get_check_constraints("digest_recipients")
        }
        self.assertIn("ck_digest_recipients_state", checks)

    def test_the_state_check_refuses_a_value_outside_d_1(self):
        with self.assertRaises(IntegrityError):
            self._row(state="sent-but-wrong")
        self.db.rollback()

    # -- one row per recipient per period --------------------------------

    def test_a_second_row_for_one_recipient_in_a_period_is_refused(self):
        self._row()

        with self.assertRaises(IntegrityError):
            self._row()
        self.db.rollback()

        self.assertEqual(self._count(), 1)

    def test_a_losing_insert_race_hits_the_unique_index(self):
        """`_claim_recipient_rows` checks first, so the index is the real guard.

        Two workers can both read "no rows" for a period; only the index makes
        the second insert lose instead of mailing the recipient twice.
        """
        first = self.Session()
        second = self.Session()
        try:
            first.add(
                models.DigestRecipient(
                    company_id=self.company_id,
                    period_start=PERIOD,
                    recipient="owner@example.com",
                    state="pending",
                    attempt=0,
                )
            )
            first.commit()
            second.add(
                models.DigestRecipient(
                    company_id=self.company_id,
                    period_start=PERIOD,
                    recipient="owner@example.com",
                    state="pending",
                    attempt=0,
                )
            )
            with self.assertRaises(IntegrityError):
                second.commit()
            second.rollback()
        finally:
            first.close()
            second.close()

        self.assertEqual(self._count(), 1)

    def test_another_recipient_or_period_is_a_different_row(self):
        self._row()

        self._row(recipient="manager@example.com")
        self._row(period_start=PERIOD + timedelta(days=7))

        self.assertEqual(self._count(), 3)

    def test_two_companies_may_hold_the_same_address_for_the_same_period(self):
        other = models.Company(name="Other", description="", started_at=PERIOD)
        self.db.add(other)
        self.db.commit()
        self._row()

        self._row(company_id=other.id)

        self.assertEqual(self._count(), 2)

    def test_a_cleared_address_does_not_block_another_settled_row(self):
        # Settled rows clear `recipient`, and NULLs are distinct in a unique
        # index, so two `sent` rows for one period coexist.
        self._row(recipient=None, state="sent")
        self._row(recipient=None, state="sent")

        self.assertEqual(self._count(), 2)

    # -- the replay's row lock -------------------------------------------

    def test_the_replay_query_locks_the_row_against_a_second_session(self):
        row = self._row(state="sending")
        row_id = row.id
        holder = self.Session()
        other = self.Session()
        try:
            locked = (
                holder.query(models.DigestRecipient)
                .filter(models.DigestRecipient.id == row_id)
                .with_for_update()
                .one()
            )
            locked.state = "sending"
            holder.flush()  # the transaction stays open, so the lock is held

            with self.assertRaises(OperationalError):
                (
                    other.query(models.DigestRecipient)
                    .filter(models.DigestRecipient.id == row_id)
                    .with_for_update(nowait=True)
                    .one()
                )
            other.rollback()

            holder.commit()
            seen = (
                other.query(models.DigestRecipient)
                .filter(models.DigestRecipient.id == row_id)
                .with_for_update(nowait=True)
                .one()
            )
            self.assertEqual(seen.id, row_id)
        finally:
            holder.close()
            other.close()

    def test_a_replay_waits_for_a_row_another_session_holds(self):
        """The service's own query is the one that blocks, not a copy of it.

        A second session holds the row; the replay's `with_for_update()` never
        returns, so its `statement_timeout` cancels it before it can rebuild,
        write a grant or send. Without `FOR UPDATE` (SQLite) it would proceed.
        """
        row = self._row(recipient="owner@example.com", state="sending")
        row_id = row.id
        holder = self.Session()
        other = self.Session()
        try:
            (
                holder.query(models.DigestRecipient)
                .filter(models.DigestRecipient.id == row_id)
                .with_for_update()
                .one()
            )
            holder.flush()
            other.execute(text("SET statement_timeout = '250ms'"))

            with self.assertRaises(OperationalError):
                asyncio.run(
                    digest.replay_recipient(
                        other,
                        row_id,
                        actor="ops@example.com",
                        reason="stuck after the send",
                    )
                )
            other.rollback()
        finally:
            holder.rollback()
            holder.close()
            other.close()

        # The refused replay wrote nothing.
        self.assertEqual(self._state(row_id), ("sending", 0))


if __name__ == "__main__":
    unittest.main()
