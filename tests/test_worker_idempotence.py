"""V6-20 handler windows: what a redelivered job must not repeat.

The seven-scenario matrix (`scripts/v6_20_matrix/`) found three handler-side
windows this module pins:

* a redelivered `ingest` job re-crawled and re-embedded the whole site, spending
  provider calls on text whose vectors were already stored;
* an `insights` run whose provider was down settled `done` with nothing
  classified, because the service records a failed batch instead of raising;
* a `digest` period that reached nobody left only a per-recipient log line, so
  an operator could not see a whole week's mail not going out.

The handlers are the real ones; only the crawl, the message service and the
provider-bearing service are replaced.
"""

import asyncio
import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from langchain_core.documents import Document as PageDocument
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from site_gpt.app import models, worker
from site_gpt.app.db.base import Base
from site_gpt.app.services import insights

HOME = "https://example.test/"

TABLES = [
    models.Company.__table__,
    models.User.__table__,
    models.Website.__table__,
    models.WebsitePage.__table__,
    models.Document.__table__,
    models.ExtraDocument.__table__,
    models.Attachment.__table__,
    models.Embedding.__table__,
]


def _session():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine, tables=TABLES)
    return engine, sessionmaker(bind=engine)()


class IngestIdempotenceTests(unittest.TestCase):
    """An unchanged page keeps its vectors; a changed one is re-embedded."""

    def setUp(self):
        # One factory, not one session: `handle_ingest` closes the session it is
        # given, so the test seeds and reads through its own.
        self.engine, _ = _session()
        self.factory = sessionmaker(bind=self.engine)
        db = self.factory()
        company = models.Company(name="Acme")
        db.add(company)
        db.commit()
        website = models.Website(
            name="Site",
            url=HOME,
            site_map_url=HOME + "sitemap.xml",
            company_id=company.id,
            status="active",
            ingest_status="completed",
        )
        db.add(website)
        db.commit()
        document = models.Document(
            title="Home",
            content="stored text",
            url=HOME,
            website_id=website.id,
        )
        db.add(document)
        db.commit()
        self.website_id = website.id
        self.document_id = document.id
        db.close()

    def tearDown(self):
        self.engine.dispose()

    def _add_embeddings(self, content="stored text"):
        db = self.factory()
        db.add(models.Embedding(document_id=self.document_id, content=content))
        db.commit()
        db.close()

    def _run(self, page_text="stored text"):
        page = PageDocument(
            page_content=page_text, metadata={"source": HOME, "title": "Home"}
        )
        with patch.object(worker, "SessionLocal", self.factory), patch.object(
            worker, "crawl_website", return_value=[page]
        ), patch.object(worker, "ingest_document") as ingest:
            asyncio.run(worker.handle_ingest({"website_id": self.website_id}))
        return ingest

    def test_an_unchanged_page_with_stored_chunks_is_not_re_embedded(self):
        self._add_embeddings()

        ingest = self._run()

        ingest.assert_not_called()
        db = self.factory()
        try:
            self.assertEqual(
                db.get(models.Website, self.website_id).ingest_status, "completed"
            )
        finally:
            db.close()

    def test_an_unchanged_page_without_chunks_is_embedded(self):
        ingest = self._run()

        ingest.assert_called_once()
        args, _ = ingest.call_args
        self.assertEqual(args[1], self.document_id)

    def test_a_changed_page_is_re_embedded(self):
        self._add_embeddings()

        ingest = self._run(page_text="new text")

        ingest.assert_called_once()
        db = self.factory()
        try:
            self.assertEqual(db.get(models.Document, self.document_id).content, "new text")
        finally:
            db.close()

    def test_a_second_delivery_reports_the_pages_it_skipped(self):
        self._add_embeddings()
        events = []

        page = PageDocument(page_content="stored text", metadata={"source": HOME})
        with patch.object(worker, "SessionLocal", self.factory), patch.object(
            worker, "crawl_website", return_value=[page]
        ), patch.object(worker, "ingest_document"), patch.object(
            worker, "log_event", lambda event, **fields: events.append((event, fields))
        ):
            asyncio.run(worker.handle_ingest({"website_id": self.website_id}))

        completed = [fields for event, fields in events if event == "ingest.completed"]
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["pages"], 1)
        self.assertEqual(completed[0]["unchanged_pages"], 1)


class InsightsFailureTests(unittest.TestCase):
    """A total provider outage fails the job; a partial run still settles."""

    def _run(self, result):
        db = MagicMock()
        run = MagicMock(return_value=result)
        events = []
        with patch.object(worker, "SessionLocal", return_value=db), patch.object(
            worker.insights, "run_for_company", run
        ), patch.object(
            worker, "log_event", lambda event, **fields: events.append((event, fields))
        ):
            with self.assertRaises(insights.InsightsRunFailed) if result.get(
                "failed"
            ) and not result.get("completed") else _no_raise():
                asyncio.run(
                    worker.handle_insights(
                        {"type": "insights", "company_id": str(uuid4())}
                    )
                )
        db.close.assert_called_once()
        return events

    def test_a_run_that_classified_nothing_fails_the_job(self):
        events = self._run(
            {"status": "completed", "eligible": 4, "claimed": 4, "completed": 0, "failed": 4}
        )

        self.assertEqual([e for e, _ in events], ["insights.run_completed"])

    def test_a_partial_run_settles(self):
        events = self._run(
            {"status": "completed", "eligible": 4, "claimed": 4, "completed": 3, "failed": 1}
        )

        self.assertEqual([e for e, _ in events], ["insights.run_completed"])

    def test_a_run_with_nothing_to_classify_settles(self):
        self._run({"status": "skipped", "eligible": 0, "claimed": 0, "completed": 0, "failed": 0})


class DigestVisibilityTests(unittest.TestCase):
    """A period that did not reach every recipient is a warning, not a `done`."""

    def _run(self, result):
        db = MagicMock()
        events = []
        with patch.object(worker, "SessionLocal", return_value=db), patch.object(
            worker.digest, "send_period", AsyncMock(return_value=result)
        ), patch.object(
            worker, "log_event", lambda event, **fields: events.append((event, fields))
        ):
            asyncio.run(
                worker.handle_digest(
                    {
                        "type": "digest",
                        "company_id": str(uuid4()),
                        "period_start": datetime(2026, 11, 23, tzinfo=UTC).isoformat(),
                        "period_end": datetime(2026, 11, 30, tzinfo=UTC).isoformat(),
                    }
                )
            )
        return events

    def test_undelivered_recipients_are_logged_as_a_warning(self):
        events = self._run(
            {"status": "partial", "sent": 0, "pending": 2, "sending": 0, "dead": 0, "retry": True}
        )

        emitted = dict(events)
        unsent = emitted["digest.period_unsent"]
        self.assertEqual(unsent["level"], 30)  # logging.WARNING
        self.assertEqual(unsent["pending"], 2)
        self.assertEqual(unsent["sent"], 0)
        self.assertTrue(unsent["retry"])

    def test_a_fully_delivered_period_logs_no_warning(self):
        events = self._run(
            {"status": "sent", "sent": 2, "pending": 0, "sending": 0, "dead": 0}
        )

        self.assertEqual([event for event, _ in events], ["digest.period_completed"])


class _no_raise:
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


if __name__ == "__main__":
    unittest.main()
