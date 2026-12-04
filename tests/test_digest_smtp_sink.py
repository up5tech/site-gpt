"""B9: the shipped sender, counted by a real loopback SMTP sink.

`tests/test_digest.py` patches `digest.send_email_async`, so it proves the state
machine but never that a mail actually leaves. Here the environment points
`MAIL_*` at a socket this module listens on, and neither the sender nor the
replay is patched: `send_period` and `replay_recipient` go through
`services.mail.send_email_async` → fastapi-mail → aiosmtplib unchanged, and the
sink records every delivered message and its `RCPT TO`.

Nothing leaves the machine — the sink binds `127.0.0.1` on an ephemeral port —
so this runs in the ordinary suite. The database is the same in-memory SQLite
the recipient tests use; the content is stubbed because the question here is
how many mails the shipped path delivers, not what they say.
"""

import os
import socketserver
import threading
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from site_gpt.app import models, worker
from site_gpt.app.db.base import Base
from site_gpt.app.services import digest, job_queue
from site_gpt.app.services.digest import RecipientReplayRefused

RECIPIENTS = ["owner@example.com", "manager@example.com"]
START = datetime(2026, 11, 9, tzinfo=UTC)
END = datetime(2026, 11, 16, tzinfo=UTC)

TABLES = [
    models.Company.__table__,
    models.DigestLog.__table__,
    models.DigestRecipient.__table__,
    models.PlatformAuditLog.__table__,
    # The job replay a period can be re-armed from writes one dead row here.
    models.JobQueue.__table__,
]


class CountingSink:
    """An SMTP server that accepts every message and remembers it.

    One delivery is one `DATA` block: the `RCPT TO` it was addressed to, the
    `Subject` header and the body. The conversation is the same one D-1's probe
    drove against this mail stack (2026-12-02), minus the failure modes.
    """

    def __init__(self, refuse_once=()):
        #: Addresses refused at `RCPT` once, then accepted: a real pre-`DATA`
        #: failure (D-1's `pending`) that the next digest hour can retry.
        self.refuse_once = set(refuse_once)
        self.refused: list[str] = []
        self.messages: list[dict] = []
        self.port = 0
        self._server: socketserver.ThreadingTCPServer | None = None

    def start(self) -> "CountingSink":
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                self._say("220 127.0.0.1 b9 sink")
                recipient = None
                in_data = False
                lines: list[str] = []
                while True:
                    raw = self.rfile.readline()
                    if not raw:
                        return
                    text = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if in_data:
                        if text == ".":
                            in_data = False
                            outer.messages.append(
                                {
                                    "recipient": recipient,
                                    "subject": _header(lines, "subject"),
                                    "body": "\n".join(lines),
                                }
                            )
                            recipient, lines = None, []
                            self._say("250 2.0.0 accepted")
                            continue
                        lines.append(text)
                        continue
                    verb, _, rest = text.partition(" ")
                    verb = verb.upper()
                    if verb in {"EHLO", "HELO"}:
                        self._say("250-127.0.0.1")
                        self._say("250 HELP")
                    elif verb == "RCPT":
                        recipient = rest.partition(":")[2].strip().strip("<>")
                        if recipient in outer.refuse_once:
                            outer.refuse_once.discard(recipient)
                            outer.refused.append(recipient)
                            self._say("550 5.1.1 mailbox unavailable")
                        else:
                            self._say("250 2.1.5 ok")
                    elif verb == "DATA":
                        in_data = True
                        self._say("354 end with .")
                    elif verb == "QUIT":
                        self._say("221 2.0.0 bye")
                        return
                    else:
                        self._say("250 2.0.0 ok")

            def _say(self, line: str) -> None:
                try:
                    self.wfile.write((line + "\r\n").encode())
                    self.wfile.flush()
                except OSError:
                    return

        socketserver.ThreadingTCPServer.allow_reuse_address = True
        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def recipients(self) -> list[str]:
        return [message["recipient"] for message in self.messages]


def _header(lines: list[str], name: str) -> str | None:
    prefix = f"{name}:"
    for line in lines:
        if line.lower().startswith(prefix):
            return line[len(prefix) :].strip()
    return None


