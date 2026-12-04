"""Unit tests for the weekly digest (F6).

Covers the pure parts — the week window, the HTML and the claim-before-send
insert — because those are what a wrong edit would silently break: a shifted
period start makes the unique constraint stop matching, and a claim taken after
the send lets two workers mail the same week.
"""

import contextlib
import importlib.util
import io
import pathlib
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from site_gpt.app import models
from site_gpt.app.api import digest as digest_api
from site_gpt.app.core import telemetry
from site_gpt.app.db.base import Base
from site_gpt.app.schemas.digest import DigestSendResult
from site_gpt.app.services import digest, topics


def _chain(**kwargs):
    """A query chain stub. `all_value=`/`first_value=`/`count_value=` set the
    terminal method's return value."""
    chain = MagicMock()
    chain.filter.return_value = chain
    chain.join.return_value = chain
    chain.order_by.return_value = chain
    for name, value in kwargs.items():
        method = name[: -len("_value")] if name.endswith("_value") else name
        getattr(chain, method).return_value = value
    return chain


class NormalizePeriodTests(unittest.TestCase):
    def test_monday_week_containing_now(self):
        # Wednesday 2026-11-18 → the week starts Monday 2026-11-16.
        start, end = digest.normalize_period(datetime(2026, 11, 18, 15, 30, tzinfo=UTC))
        self.assertEqual(start, datetime(2026, 11, 16, tzinfo=UTC))
        self.assertEqual(end, datetime(2026, 11, 23, tzinfo=UTC))
        self.assertEqual(end - start, timedelta(days=7))

    def test_same_week_always_yields_the_same_start(self):
        # digest_log's unique constraint depends on this, not on the clock time.
        monday = digest.normalize_period(datetime(2026, 11, 16, 0, 0, tzinfo=UTC))
        sunday = digest.normalize_period(datetime(2026, 11, 22, 23, 59, tzinfo=UTC))
        self.assertEqual(monday, sunday)

    def test_naive_input_is_treated_as_utc(self):
        start, end = digest.normalize_period(datetime(2026, 11, 18, 12, 0))
        self.assertEqual(start.tzinfo, UTC)
        self.assertEqual(start, datetime(2026, 11, 16, tzinfo=UTC))

    def test_custom_day_moves_the_start(self):
        start, _ = digest.normalize_period(
            datetime(2026, 11, 18, 12, 0, tzinfo=UTC), "friday"
        )
        self.assertEqual(start.weekday(), 4)  # Friday
        self.assertEqual(start, datetime(2026, 11, 13, tzinfo=UTC))

    def test_unknown_day_falls_back_to_monday(self):
        start, _ = digest.normalize_period(
            datetime(2026, 11, 18, 12, 0, tzinfo=UTC), "notaday"
        )
        self.assertEqual(start, datetime(2026, 11, 16, tzinfo=UTC))


class PreviousPeriodTests(unittest.TestCase):
    """The digest reports a finished week — the one the topic worker builds."""

    def test_it_is_the_week_before_the_one_containing_now(self):
        start, end = digest.previous_period(
            datetime(2026, 11, 18, 15, 30, tzinfo=UTC)
        )
        self.assertEqual(start, datetime(2026, 11, 9, tzinfo=UTC))
        self.assertEqual(end, datetime(2026, 11, 16, tzinfo=UTC))
        self.assertEqual(end - start, timedelta(days=7))

    def test_every_moment_of_a_week_reports_the_same_window(self):
        monday = digest.previous_period(datetime(2026, 11, 16, 0, 0, tzinfo=UTC))
        sunday = digest.previous_period(datetime(2026, 11, 22, 23, 59, tzinfo=UTC))
        self.assertEqual(monday, sunday)

    def test_a_custom_digest_day_shifts_both_edges(self):
        start, end = digest.previous_period(
            datetime(2026, 11, 18, 12, 0, tzinfo=UTC), "friday"
        )
        self.assertEqual(start, datetime(2026, 11, 6, tzinfo=UTC))
        self.assertEqual(end, datetime(2026, 11, 13, tzinfo=UTC))

    def test_the_topic_window_uses_the_same_definition(self):
        now = datetime(2026, 11, 18, 15, 30, tzinfo=UTC)
        for day in ("monday", "friday", "sunday", "notaday"):
            with self.subTest(day=day):
                self.assertEqual(
                    topics.previous_window(now, day), digest.previous_period(now, day)
                )


class DigestEndpointPeriodTests(unittest.TestCase):
    def test_preview_and_send_now_use_the_last_complete_week(self):
        db = MagicMock()
        moment = datetime(2026, 11, 18, 15, 30, tzinfo=UTC)

        with patch.object(
            digest_api.company_settings, "value", return_value="monday"
        ), patch.object(
            digest_api, "datetime", SimpleNamespace(now=lambda tz=None: moment)
        ):
            period = digest_api._period(db, uuid4())

        self.assertEqual(period, digest.previous_period(moment, "monday"))
        self.assertEqual(period[0], datetime(2026, 11, 9, tzinfo=UTC))