class SmtpSinkTests(unittest.IsolatedAsyncioTestCase):
    """One mail per recipient on a send, one more on exactly one replay."""

    def setUp(self):
        self.engine = create_engine(
            "sqlite+pysqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine, tables=TABLES)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()
        self.company = models.Company(name="Acme")
        self.db.add(self.company)
        self.db.commit()

        self.sink = CountingSink().start()
        # `mail._email_settings()` reads the environment per call, so this wins
        # over `.env` for the send and is restored afterwards. Empty credentials
        # keep SMTP AUTH off; no TLS keeps the sink a plain socket.
        self.mail_env = patch.dict(
            os.environ,
            {
                "MAIL_SERVER": "127.0.0.1",
                "MAIL_PORT": str(self.sink.port),
                "MAIL_TLS": "false",
                "MAIL_SSL": "false",
                "MAIL_USERNAME": "",
                "MAIL_PASSWORD": "",
                "MAIL_FROM": "noreply@example.com",
                "MAIL_FROM_NAME": "SiteGPT",
            },
        )
        self.mail_env.start()

        self.payload = {
            "period_start": START.isoformat(),
            "period_end": END.isoformat(),
            "conversation_volume": 1,
            "message_count": 4,
            "new_contacts": 0,
            "feedback_up": 0,
            "feedback_down": 0,
            "top_topics": [],
            "unanswered_questions": [],
        }
        # The content is stubbed; `send_email_async` deliberately is not.
        self.content = (
            patch.object(digest, "build_digest", return_value=self.payload),
            patch.object(digest, "company_name", return_value="Acme"),
            patch.object(digest, "emit_event_async", new=AsyncMock()),
        )
        for patcher in self.content:
            patcher.start()

    def tearDown(self):
        for patcher in self.content:
            patcher.stop()
        self.mail_env.stop()
        self.sink.stop()
        self.db.close()
        self.engine.dispose()

    async def test_a_send_delivers_one_message_per_recipient(self):
        with patch.object(digest, "recipients_for", return_value=list(RECIPIENTS)):
            result = await digest.send_period(
                self.db,
                self.company.id,
                START,
                END,
                datetime.now(UTC) + timedelta(hours=1),
            )

        self.assertEqual(result["status"], "sent")
        self.assertEqual(result["sent"], len(RECIPIENTS))
        # The sink saw exactly one conversation per address, nothing more.
        self.assertEqual(sorted(self.sink.recipients()), sorted(RECIPIENTS))
        self.assertEqual(len(self.sink.messages), len(RECIPIENTS))
        for message in self.sink.messages:
            self.assertIn("weekly digest", message["subject"])
            self.assertIn(START.date().isoformat(), message["subject"])

        rows = self.db.query(models.DigestRecipient).all()
        self.assertEqual({row.state for row in rows}, {"sent"})
        # Delivered rows never keep the address.
        self.assertEqual([row.recipient for row in rows], [None, None])
        claim = self.db.query(models.DigestLog).one()
        self.assertIsNotNone(claim.sent_at)
        self.assertEqual(claim.recipient_count, len(RECIPIENTS))

    async def test_one_replay_delivers_exactly_one_more_message(self):
        claim = models.DigestLog(
            company_id=self.company.id,
            period_start=START,
            period_end=END,
            sent_at=None,
            recipient_count=0,
        )
        stuck = models.DigestRecipient(
            company_id=self.company.id,
            period_start=START,
            recipient="stuck@example.com",
            state="sending",
            attempt=1,
            last_error="phase=unknown class=SMTPReadTimeoutError",
        )
        self.db.add_all([claim, stuck])
        self.db.commit()
        row_id = stuck.id

        result = await digest.replay_recipient(
            self.db,
            row_id,
            actor="ops@example.com",
            reason="stuck after the send",
        )

        self.assertEqual(result.outcome, "sent")
        self.assertEqual(result.state_before, "sending")
        self.assertEqual(result.attempt_after, 2)
        self.assertEqual(self.sink.recipients(), ["stuck@example.com"])
        row = self.db.get(models.DigestRecipient, row_id)
        self.assertEqual((row.state, row.recipient), ("sent", None))
        # The replay was the last outstanding row, so the period is stamped.
        self.assertIsNotNone(self.db.query(models.DigestLog).one().sent_at)

        # A second replay of the now-`sent` row is refused before any send: the
        # sink stays at one message, which is the guarantee the row exists for.
        with self.assertRaises(RecipientReplayRefused):
            await digest.replay_recipient(
                self.db,
                row_id,
                actor="ops@example.com",
                reason="again",
            )
        self.assertEqual(len(self.sink.messages), 1)

    async def test_the_next_digest_hour_finishes_only_the_pending_row(self):
        """One refused `RCPT` leaves `pending`; the retry mails that row alone."""
        refused = RECIPIENTS[1]
        self.sink.refuse_once.add(refused)
        stale = datetime.now(UTC) + timedelta(hours=1)

        with patch.object(digest, "recipients_for", return_value=list(RECIPIENTS)):
            first = await digest.send_period(
                self.db, self.company.id, START, END, stale
            )
        self.db.expire_all()

        # D-1: the server's `550` on `RCPT` is provably pre-`DATA`, so the row
        # stays retryable and D-2's exit is `partial` with `retry: true`.
        self.assertEqual(first["status"], "partial")
        self.assertTrue(first["retry"])
        self.assertEqual((first["sent"], first["pending"]), (1, 1))
        self.assertEqual(self.sink.recipients(), [RECIPIENTS[0]])
        self.assertEqual(self.sink.refused, [refused])
        rows = {
            row.recipient: row
            for row in self.db.query(models.DigestRecipient).all()
        }
        self.assertEqual(rows[refused].state, "pending")
        self.assertEqual(rows[refused].attempt, 1)
        self.assertEqual(
            rows[refused].last_error, "phase=pre_data class=SMTPRecipientsRefused"
        )
        self.assertIsNone(self.db.query(models.DigestLog).one().sent_at)

        # The next digest hour takes the stale claim over and sends the one
        # `pending` row; the row that already went is not mailed again.
        with patch.object(digest, "recipients_for", return_value=list(RECIPIENTS)):
            second = await digest.send_period(
                self.db, self.company.id, START, END, stale
            )
        self.db.expire_all()

        self.assertEqual(second["status"], "sent")
        self.assertEqual(second["sent"], len(RECIPIENTS))
        self.assertEqual(self.sink.recipients(), [RECIPIENTS[0], refused])
        self.assertEqual(len(self.sink.messages), len(RECIPIENTS))
        rows = self.db.query(models.DigestRecipient).all()
        self.assertEqual({row.state for row in rows}, {"sent"})
        self.assertEqual([row.recipient for row in rows], [None, None])
        self.assertEqual(rows[0].attempt + rows[1].attempt, 3)  # one send, then two
        self.assertIsNotNone(self.db.query(models.DigestLog).one().sent_at)

    async def test_a_job_replay_does_not_re_send_rows_already_sent(self):
        """Re-arming the dead digest job must deliver nothing a second time.

        Two guards are exercised: the stamped claim refuses the period, and —
        with the claim reopened, as an operator's partial-period replay would
        leave it — the existing `sent` rows are reused and skipped.
        """
        stale = datetime.now(UTC) + timedelta(hours=1)
        with patch.object(digest, "recipients_for", return_value=list(RECIPIENTS)):
            await digest.send_period(self.db, self.company.id, START, END, stale)
        self.assertEqual(len(self.sink.messages), len(RECIPIENTS))

        payload = {
            "type": "digest",
            "company_id": str(self.company.id),
            "period_start": START.isoformat(),
            "period_end": END.isoformat(),
        }
        job = job_queue.enqueue(
            self.db, "digest", f"company:{self.company.id}:{START.date()}", payload
        ).job
        claimed = job_queue.claim_next(self.db, "worker-1", now=datetime.now(UTC))
        job_queue.fail(
            self.db,
            claimed.id,
            RuntimeError("smtp down"),
            owner="worker-1",
            now=datetime.now(UTC),
        )
        job_id = job.id
        job_queue.replay(
            self.db, job_id, actor_label="ops@example.com", now=datetime.now(UTC)
        )

        with patch.object(worker, "SessionLocal", self.Session), patch.object(
            digest, "recipients_for", return_value=list(RECIPIENTS)
        ):
            await worker.handle_digest(payload)
        self.db.expire_all()

        # The period's claim is stamped, so the replayed job sends nothing.
        self.assertEqual(len(self.sink.messages), len(RECIPIENTS))
        self.assertIsNotNone(self.db.query(models.DigestLog).one().sent_at)

        # Reopen the claim (a partial period re-armed by hand) and run it again:
        # the `sent` rows are reused, so still nothing is mailed.
        claim = self.db.query(models.DigestLog).one()
        claim.sent_at = None
        claim.updated_at = datetime.now(UTC) - timedelta(days=2)
        self.db.commit()

        with patch.object(worker, "SessionLocal", self.Session), patch.object(
            digest, "recipients_for", return_value=list(RECIPIENTS)
        ):
            await worker.handle_digest(payload)
        self.db.expire_all()

        self.assertEqual(len(self.sink.messages), len(RECIPIENTS))
        self.assertEqual(
            {row.state for row in self.db.query(models.DigestRecipient)},
            {"sent"},
        )
        self.assertEqual(
            [row.recipient for row in self.db.query(models.DigestRecipient)],
            [None, None],
        )


if __name__ == "__main__":
    unittest.main()