class RenderDigestHtmlTests(unittest.TestCase):
    def _data(self, **overrides):
        data = {
            "company_id": str(uuid4()),
            "period_start": "2026-11-16T00:00:00+00:00",
            "period_end": "2026-11-23T00:00:00+00:00",
            "conversation_volume": 3,
            "message_count": 12,
            "new_contacts": 2,
            "feedback_up": 4,
            "feedback_down": 1,
            "top_topics": [{"term": "pricing", "count": 5}],
            "unanswered_questions": [
                {
                    "question": "Do you ship to Mars?",
                    "website_id": "w1",
                    "website_name": "Acme",
                    "session_id": "s1",
                    "asked_at": "2026-11-17T10:00:00+00:00",
                    "link": "http://app.test/?website=w1&focus=s1",
                }
            ],
        }
        data.update(overrides)
        return data

    def test_counts_and_period_dates_are_rendered(self):
        html = digest.render_digest_html(self._data(), "Acme Co")
        self.assertIn("Acme Co", html)
        self.assertIn("2026-11-16", html)
        self.assertIn("2026-11-23", html)
        self.assertIn("<strong>12</strong>", html)
        self.assertIn("👍 4 / 👎 1", html)

    def test_company_name_and_topics_are_escaped(self):
        html = digest.render_digest_html(
            self._data(top_topics=[{"term": "<script>x</script>", "count": 1}]),
            "<b>Bad & Co</b>",
        )
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("&lt;b&gt;Bad &amp; Co&lt;/b&gt;", html)

    def test_empty_state_is_stated_in_words(self):
        html = digest.render_digest_html(
            self._data(top_topics=[], unanswered_questions=[])
        )
        self.assertIn("No topics yet", html)
        self.assertIn("Every question was answered", html)

    def test_unanswered_question_links_into_the_transcript(self):
        html = digest.render_digest_html(self._data())
        self.assertIn('href="http://app.test/?website=w1&amp;focus=s1"', html)
        self.assertIn("Do you ship to Mars?", html)
        self.assertIn("(Acme)", html)

    def test_default_title_when_no_company_name(self):
        self.assertIn("Weekly digest", digest.render_digest_html(self._data()))

    def test_without_groups_the_term_list_is_unchanged(self):
        # Clustering off (the default) must render exactly what V2.1 rendered.
        self.assertIn(
            "<h3>Top topics</h3><ul><li>pricing — 5</li></ul>"
            "<h3>Questions your content could not answer</h3>",
            digest.render_digest_html(self._data()),
        )

    def test_groups_replace_the_terms_and_disclose_the_sample(self):
        html = digest.render_digest_html(
            self._data(
                topic_groups=[
                    {
                        "label": "Pricing and plans",
                        "summary": "Visitors ask what it costs.",
                        "sampled_messages": 40,
                        "eligible_messages": 50,
                    }
                ]
            )
        )
        self.assertIn("<h3>Topic groups</h3>", html)
        self.assertIn("<strong>Pricing and plans</strong>", html)
        self.assertIn("Visitors ask what it costs.", html)
        self.assertIn("Named from 40 of 50 visitor questions", html)
        self.assertNotIn("<h3>Top topics</h3>", html)

    def test_group_labels_and_summaries_are_escaped(self):
        html = digest.render_digest_html(
            self._data(
                topic_groups=[
                    {
                        "label": "<b>Prices</b>",
                        "summary": "<script>x</script>",
                        "sampled_messages": 1,
                        "eligible_messages": 1,
                    }
                ]
            )
        )
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("&lt;b&gt;Prices&lt;/b&gt;", html)


class BuildDigestTests(unittest.TestCase):
    def test_counts_topics_and_unanswered_questions(self):
        website_id = uuid4()
        asked_at = datetime(2026, 11, 17, 9, 0, tzinfo=UTC)
        messages = [
            SimpleNamespace(
                role="user",
                message="what is the pricing model?",
                session_id="s1",
                website_id=website_id,
                answered=None,
                created_at=asked_at,
            ),
            SimpleNamespace(
                role="assistant",
                message="no idea",
                session_id="s1",
                website_id=website_id,
                answered=False,
                created_at=asked_at + timedelta(seconds=5),
            ),
            SimpleNamespace(
                role="user",
                message="hello",
                session_id="s2",
                website_id=website_id,
                answered=None,
                created_at=asked_at,
            ),
        ]
        db = MagicMock()
        db.query.side_effect = [
            _chain(all_value=[(website_id, "Acme")]),
            _chain(count_value=2),  # new contacts
            _chain(count_value=3),  # feedback up
            _chain(count_value=1),  # feedback down
            # No `topic_clustering_enabled` row: the off default, so no cluster read.
            _chain(all_value=[]),
        ]

        with patch.object(digest, "_period_messages", return_value=messages):
            data = digest.build_digest(
                db,
                uuid4(),
                datetime(2026, 11, 16, tzinfo=UTC),
                datetime(2026, 11, 23, tzinfo=UTC),
            )

        self.assertEqual(data["message_count"], 3)
        self.assertEqual(data["conversation_volume"], 2)
        self.assertEqual(data["new_contacts"], 2)
        self.assertEqual(data["feedback_up"], 3)
        self.assertEqual(data["feedback_down"], 1)
        self.assertEqual([topic["term"] for topic in data["top_topics"]][0], "pricing")
        self.assertEqual(len(data["unanswered_questions"]), 1)
        self.assertEqual(
            data["unanswered_questions"][0]["question"],
            "what is the pricing model?",
        )
        self.assertEqual(data["unanswered_questions"][0]["website_name"], "Acme")


class TopicGroupTests(unittest.TestCase):
    """Named groups are an opt-in read of stored rows, never a computed topic list."""

    START = datetime(2026, 11, 9, tzinfo=UTC)  # a Monday
    END = START + timedelta(days=7)

    def _db(self, clustering: str):
        """`build_digest`'s queries in order: sites, contacts, votes, flag."""
        db = MagicMock()
        db.query.side_effect = [
            _chain(all_value=[]),  # websites
            _chain(count_value=0),  # new contacts
            _chain(count_value=0),  # feedback up
            _chain(count_value=0),  # feedback down
            _chain(all_value=[("topic_clustering_enabled", clustering)]),
        ]
        return db

    def test_flag_off_keeps_the_v21_payload(self):
        db = self._db("false")
        with patch.object(digest, "_period_messages", return_value=[]), patch.object(
            topics,
            "completed_windows",
            side_effect=AssertionError("clusters must not be read with the flag off"),
        ):
            data = digest.build_digest(db, uuid4(), self.START, self.END)

        self.assertEqual(
            list(data),
            [
                "company_id",
                "period_start",
                "period_end",
                "conversation_volume",
                "message_count",
                "new_contacts",
                "feedback_up",
                "feedback_down",
                "top_topics",
                "unanswered_questions",
            ],
        )

    def test_flag_on_reports_the_stored_groups(self):
        company_id = uuid4()
        db = self._db("true")
        cluster = SimpleNamespace(
            label="Pricing",
            summary="Visitors ask what it costs.",
            sampled_messages=40,
            eligible_messages=50,
        )
        with patch.object(digest, "_period_messages", return_value=[]), patch.object(
            topics, "completed_windows", return_value=[(self.START, [cluster])]
        ) as windows:
            data = digest.build_digest(db, company_id, self.START, self.END)

        # The gate gets the digest's own interval: no widening to whole weeks.
        windows.assert_called_once_with(db, company_id, self.START, self.END)
        self.assertEqual(
            data["topic_groups"],
            [
                {
                    "label": "Pricing",
                    "summary": "Visitors ask what it costs.",
                    "sampled_messages": 40,
                    "eligible_messages": 50,
                }
            ],
        )
        # The old field survives, so existing clients keep reading it.
        self.assertEqual(data["top_topics"], [])

    def test_flag_on_keeps_terms_unless_one_week_is_complete(self):
        cluster = SimpleNamespace(
            label="Pricing", summary=None, sampled_messages=1, eligible_messages=1
        )
        # A digest period is one week: an unaligned/missing interval and a set of
        # completed weeks both keep the term list rather than invent an aggregate.
        for windows in (None, [], [(self.START, [cluster]), (self.END, [cluster])]):
            with self.subTest(windows=windows):
                with patch.object(
                    digest, "_period_messages", return_value=[]
                ), patch.object(topics, "completed_windows", return_value=windows):
                    data = digest.build_digest(
                        self._db("true"), uuid4(), self.START, self.END
                    )

                self.assertNotIn("topic_groups", data)


class ClaimPeriodTests(unittest.TestCase):
    """The row must exist before the email goes out, so a crash cannot resend."""

    def test_first_claim_inserts_an_unsent_row(self):
        db = MagicMock()
        db.query.return_value = _chain(first_value=None)
        start = datetime(2026, 11, 16, tzinfo=UTC)
        end = datetime(2026, 11, 23, tzinfo=UTC)

        row = digest.claim_period(
            db, uuid4(), start, end, datetime.now(UTC) - timedelta(hours=1)
        )

        self.assertIsInstance(row, models.DigestLog)
        self.assertIsNone(row.sent_at)
        self.assertEqual(row.period_start, start)
        self.assertEqual(row.period_end, end)
        db.add.assert_called_once_with(row)
        db.commit.assert_called_once()

    def test_a_sent_period_is_never_claimed_again(self):
        db = MagicMock()
        db.query.return_value = _chain(
            first_value=SimpleNamespace(
                sent_at=datetime.now(UTC),
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        self.assertIsNone(
            digest.claim_period(
                db,
                uuid4(),
                datetime(2026, 11, 16, tzinfo=UTC),
                datetime(2026, 11, 23, tzinfo=UTC),
                datetime.now(UTC) - timedelta(hours=1),
            )
        )
        db.add.assert_not_called()

    def test_a_live_claim_belongs_to_its_worker(self):
        db = MagicMock()
        db.query.return_value = _chain(
            first_value=SimpleNamespace(
                sent_at=None,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        self.assertIsNone(
            digest.claim_period(
                db,
                uuid4(),
                datetime(2026, 11, 16, tzinfo=UTC),
                datetime(2026, 11, 23, tzinfo=UTC),
                datetime.now(UTC) - timedelta(hours=1),
            )
        )

    def test_a_dead_workers_claim_is_taken_over(self):
        stale = SimpleNamespace(
            sent_at=None,
            created_at=datetime.now(UTC) - timedelta(hours=5),
            updated_at=datetime.now(UTC) - timedelta(hours=5),
        )
        db = MagicMock()
        db.query.return_value = _chain(first_value=stale)

        row = digest.claim_period(
            db,
            uuid4(),
            datetime(2026, 11, 16, tzinfo=UTC),
            datetime(2026, 11, 23, tzinfo=UTC),
            datetime.now(UTC) - timedelta(hours=1),
        )

        self.assertIs(row, stale)
        self.assertGreater(stale.updated_at, datetime.now(UTC) - timedelta(minutes=1))
        db.commit.assert_called_once()


RECIPIENT_TABLES = [
    models.Company.__table__,
    models.DigestLog.__table__,
    models.DigestRecipient.__table__,
    # The Stage 1 replay writes one audit row in the grant's own commit.
    models.PlatformAuditLog.__table__,
]


def _recipient_session():
    """A real SQLite database holding the three tables the sender touches."""
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine, tables=RECIPIENT_TABLES)
    return engine, sessionmaker(bind=engine)()


class AttemptCeilingTests(unittest.IsolatedAsyncioTestCase):
    """D-2 rule (5): the pre-DATA retry stops at `SEND_ATTEMPT_CEILING` (`dead`)."""

    START = datetime(2026, 11, 9, tzinfo=UTC)
    END = datetime(2026, 11, 16, tzinfo=UTC)

    def setUp(self):
        self.engine, self.db = _recipient_session()
        self.company = models.Company(name="Acme")
        self.db.add(self.company)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _payload(self):
        return {
            "period_start": self.START.isoformat(),
            "period_end": self.END.isoformat(),
            "conversation_volume": 1,
            "message_count": 4,
            "new_contacts": 0,
            "feedback_up": 0,
            "feedback_down": 0,
            "top_topics": [],
            "unanswered_questions": [],
        }

    async def _hour(self, side_effect):
        """One digest hour: the stale claim is taken over and `pending` rows go."""
        with (
            patch.object(digest, "recipients_for", return_value=["a@test"]),
            patch.object(digest, "build_digest", return_value=self._payload()),
            patch.object(digest, "company_name", return_value="Acme"),
            patch.object(digest, "send_email_async", new=AsyncMock(side_effect=side_effect)),
            patch.object(digest, "emit_event_async", new=AsyncMock()),
        ):
            result = await digest.send_period(
                self.db,
                self.company.id,
                self.START,
                self.END,
                datetime.now(UTC) + timedelta(hours=1),
            )
        self.db.expire_all()
        return result, self.db.query(models.DigestRecipient).one()

    async def test_a_pre_data_failure_goes_dead_at_the_ceiling(self):
        from fastapi_mail.errors import ConnectionErrors

        async def refuse(recipient, subject, body):
            raise ConnectionErrors("connection refused")

        for used in range(1, digest.SEND_ATTEMPT_CEILING):
            result, row = await self._hour(refuse)
            self.assertEqual((row.state, row.attempt), ("pending", used))
            self.assertEqual(result["retry"], True)

        result, row = await self._hour(refuse)

        self.assertEqual(row.state, "dead")
        self.assertEqual(row.attempt, digest.SEND_ATTEMPT_CEILING)
        # D-1's classification still labels the failure; only the retry stops.
        self.assertEqual(row.last_error, "phase=pre_data class=ConnectionErrors")
        # No `pending` row left: D-2 settles the period and does not re-queue it.
        self.assertEqual(
            (result["status"], result["retry"], result["dead"]),
            ("partial", False, 1),
        )

    async def test_an_unknown_phase_failure_stays_sending_at_the_ceiling(self):
        # D-1 says an in-exchange failure is `sending`; nothing retries it
        # automatically at any count, so the ceiling does not turn it `dead`.
        self.db.add(
            models.DigestRecipient(
                company_id=self.company.id,
                period_start=self.START,
                recipient="a@test",
                state="pending",
                attempt=digest.SEND_ATTEMPT_CEILING - 1,
            )
        )
        self.db.commit()

        async def stall(recipient, subject, body):
            raise RuntimeError("timed out after DATA")

        result, row = await self._hour(stall)

        self.assertEqual(row.state, "sending")
        self.assertEqual(row.attempt, digest.SEND_ATTEMPT_CEILING)
        self.assertEqual(
            (result["status"], result["retry"]), ("partial", False)
        )


class PeriodSettledTests(unittest.TestCase):
    """D-2: the re-queue gate reads the recipient rows, not only the claim."""

    START = datetime(2026, 11, 9, tzinfo=UTC)

    def setUp(self):
        self.engine, self.db = _recipient_session()
        self.company = models.Company(name="Acme")
        self.db.add(self.company)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _claim(self, sent_at=None, age=timedelta(hours=5)):
        moment = datetime.now(UTC) - age
        self.db.add(
            models.DigestLog(
                company_id=self.company.id,
                period_start=self.START,
                period_end=self.START + timedelta(days=7),
                sent_at=sent_at,
                recipient_count=0,
                created_at=moment,
                updated_at=moment,
            )
        )
        self.db.commit()

    def _row(self, state):
        self.db.add(
            models.DigestRecipient(
                company_id=self.company.id,
                period_start=self.START,
                recipient=None if state == "sent" else "a@test",
                state=state,
                attempt=0,
            )
        )
        self.db.commit()

    def _settled(self, claim_age=timedelta(hours=1)):
        stale_before = datetime.now(UTC) - claim_age
        return digest.period_settled(
            self.db, self.company.id, self.START, stale_before
        )

    def test_no_row_is_unsettled(self):
        self.assertFalse(self._settled())

    def test_a_stamped_period_is_settled(self):
        self._claim(sent_at=datetime.now(UTC))
        self.assertTrue(self._settled())

    def test_rows_without_pending_are_settled_for_automation(self):
        # `sending` is the operator's work: nothing queues an automatic retry.
        self._claim()
        self._row("sent")
        self._row("sending")
        self.assertTrue(self._settled())

    def test_a_pending_row_keeps_the_period_unsent(self):
        self._claim()
        self._row("sent")
        self._row("pending")
        self.assertFalse(self._settled())

    def test_zero_rows_stay_unsettled(self):
        # D-2 rule (3): a claim without rows is recovered by the takeover.
        self._claim()
        self.assertFalse(self._settled())

    def test_a_live_claim_belongs_to_its_worker(self):
        self._claim(age=timedelta(seconds=5))
        self._row("pending")
        self.assertTrue(self._settled(claim_age=timedelta(hours=1)))


class SendPeriodStageZeroTests(unittest.IsolatedAsyncioTestCase):
    """D-2's four exits, the pre-send `sending` commit and the kept claim."""

    START = datetime(2026, 11, 9, tzinfo=UTC)
    END = datetime(2026, 11, 16, tzinfo=UTC)

    def setUp(self):
        self.engine, self.db = _recipient_session()
        self.Session = sessionmaker(bind=self.engine)
        self.company = models.Company(name="Acme")
        self.db.add(self.company)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _payload(self):
        return {
            "company_id": str(self.company.id),
            "period_start": self.START.isoformat(),
            "period_end": self.END.isoformat(),
            "conversation_volume": 1,
            "message_count": 4,
            "new_contacts": 0,
            "feedback_up": 0,
            "feedback_down": 0,
            "top_topics": [],
            "unanswered_questions": [],
        }

    async def _send(self, recipients, side_effect=None, stale_before=None):
        send = AsyncMock(side_effect=side_effect)
        emit = AsyncMock()
        with (
            patch.object(digest, "recipients_for", return_value=list(recipients)),
            patch.object(digest, "build_digest", return_value=self._payload()),
            patch.object(digest, "company_name", return_value="Acme"),
            patch.object(digest, "send_email_async", new=send),
            patch.object(digest, "emit_event_async", new=emit),
        ):
            result = await digest.send_period(
                self.db,
                self.company.id,
                self.START,
                self.END,
                stale_before or datetime.now(UTC) - timedelta(hours=1),
            )
        return result, send, emit

    def _rows(self):
        self.db.expire_all()
        return (
            self.db.query(models.DigestRecipient)
            .order_by(models.DigestRecipient.created_at)
            .all()
        )

    def _claim(self):
        self.db.expire_all()
        return self.db.query(models.DigestLog).one_or_none()

    async def test_full_delivery_stamps_the_period_and_clears_addresses(self):
        result, send, emit = await self._send(["a@test", "b@test"])

        self.assertEqual(
            {
                key: result[key]
                for key in (
                    "status",
                    "sent",
                    "recipients",
                    "pending",
                    "sending",
                    "dead",
                    "retry",
                )
            },
            {
                "status": "sent",
                "sent": 2,
                "recipients": 2,
                "pending": 0,
                "sending": 0,
                "dead": 0,
                "retry": False,
            },
        )
        self.assertEqual(send.await_count, 2)
        for row in self._rows():
            self.assertEqual(row.state, "sent")
            self.assertIsNone(row.recipient)
            self.assertEqual(row.attempt, 1)
        claim = self._claim()
        self.assertIsNotNone(claim.sent_at)
        self.assertEqual(claim.recipient_count, 2)
        emit.assert_awaited_once()
        # The HTTP body keeps every number the status explains.
        body = DigestSendResult.model_validate(result)
        self.assertEqual((body.sent, body.pending, body.retry), (2, 0, False))

    async def test_sending_is_committed_before_the_smtp_call(self):
        seen = []

        def observe(recipient, subject, body):
            session = self.Session()
            try:
                row = session.query(models.DigestRecipient).one()
                seen.append((row.state, row.attempt, row.recipient))
            finally:
                session.close()

        await self._send(["a@test"], side_effect=observe)

        self.assertEqual(seen, [("sending", 1, "a@test")])

    async def test_pre_data_failure_leaves_pending_for_the_next_hour(self):
        from fastapi_mail.errors import ConnectionErrors

        async def deliver(recipient, subject, body):
            if recipient == "b@test":
                raise ConnectionErrors("connection refused")

        result, _, emit = await self._send(
            ["a@test", "b@test"], side_effect=deliver
        )

        self.assertEqual(result["status"], "partial")
        self.assertTrue(result["retry"])
        self.assertEqual((result["sent"], result["pending"]), (1, 1))
        rows = {row.state: row for row in self._rows()}
        self.assertIsNone(rows["sent"].recipient)
        self.assertEqual(rows["pending"].recipient, "b@test")
        self.assertEqual(
            rows["pending"].last_error, "phase=pre_data class=ConnectionErrors"
        )
        # The kept claim is what lets the next digest hour finish the row.
        self.assertIsNone(self._claim().sent_at)
        emit.assert_not_awaited()

    async def test_unknown_failure_leaves_sending_and_needs_an_operator(self):
        async def deliver(recipient, subject, body):
            raise RuntimeError("timed out")

        result, _, emit = await self._send(["a@test"], side_effect=deliver)

        self.assertEqual(
            (result["status"], result["retry"], result["sending"]),
            ("partial", False, 1),
        )
        row = self._rows()[0]
        self.assertEqual(row.state, "sending")
        self.assertEqual(row.last_error, "phase=unknown class=RuntimeError")
        self.assertIsNone(self._claim().sent_at)
        emit.assert_not_awaited()

    async def test_zero_recipients_releases_the_claim_and_writes_no_rows(self):
        result, send, emit = await self._send([])

        self.assertEqual(
            (result["status"], result["recipients"], result["retry"]),
            ("skipped", 0, False),
        )
        self.assertEqual(result["reason"], "no recipients configured")
        self.assertEqual(self.db.query(models.DigestLog).count(), 0)
        self.assertEqual(self.db.query(models.DigestRecipient).count(), 0)
        send.assert_not_awaited()
        emit.assert_not_awaited()

    async def test_every_send_failing_keeps_the_claim(self):
        async def deliver(recipient, subject, body):
            raise RuntimeError("provider down")

        result, _, _ = await self._send(
            ["a@test", "b@test"], side_effect=deliver
        )

        self.assertEqual(result["status"], "partial")
        self.assertFalse(result["retry"])
        self.assertEqual(self.db.query(models.DigestRecipient).count(), 2)
        self.assertEqual(self.db.query(models.DigestLog).count(), 1)

    async def test_a_kept_claim_stops_a_second_run(self):
        async def deliver(recipient, subject, body):
            raise RuntimeError("provider down")

        await self._send(["a@test"], side_effect=deliver)
        result, send, _ = await self._send(["a@test"])

        self.assertEqual(result["status"], "skipped")
        send.assert_not_awaited()

    async def test_a_takeover_reuses_rows_and_sends_only_pending(self):
        stale = datetime.now(UTC) - timedelta(hours=5)
        self.db.add(
            models.DigestLog(
                company_id=self.company.id,
                period_start=self.START,
                period_end=self.END,
                sent_at=None,
                recipient_count=0,
                created_at=stale,
                updated_at=stale,
            )
        )
        self.db.add_all(
            [
                models.DigestRecipient(
                    company_id=self.company.id,
                    period_start=self.START,
                    recipient=None,
                    state="sent",
                    attempt=1,
                ),
                models.DigestRecipient(
                    company_id=self.company.id,
                    period_start=self.START,
                    recipient="b@test",
                    state="pending",
                    attempt=0,
                ),
            ]
        )
        self.db.commit()

        result, send, _ = await self._send(["a@test", "b@test"])

        self.assertEqual((result["status"], result["sent"]), ("sent", 2))
        self.assertEqual(send.await_count, 1)
        self.assertEqual(send.await_args.args[0], "b@test")
        self.assertEqual(self.db.query(models.DigestRecipient).count(), 2)


class RecipientReplayTests(unittest.IsolatedAsyncioTestCase):
    """Stage 1: one row replayed, the grant audited before the send, the period
    completed when it delivers the last outstanding row (D-2/D-3)."""

    START = datetime(2026, 11, 9, tzinfo=UTC)
    END = datetime(2026, 11, 16, tzinfo=UTC)

    def setUp(self):
        self.engine, self.db = _recipient_session()
        self.Session = sessionmaker(bind=self.engine)
        self.company = models.Company(name="Acme")
        self.db.add(self.company)
        self.db.commit()
        self.db.add(
            models.DigestLog(
                company_id=self.company.id,
                period_start=self.START,
                period_end=self.END,
                sent_at=None,
                recipient_count=0,
            )
        )
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _payload(self):
        return {
            "company_id": str(self.company.id),
            "period_start": self.START.isoformat(),
            "period_end": self.END.isoformat(),
            "conversation_volume": 1,
            "message_count": 4,
            "new_contacts": 0,
            "feedback_up": 0,
            "feedback_down": 0,
            "top_topics": [],
            "unanswered_questions": [],
        }

    def _row(self, state="sending", address="a@test", attempt=1):
        row = models.DigestRecipient(
            company_id=self.company.id,
            period_start=self.START,
            recipient=None if state == "sent" else address,
            state=state,
            attempt=attempt,
        )
        self.db.add(row)
        self.db.commit()
        return row

    async def _replay(self, row_id, side_effect=None, **kwargs):
        send = AsyncMock(side_effect=side_effect)
        emit = AsyncMock()
        with (
            patch.object(digest, "build_digest", return_value=self._payload()),
            patch.object(digest, "company_name", return_value="Acme"),
            patch.object(digest, "send_email_async", new=send),
            patch.object(digest, "emit_event_async", new=emit),
        ):
            result = await digest.replay_recipient(
                self.db, row_id, actor="on-call SRE (OPS-12)", **kwargs
            )
        return result, send, emit

    def _rows(self):
        self.db.expire_all()
        return self.db.query(models.DigestRecipient).all()

    def _claim(self):
        self.db.expire_all()
        return self.db.query(models.DigestLog).one()

    def _audits(self):
        self.db.expire_all()
        return self.db.query(models.PlatformAuditLog).all()

    async def test_a_sending_row_is_sent_once_and_completes_the_period(self):
        done = self._row("sent", attempt=1)
        stuck = self._row("sending", "b@test", attempt=1)

        result, send, emit = await self._replay(stuck.id)

        self.assertEqual((result.outcome, result.period_completed), ("sent", True))
        self.assertEqual((result.state_before, result.attempt_after), ("sending", 2))
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args[0], "b@test")
        self.assertIn("weekly digest", send.await_args.args[1])
        self.assertIn("Acme", send.await_args.args[2])
        row = self.db.get(models.DigestRecipient, stuck.id)
        self.assertEqual(row.state, "sent")
        self.assertIsNone(row.recipient)
        self.assertEqual(row.attempt, 2)
        claim = self._claim()
        self.assertIsNotNone(claim.sent_at)
        self.assertEqual(claim.recipient_count, 2)
        emit.assert_awaited_once()
        self.assertEqual(emit.await_args.args[1], self.company.id)
        self.assertEqual(emit.await_args.args[2], "digest.generated")
        self.assertEqual(emit.await_args.args[3]["recipients"], 2)
        self.assertEqual(self.db.get(models.DigestRecipient, done.id).state, "sent")

    async def test_the_period_stamp_uses_the_replay_clock(self):
        # One invocation carries one "now": the flip, the audit row and the
        # period stamp must not disagree because the wall clock moved.
        self._row("sent", attempt=1)
        stuck = self._row("sending", "b@test", attempt=1)
        clock = self.START + timedelta(days=2, hours=3)

        result, _, _ = await self._replay(stuck.id, now=clock)

        self.assertTrue(result.period_completed)
        stamp = self._claim().sent_at
        self.assertIsNotNone(stamp)
        self.assertEqual(stamp.replace(tzinfo=None), clock.replace(tzinfo=None))

    async def test_the_grant_and_its_audit_row_commit_before_the_send(self):
        stuck = self._row("sending", "b@test", attempt=1)
        seen = []

        def observe(recipient, subject, body):
            session = self.Session()
            try:
                row = session.query(models.DigestRecipient).one()
                audits = session.query(models.PlatformAuditLog).all()
                seen.append(
                    (row.state, row.attempt, len(audits), audits[0].action)
                )
            finally:
                session.close()

        await self._replay(stuck.id, side_effect=observe)

        # Committed, not merely flushed: a crash here still leaves the grant.
        self.assertEqual(
            seen, [("sending", 2, 1, "digest.recipient.replay")]
        )

    async def test_the_audit_names_the_row_and_never_the_address(self):
        stuck = self._row("sending", "b@test", attempt=3)

        await self._replay(stuck.id, reason="OPS-12: provider outage cleared")

        audits = self._audits()
        self.assertEqual(len(audits), 1)
        audit = audits[0]
        self.assertEqual(audit.action, "digest.recipient.replay")
        self.assertEqual(audit.target_type, "digest_recipients")
        self.assertEqual(audit.target_id, str(stuck.id))
        self.assertEqual(audit.actor_label, "on-call SRE (OPS-12)")
        detail = audit.detail
        self.assertEqual(detail["state_before"], "sending")
        self.assertEqual((detail["attempt_before"], detail["attempt_after"]), (3, 4))
        self.assertTrue(detail["rebuilt"])
        self.assertEqual(detail["outcome"], "granted")
        self.assertEqual(detail["reason"], "OPS-12: provider outage cleared")
        self.assertNotIn("b@test", str(detail))

    async def test_a_failure_leaves_the_state_d1_gives_and_one_audit_row(self):
        stuck = self._row("sending", "b@test", attempt=1)

        async def deliver(recipient, subject, body):
            raise RuntimeError("timed out after DATA")

        result, _, emit = await self._replay(stuck.id, side_effect=deliver)

        self.assertEqual((result.outcome, result.period_completed), ("sending", False))
        row = self.db.get(models.DigestRecipient, stuck.id)
        self.assertEqual(row.state, "sending")
        self.assertEqual(row.last_error, "phase=unknown class=RuntimeError")
        self.assertEqual(row.attempt, 2)
        self.assertIsNone(self._claim().sent_at)
        emit.assert_not_awaited()
        # The grant is the audit row; the outcome is not written back into it.
        self.assertEqual(len(self._audits()), 1)

    async def test_a_pre_data_failure_leaves_the_row_pending(self):
        from fastapi_mail.errors import ConnectionErrors

        stuck = self._row("sending", "b@test", attempt=1)

        async def deliver(recipient, subject, body):
            raise ConnectionErrors("connection refused")

        result, _, _ = await self._replay(stuck.id, side_effect=deliver)

        self.assertEqual(result.outcome, "pending")
        row = self.db.get(models.DigestRecipient, stuck.id)
        self.assertEqual(row.state, "pending")
        self.assertEqual(row.last_error, "phase=pre_data class=ConnectionErrors")

    async def test_a_pending_or_sent_row_is_refused_without_a_write(self):
        pending = self._row("pending", "a@test", attempt=0)
        sent = self._row("sent", attempt=1)

        for row, state in ((pending, "pending"), (sent, "sent")):
            with self.subTest(state=state):
                with self.assertRaises(digest.RecipientReplayRefused) as caught:
                    await self._replay(row.id)
                self.assertEqual(caught.exception.state, state)
                self.assertEqual(
                    self.db.get(models.DigestRecipient, row.id).state, state
                )
        self.assertEqual(self._audits(), [])

    async def test_a_missing_row_and_an_expired_period_are_refused(self):
        with self.assertRaises(LookupError):
            await self._replay(uuid4())

        stuck = self._row("sending", "b@test", attempt=1)
        with self.assertRaises(digest.RecipientReplayRefused) as caught:
            await self._replay(
                stuck.id, now=self.START + timedelta(days=31)
            )
        self.assertIn("DELIVERY_RETENTION_DAYS", caught.exception.reason)
        self.assertEqual(
            self.db.get(models.DigestRecipient, stuck.id).state, "sending"
        )
        self.assertEqual(self._audits(), [])

    async def test_a_dead_row_needs_a_reason(self):
        dead = self._row("dead", "b@test", attempt=4)

        with self.assertRaises(ValueError):
            await self._replay(dead.id)
        self.assertEqual(self.db.get(models.DigestRecipient, dead.id).state, "dead")
        self.assertEqual(self._audits(), [])

        result, send, _ = await self._replay(dead.id, reason="OPS-12 restored")
        self.assertEqual(result.outcome, "sent")
        self.assertEqual(result.attempt_before, 4)
        self.assertEqual(result.attempt_after, 5)
        send.assert_awaited_once()

    async def test_a_replay_requires_an_actor(self):
        stuck = self._row("sending", "b@test", attempt=1)

        with self.assertRaises(ValueError):
            await digest.replay_recipient(self.db, stuck.id, actor="  ")

        self.assertEqual(
            self.db.get(models.DigestRecipient, stuck.id).state, "sending"
        )
        self.assertEqual(self._audits(), [])

    async def test_a_period_with_a_pending_row_is_not_stamped(self):
        self._row("sent", attempt=1)
        self._row("pending", "c@test", attempt=0)
        stuck = self._row("sending", "b@test", attempt=1)

        result, _, emit = await self._replay(stuck.id)

        self.assertFalse(result.period_completed)
        self.assertIsNone(self._claim().sent_at)
        emit.assert_not_awaited()


_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "jobs.py"


def _load_cli():
    spec = importlib.util.spec_from_file_location("jobs_cli_digest", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DigestSendUnknownTests(unittest.TestCase):
    """Stage 0, item 5: `digest.send_unknown` counts stuck `sending` rows.

    `sending` is the normal state of a row while its SMTP call runs, so only
    rows older than `SEND_UNKNOWN_AFTER` are the detected loss an operator
    replays — and the view never carries an address.
    """

    NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

    def setUp(self):
        self.engine, self.db = _recipient_session()
        self.company = models.Company(name="Acme")
        self.db.add(self.company)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _row(
        self, state, *, hours_ago, address="b@test", attempt=1, period_start=None
    ):
        row = models.DigestRecipient(
            company_id=self.company.id,
            period_start=period_start or datetime(2026, 11, 30, tzinfo=UTC),
            recipient=None if state == "sent" else address,
            state=state,
            attempt=attempt,
        )
        self.db.add(row)
        self.db.commit()
        # `updated_at` is set on insert; backdate it to the pre-send flip.
        row.updated_at = self.NOW - timedelta(hours=hours_ago)
        self.db.commit()
        return row

    def test_only_sending_rows_past_the_threshold_are_unknown(self):
        self._row("sending", hours_ago=7, address="old@test")
        self._row("sending", hours_ago=1, address="fresh@test")
        self._row("pending", hours_ago=9, address="p@test")
        self._row("sent", hours_ago=9)
        self._row(
            "dead",
            hours_ago=9,
            address="d@test",
            period_start=self.NOW - timedelta(days=3),
        )

        view = digest.send_unknown_snapshot(self.db, now=self.NOW)

        self.assertTrue(view["ok"])
        self.assertEqual(view["sending"], 2)
        self.assertEqual(view["unknown"], 1)
        self.assertEqual(view["threshold_seconds"], 6 * 3600)
        self.assertEqual(view["oldest_unknown_age_seconds"], 7 * 3600)
        # A dead row is not part of `unknown` (it is not in flight at all) but
        # it is counted, because nothing will send it again — aged by its
        # period, not by when its last attempt failed.
        self.assertEqual(view["dead"], 1)
        self.assertEqual(view["oldest_dead_period_age_seconds"], 3 * 86400)

    def test_a_dead_rows_age_is_its_period_not_its_last_attempt(self):
        # The row died one hour ago, but the report it carries is three weeks
        # old and close to falling out of the replay window: that is the clock
        # an operator decides on, so `updated_at` must not set it.
        self._row(
            "dead",
            hours_ago=1,
            address="stale@test",
            period_start=self.NOW - timedelta(days=21),
        )
        # A newer dead row with a fresher period does not become the oldest.
        self._row(
            "dead",
            hours_ago=48,
            address="newer@test",
            period_start=self.NOW - timedelta(days=2),
        )

        view = digest.send_unknown_snapshot(self.db, now=self.NOW)

        self.assertEqual(view["dead"], 2)
        self.assertEqual(view["oldest_dead_period_age_seconds"], 21 * 86400)
        # The `sending` clock is unchanged: there `updated_at` is the question.
        self.assertIsNone(view["oldest_unknown_age_seconds"])

    def test_the_oldest_rows_are_named_without_the_address(self):
        oldest = self._row("sending", hours_ago=9, address="a@test", attempt=2)
        next_one = self._row("sending", hours_ago=7, address="b@test", attempt=3)
        self._row("sending", hours_ago=6.5, address="c@test")

        view = digest.send_unknown_snapshot(self.db, now=self.NOW, sample=2)

        self.assertEqual(view["unknown"], 3)
        self.assertEqual(
            [
                (row["id"], row["attempt"], row["age_seconds"])
                for row in view["unknown_rows"]
            ],
            [
                (str(oldest.id), 2, 9 * 3600.0),
                (str(next_one.id), 3, 7 * 3600.0),
            ],
        )
        self.assertNotIn("a@test", str(view))

    def test_rows_past_the_replay_window_are_silent_not_counted(self):
        # Nothing purges `digest_recipients` (B4) and replay refuses a period
        # past `DELIVERY_RETENTION_DAYS`, so a row that old must not page.
        self._row("sending", hours_ago=7, address="inside@test", attempt=2)
        self._row(
            "sending",
            hours_ago=7,
            address="outside@test",
            attempt=5,
            period_start=self.NOW - timedelta(days=40),
        )
        self._row(
            "dead",
            hours_ago=7,
            address="dead-outside@test",
            period_start=self.NOW - timedelta(days=45),
        )

        view = digest.send_unknown_snapshot(self.db, now=self.NOW)

        self.assertEqual(view["replay_window_days"], digest.DELIVERY_RETENTION_DAYS)
        self.assertEqual(view["sending"], 1)
        self.assertEqual(view["unknown"], 1)
        self.assertEqual([row["attempt"] for row in view["unknown_rows"]], [2])
        self.assertEqual(view["dead"], 0)
        self.assertIsNone(view["oldest_dead_period_age_seconds"])

    def test_an_unreadable_database_is_reported_not_raised(self):
        db = MagicMock()
        db.query.side_effect = RuntimeError("database is gone")

        view = digest.send_unknown_snapshot(db, now=self.NOW)

        self.assertFalse(view["ok"])
        self.assertEqual(view["unknown"], 0)
        self.assertEqual(view["unknown_rows"], [])


class DigestSendUnknownAlertTests(unittest.TestCase):
    NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

    def _snapshot(self, view):
        return telemetry.build_snapshot(
            db_ok=True,
            redis={
                "ok": True,
                "heartbeat_age_seconds": 5.0,
                "heartbeat_loops": ["queue"],
                "queue_depth": 0,
                "queue_age_seconds": None,
                "job_failures": 0,
                "workers": [],
                "workers_live": 0,
                "durability": {"ok": True, "problems": []},
            },
            api={"requests": 0, "errors_5xx": 0, "error_rate": 0.0},
            digest=view,
            now=self.NOW,
        )

    def _codes(self, snapshot):
        return [alert["code"] for alert in snapshot["alerts"]]

    def test_a_stuck_recipient_raises_one_warning_with_its_age(self):
        snapshot = self._snapshot(
            {
                "ok": True,
                "sending": 3,
                "unknown": 2,
                "oldest_unknown_age_seconds": 32400.0,
                "threshold_seconds": 21600,
                "unknown_rows": [],
            }
        )

        alerts = [
            alert
            for alert in snapshot["alerts"]
            if alert["code"] == "digest.send_unknown"
        ]

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["severity"], "warning")
        self.assertEqual(alerts[0]["evidence"]["unknown"], 2)
        self.assertEqual(
            alerts[0]["evidence"]["oldest_unknown_age_seconds"], 32400.0
        )
        self.assertEqual(alerts[0]["evidence"]["threshold_seconds"], 21600)
        self.assertEqual(
            snapshot["thresholds"]["digest_send_unknown_seconds"], 21600
        )

    def test_a_dead_recipient_raises_its_own_warning(self):
        snapshot = self._snapshot(
            {
                "ok": True,
                "sending": 0,
                "unknown": 0,
                "oldest_unknown_age_seconds": None,
                "threshold_seconds": 21600,
                "unknown_rows": [],
                "dead": 1,
                "oldest_dead_period_age_seconds": 3600.0,
            }
        )

        alerts = [
            alert
            for alert in snapshot["alerts"]
            if alert["code"] == "digest.dead_recipients"
        ]

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["severity"], "warning")
        self.assertEqual(alerts[0]["evidence"]["dead"], 1)
        self.assertEqual(
            alerts[0]["evidence"]["oldest_dead_period_age_seconds"], 3600.0
        )

    def test_in_flight_sends_and_an_unreadable_view_do_not_alert(self):
        for view in (
            {
                "ok": True,
                "sending": 4,
                "unknown": 0,
                "oldest_unknown_age_seconds": None,
                "threshold_seconds": 21600,
                "unknown_rows": [],
            },
            {"ok": False, "sending": 0, "unknown": 0, "unknown_rows": []},
        ):
            with self.subTest(view=view):
                self.assertEqual(self._codes(self._snapshot(view)), [])

    def test_a_snapshot_without_the_view_still_builds(self):
        snapshot = telemetry.build_snapshot(
            db_ok=True,
            redis={"ok": False},
            api={"requests": 0, "errors_5xx": 0, "error_rate": 0.0},
            now=self.NOW,
        )

        self.assertNotIn("digest", snapshot)
        self.assertNotIn("digest_send_unknown_seconds", snapshot["thresholds"])


class RecipientReplayCliTests(unittest.TestCase):
    """`scripts/jobs.py recipients|replay-recipient` over SQLite."""

    START = datetime(2026, 11, 9, tzinfo=UTC)
    END = datetime(2026, 11, 16, tzinfo=UTC)

    def setUp(self):
        self.engine, self.db = _recipient_session()
        self.Session = sessionmaker(bind=self.engine)
        self.company = models.Company(name="Acme")
        self.db.add(self.company)
        self.db.commit()
        self.db.add(
            models.DigestLog(
                company_id=self.company.id,
                period_start=self.START,
                period_end=self.END,
                sent_at=None,
                recipient_count=0,
            )
        )
        self.db.commit()
        self.cli = _load_cli()
        patcher = patch.object(self.cli, "SessionLocal", self.Session)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _row(self, state="sending", address="b@test", attempt=1):
        row = models.DigestRecipient(
            company_id=self.company.id,
            period_start=self.START,
            recipient=None if state == "sent" else address,
            state=state,
            attempt=attempt,
        )
        self.db.add(row)
        self.db.commit()
        return row

    def _run(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.cli.main(list(argv))
        return code, out.getvalue()

    def test_the_cli_lists_a_stuck_row_and_prints_its_address(self):
        row = self._row("sending", "b@test")

        code, output = self._run("recipients", "--state", "sending")

        self.assertEqual(code, 0)
        self.assertIn("1 digest recipient row(s)", output)
        self.assertIn(str(row.id), output)
        self.assertIn("b@test", output)
        self.assertIn("attempt 1", output)

    def test_the_cli_replays_a_sending_row_and_completes_the_period(self):
        self._row("sent", attempt=1)
        stuck = self._row("sending", "b@test")
        send = AsyncMock()

        with (
            patch.object(
                digest,
                "build_digest",
                return_value={
                    "period_start": self.START.isoformat(),
                    "period_end": self.END.isoformat(),
                    "conversation_volume": 0,
                    "message_count": 0,
                    "new_contacts": 0,
                    "feedback_up": 0,
                    "feedback_down": 0,
                    "top_topics": [],
                    "unanswered_questions": [],
                },
            ),
            patch.object(digest, "company_name", return_value="Acme"),
            patch.object(digest, "send_email_async", new=send),
            patch.object(digest, "emit_event_async", new=AsyncMock()),
        ):
            code, output = self._run(
                "replay-recipient",
                "--row-id",
                str(stuck.id),
                "--actor",
                "on-call SRE",
                "--reason",
                "OPS-12",
            )

        self.assertEqual(code, 0)
        self.assertIn("sending -> sent", output)
        self.assertIn("period completed", output)
        send.assert_awaited_once()

    def test_the_cli_requires_a_reason_and_refuses_pending(self):
        pending = self._row("pending", "a@test", attempt=0)
        dead = self._row("dead", "b@test", attempt=4)

        # Every replay is reasoned, not only a `dead` row: D-3 records the
        # operator's judgment in the audit, so the CLI cannot let it default.
        code, output = self._run(
            "replay-recipient",
            "--row-id",
            str(pending.id),
            "--actor",
            "ops",
            "--reason",
            "OPS-12",
        )
        self.assertEqual(code, 1)
        self.assertIn("refused", output)
        self.assertEqual(
            self.db.get(models.DigestRecipient, pending.id).state, "pending"
        )

        # Omitting it is the parser's refusal, before a session is opened.
        err = io.StringIO()
        with (
            contextlib.redirect_stderr(err),
            self.assertRaises(SystemExit) as caught,
        ):
            self.cli.main(
                ["replay-recipient", "--row-id", str(dead.id), "--actor", "ops"]
            )
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("--reason", err.getvalue())
        self.assertEqual(self.db.get(models.DigestRecipient, dead.id).state, "dead")
        self.assertEqual(
            self.db.query(models.PlatformAuditLog).count(), 0
        )


if __name__ == "__main__":
    unittest.main()
