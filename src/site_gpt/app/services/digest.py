"""Weekly digest and analytics (F6).

Every number is company-scoped through `Website` and computed with plain SQL
plus `collections.Counter`: no LLM call and no new dependency, so the same week
always produces the same report and a preview is cheap enough to render on
demand.

Delivery is at-most-once, recorded per recipient (V6-20a, D1/D2). The
`digest_log` row is inserted *before* the email is sent (with `sent_at` NULL), so
a crash, a retry or a second worker finds the claim and does not start a second
send. Each recipient then gets a `digest_recipients` row: `pending`, committed to
`sending` before the SMTP call, and `sent` with the address cleared only once the
server accepted — so a crash after acceptance leaves `sending`, never a silent
re-send. `sent_at` is stamped only when every row is `sent`; a claim still
unsent after the stale window belongs to a dead worker and can be taken over.

Named topic groups (V3 F2) are read back from `topic_clusters`, never computed
here: the worker already spent the embedding and naming calls, so rendering a
digest stays a pure database read. They are only reported when the requested
interval is exactly a whole number of digest weeks whose runs all completed;
otherwise the term counts stay the answer. See `_topic_groups`.
"""

import html
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from site_gpt.app import models
from site_gpt.app.core.config import DELIVERY_RETENTION_DAYS, FRONTEND_URL
from site_gpt.app.services import company_settings, platform
from site_gpt.app.services.integrations import emit_event_async
from site_gpt.app.services.mail import send_email_async

from site_gpt.app.core.logging import log_exception

TOPIC_LIMIT = 10
UNANSWERED_LIMIT = 10
TOPIC_MIN_LENGTH = 3

WEEKDAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)

# Short English function words carry no topic signal. The list is deliberately
# small: a longer one would start hiding real terms, and this is not a search
# index.
STOPWORDS = frozenset(
    """
    a about after again all also am an and any are as at be been before being
    both but by can could did do does doing done down each few for from further
    get got had has have having he her here hers him his how i if in into is it
    its just me more most my no nor not now of off on once only or other our out
    over own same she should so some such than that the their them then there
    these they this those through to too under until up us very was we were what
    when where which while who whom why will with would you your yours
    """.split()
)

WORD_RE = re.compile(r"\w+", re.UNICODE)


def normalize_period(
    now: datetime, digest_day: str = "monday"
) -> tuple[datetime, datetime]:
    """The current digest week as `[start, end)` in UTC (D3).

    `start` is `digest_day` 00:00 UTC of the week containing `now`. Both the
    scheduler and `send-now` normalise through this function, so the same week
    always yields the same `period_start` — `digest_log`'s unique constraint
    depends on it, and a rolling `now - 7 days` would never match twice.
    """
    day = str(digest_day or "monday").strip().lower()
    target = WEEKDAYS.index(day) if day in WEEKDAYS else 0
    current = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    midnight = current.astimezone(UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    start = midnight - timedelta(days=(midnight.weekday() - target) % 7)
    return start, start + timedelta(days=7)


def previous_period(
    now: datetime, digest_day: str = "monday"
) -> tuple[datetime, datetime]:
    """The last complete digest week before the one containing `now`.

    A digest describes a week that is over. The topic worker clusters exactly this
    window (`topics.previous_window` delegates here), so the report and the named
    groups it shows never describe different weeks. The week still in progress is
    not a digest period: `digest_log` marks a period sent once, so mailing a
    half-finished week would leave the rest of it permanently unreported — and the
    window could not have a completed clustering run either.
    """
    current_start, _ = normalize_period(now, digest_day)
    return current_start - timedelta(days=7), current_start


def company_name(db: Session, company_id: UUID) -> str:
    """The company's display name, used in the subject and heading."""
    company = (
        db.query(models.Company).filter(models.Company.id == company_id).first()
    )
    return company.name if company is not None else ""


def _period_messages(
    db: Session, company_id: UUID, start: datetime, end: datetime
) -> list[models.ChatMessage]:
    """Every message of the period, oldest first, company-scoped."""
    return (
        db.query(models.ChatMessage)
        .join(models.Website, models.Website.id == models.ChatMessage.website_id)
        .filter(
            models.Website.company_id == company_id,
            models.ChatMessage.created_at >= start,
            models.ChatMessage.created_at < end,
        )
        .order_by(models.ChatMessage.created_at.asc())
        .all()
    )


def _count_feedback(
    db: Session, company_id: UUID, rating: str, start: datetime, end: datetime
) -> int:
    return (
        db.query(models.ChatFeedback)
        .join(models.Website, models.Website.id == models.ChatFeedback.website_id)
        .filter(
            models.Website.company_id == company_id,
            models.ChatFeedback.rating == rating,
            models.ChatFeedback.created_at >= start,
            models.ChatFeedback.created_at < end,
        )
        .count()
    )


def _topics(messages: list[models.ChatMessage]) -> list[dict]:
    """Most frequent words across the period's visitor questions."""
    counter: Counter[str] = Counter()
    for message in messages:
        if message.role != "user":
            continue
        for word in WORD_RE.findall((message.message or "").lower()):
            if len(word) < TOPIC_MIN_LENGTH or word.isdigit():
                continue
            if word in STOPWORDS:
                continue
            counter[word] += 1
    return [
        {"term": term, "count": count}
        for term, count in counter.most_common(TOPIC_LIMIT)
    ]


def _topic_groups(
    db: Session, company_id: UUID, start: datetime, end: datetime
) -> list[dict]:
    """Named clusters for `[start, end)`, or `[]` when it is not one complete week.

    `topics.completed_windows` is the whole gate: it answers None unless the
    interval is digest-aligned weeks with a `completed` run each, which is also
    what keeps a rolling `/analytics` window on the term-count fallback instead of
    presenting a partly-built period as whole. A digest period is one week
    (`previous_period`), so several weeks, an unaligned interval or a window with
    no finished run all return no groups and the payload keeps `top_topics`. The
    feature is opt-in per company, so the flag is checked before any cluster read.
    """
    if not company_settings.flag(db, company_id, "topic_clustering_enabled"):
        return []
    # Imported here because `topics` reads this module (stopwords, normalize_period).
    from site_gpt.app.services import topics

    windows = topics.completed_windows(db, company_id, start, end) or []
    if len(windows) != 1:
        return []
    return [
        {
            "label": cluster.label,
            "summary": cluster.summary,
            # Window-level counts the writer repeats on every row: how much of the
            # week's questions these groups were built from.
            "sampled_messages": cluster.sampled_messages,
            "eligible_messages": cluster.eligible_messages,
        }
        for cluster in windows[0][1]
    ]


def _unanswered(
    messages: list[models.ChatMessage], websites: dict[str, str]
) -> list[dict]:
    """Questions whose answer was tagged `answered = False`, newest first."""
    by_session: dict[str, list[models.ChatMessage]] = {}
    for message in messages:
        by_session.setdefault(message.session_id, []).append(message)

    found: list[dict] = []
    for message in messages:
        if message.role != "assistant" or message.answered is not False:
            continue
        question = None
        for candidate in reversed(by_session.get(message.session_id, [])):
            if candidate.role == "user" and candidate.created_at <= message.created_at:
                question = candidate.message
                break
        website_id = str(message.website_id)
        found.append(
            {
                "question": question,
                "website_id": website_id,
                "website_name": websites.get(website_id),
                "session_id": message.session_id,
                "asked_at": message.created_at.isoformat(),
                # Deep link straight into the transcript (D1/D2 of the plan).
                "link": f"{FRONTEND_URL}?website={website_id}&focus={message.session_id}",
            }
        )
    return list(reversed(found[-UNANSWERED_LIMIT:]))


def build_digest(
    db: Session, company_id: UUID, start: datetime, end: datetime
) -> dict:
    """The digest payload for one company and one period."""
    websites = {
        str(website_id): name
        for website_id, name in db.query(
            models.Website.id, models.Website.name
        )
        .filter(models.Website.company_id == company_id)
        .all()
    }

    messages = _period_messages(db, company_id, start, end)
    new_contacts = (
        db.query(models.Contact)
        .join(models.Website, models.Website.id == models.Contact.website_id)
        .filter(
            models.Website.company_id == company_id,
            models.Contact.created_at >= start,
            models.Contact.created_at < end,
        )
        .count()
    )

    payload = {
        "company_id": str(company_id),
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "conversation_volume": len({m.session_id for m in messages}),
        "message_count": len(messages),
        "new_contacts": new_contacts,
        "feedback_up": _count_feedback(db, company_id, "up", start, end),
        "feedback_down": _count_feedback(db, company_id, "down", start, end),
        "top_topics": _topics(messages),
        "unanswered_questions": _unanswered(messages, websites),
    }

    # Added only for an exactly covered interval, so with the feature off (its
    # default) the payload is the V2.1 one key for key. `top_topics` stays either
    # way: `/api/v1` clients keep reading the fields they already know.
    groups = _topic_groups(db, company_id, start, end)
    if groups:
        payload["topic_groups"] = groups
    return payload


def render_digest_html(data: dict, company_name: str = "") -> str:
    """Plain f-string HTML: no templating dependency, previewable in a browser."""
    title = html.escape(company_name or "Weekly digest")
    start = str(data["period_start"])[:10]
    end = str(data["period_end"])[:10]

    terms = "".join(
        f"<li>{html.escape(str(topic['term']))} — {topic['count']}</li>"
        for topic in data["top_topics"]
    ) or "<li>No topics yet</li>"

    groups = data.get("topic_groups") or []
    if groups:
        # Every group carries the same window-level pair (the digest is one week),
        # so the first one discloses a truncated sample for the whole report.
        sampled = groups[0]["sampled_messages"]
        eligible = groups[0]["eligible_messages"]
        topics_block = (
            "<h3>Topic groups</h3><ul>"
            + "".join(
                f"<li><strong>{html.escape(str(group['label']))}</strong>"
                f"{' — ' + html.escape(str(group['summary'])) if group.get('summary') else ''}"
                "</li>"
                for group in groups
            )
            + "</ul>"
            f'<p style="color:#555">Named from {sampled} of {eligible} '
            "visitor questions.</p>"
        )
    else:
        topics_block = "<h3>Top topics</h3><ul>" + terms + "</ul>"

    unanswered = "".join(
        "<li>"
        f"<a href=\"{html.escape(str(item['link']))}\">"
        f"{html.escape(str(item['question'] or item['session_id']))}</a>"
        f" <small>({html.escape(str(item['website_name'] or ''))})</small>"
        "</li>"
        for item in data["unanswered_questions"]
    ) or "<li>Every question was answered from your content</li>"

    return (
        "<!doctype html><html><body "
        'style="font-family:Arial,sans-serif;color:#111">'
        f"<h2>{title} — weekly digest</h2>"
        f'<p style="color:#555">{start} → {end}</p>'
        "<ul>"
        f"<li>Conversations: <strong>{data['conversation_volume']}</strong></li>"
        f"<li>Messages: <strong>{data['message_count']}</strong></li>"
        f"<li>New contacts: <strong>{data['new_contacts']}</strong></li>"
        f"<li>Feedback: 👍 {data['feedback_up']} / 👎 {data['feedback_down']}</li>"
        "</ul>"
        + topics_block
        + "<h3>Questions your content could not answer</h3><ul>"
        + unanswered
        + "</ul></body></html>"
    )


def recipients_for(db: Session, company_id: UUID) -> list[str]:
    """`digest_recipients`, or the company's active admins/managers."""
    return company_settings.emails(
        db, company_id, company_settings.value(db, company_id, "digest_recipients")
    ) or company_settings.team_emails(db, company_id)


PRE_DATA_PHASE = "pre_data"
UNKNOWN_PHASE = "unknown"


def _pre_data_failures() -> tuple[type[BaseException], ...]:
    """The exception types D-1 proved happen before the server took a body.

    `ConnectionErrors` is fastapi-mail's wrapper (a refused connect, a greeting
    timeout, a login failure) and `SMTPRecipientsRefused` is the server's reply
    to `RCPT`. They are imported lazily, like `services/mail.py`, so importing
    this module never depends on the mail stack.
    """
    try:
        from aiosmtplib.errors import SMTPRecipientsRefused
        from fastapi_mail.errors import ConnectionErrors
    except Exception:  # pragma: no cover - the mail stack ships with the app
        return ()
    return (ConnectionErrors, SMTPRecipientsRefused)


def classify_recipient_failure(exc: BaseException) -> tuple[str, str]:
    """D-1: the state and `last_error` a failed send leaves on its row.

    A provable pre-`DATA` failure leaves the row `pending`, so the next digest
    hour retries it; everything else — including an in-exchange timeout, which
    raises the same class before and after `DATA` — leaves it `sending`, the
    detected loss only an operator may replay. The class name is recorded, never
    the address or the body.
    """
    if isinstance(exc, _pre_data_failures()):
        return "pending", f"phase={PRE_DATA_PHASE} class={type(exc).__name__}"
    return "sending", f"phase={UNKNOWN_PHASE} class={type(exc).__name__}"


def _claim_recipient_rows(
    db: Session, company_id: UUID, period_start: datetime, recipients: list[str]
) -> list[models.DigestRecipient]:
    """Stage 0 step 4: one `pending` row per recipient, inserted once.

    The rows are written once per period. A stale-claim takeover finds the
    previous worker's set already in place and reuses it, because a `sent` row
    has had its address cleared: re-resolving the recipients would insert a
    second row for someone who already received the digest and mail them again.
    The rows — not the claim — are the concurrency truth, which is why the loop
    never refreshes `digest_log.updated_at` as a heartbeat.
    """
    existing = (
        db.query(models.DigestRecipient)
        .filter(
            models.DigestRecipient.company_id == company_id,
            models.DigestRecipient.period_start == period_start,
        )
        .all()
    )
    if existing:
        return existing
    for address in recipients:
        db.add(
            models.DigestRecipient(
                company_id=company_id,
                period_start=period_start,
                recipient=address,
                state="pending",
                attempt=0,
            )
        )
    db.commit()
    return (
        db.query(models.DigestRecipient)
        .filter(
            models.DigestRecipient.company_id == company_id,
            models.DigestRecipient.period_start == period_start,
        )
        .all()
    )


def _recipient_summary(rows: list[models.DigestRecipient]) -> dict:
    """The counts every Stage 0 exit returns; `recipients` stays equal to `sent`."""
    counts = Counter(row.state for row in rows)
    sent = counts.get("sent", 0)
    return {
        "sent": sent,
        "recipients": sent,
        "pending": counts.get("pending", 0),
        "sending": counts.get("sending", 0),
        "dead": counts.get("dead", 0),
    }


def period_settled(
    db: Session, company_id: UUID, period_start: datetime, stale_before: datetime
) -> bool:
    """True when this period needs no new job.

    D-2 settles the period on the rows: once at least one `digest_recipients`
    row exists and none is `pending`, no automatic work is left — the remaining
    `sending`/`dead` rows belong to the operator — so the hourly loop stops. A
    period with no row at all reads unsettled and the stale-claim takeover is
    what recovers it (rule 3), while a claim younger than `stale_before` is
    still its live worker's job.
    """
    existing = (
        db.query(models.DigestLog)
        .filter(
            models.DigestLog.company_id == company_id,
            models.DigestLog.period_start == period_start,
        )
        .first()
    )
    if existing is None:
        return False
    if existing.sent_at is not None:
        return True
    states = [
        state
        for (state,) in db.query(models.DigestRecipient.state)
        .filter(
            models.DigestRecipient.company_id == company_id,
            models.DigestRecipient.period_start == period_start,
        )
        .all()
    ]
    if states and "pending" not in states:
        return True
    heartbeat = existing.updated_at or existing.created_at
    if heartbeat is not None and heartbeat.tzinfo is None:
        heartbeat = heartbeat.replace(tzinfo=UTC)
    return heartbeat is not None and heartbeat >= stale_before


def claim_period(
    db: Session,
    company_id: UUID,
    period_start: datetime,
    period_end: datetime,
    stale_before: datetime,
) -> models.DigestLog | None:
    """Claim this period for sending; None when someone else owns it.

    A claim is taken before the email goes out. The row already sent is a hard
    "no"; an unsent claim younger than `stale_before` belongs to a live worker;
    an older one belongs to a worker that died mid-send and is taken over here.
    """
    now = datetime.now(UTC)
    existing = (
        db.query(models.DigestLog)
        .filter(
            models.DigestLog.company_id == company_id,
            models.DigestLog.period_start == period_start,
        )
        .first()
    )
    if existing is None:
        row = models.DigestLog(
            company_id=company_id,
            period_start=period_start,
            period_end=period_end,
            sent_at=None,
            recipient_count=0,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row

    if existing.sent_at is not None:
        return None
    heartbeat = existing.updated_at or existing.created_at
    if heartbeat is not None and heartbeat.tzinfo is None:
        heartbeat = heartbeat.replace(tzinfo=UTC)
    if heartbeat is not None and heartbeat >= stale_before:
        return None
    # Dead worker's claim: take it over rather than leaving the week unsent.
    existing.updated_at = now
    db.commit()
    db.refresh(existing)
    return existing


# Stage 0, item 5: a row `sending` for longer than this is a detected loss. The
# SMTP exchange settles in seconds, so six hours means a crash or a hung worker,
# and nothing resends it automatically — an operator replay does. A module
# constant, like `ingest_claim.STUCK_INGEST_AFTER`, because the window follows
# from the send path rather than from deployment policy (settled 2026-12-03).
SEND_UNKNOWN_AFTER = timedelta(hours=6)

# How many of the oldest stuck rows the ops snapshot names.
SEND_UNKNOWN_SAMPLE = 5

# D-2 rule (5), settled 2026-12-03: a provable pre-DATA failure is retryable at
# the next digest hour (D-1's `pending`), but only to this many sends. D9's
# "1 attempt per period" describes the job; applied to a row it would park the
# first failure `dead` and throw away D-1's retry, so the row gets its own, larger
# ceiling. Past it the row is `dead`: no further automatic send, and D-3's
# audited replay is the only way on. A `sending` outcome is unaffected — nothing
# retries it automatically at any attempt count.
SEND_ATTEMPT_CEILING = 3


def _age_seconds(value: Any, now: datetime) -> float | None:
    """Seconds since `value`; None when the query returned no timestamp."""
    if not isinstance(value, datetime):
        return None
    moment = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return max(0.0, (now - moment).total_seconds())


def send_unknown_snapshot(
    db: Session,
    *,
    now: datetime | None = None,
    threshold: timedelta = SEND_UNKNOWN_AFTER,
    sample: int = SEND_UNKNOWN_SAMPLE,
    retention_days: int | None = None,
) -> dict[str, Any]:
    """The `digest.send_unknown` view `GET /api/ops/status` serves (item 5).

    A row stuck in `sending` means the mail may or may not have arrived: D9 §8.7
    stamps before the send, so nothing resends it automatically and only the
    operator's per-recipient replay clears it. `sending` counts every in-flight
    row — the normal case while a digest is running — while `unknown` counts the
    ones older than `threshold`, which is the count that pages. `unknown_rows`
    names the oldest few (id, company, period, attempt, age); the address and
    `last_error` stay in the row and the CLI, never in this snapshot.

    `dead` counts rows that used up `SEND_ATTEMPT_CEILING` (or were left behind
    some other way): nothing will send them again, and D-2 keeps the period from
    re-queueing while they exist, so that count is the page too. Its age is
    measured from `period_start`, not `updated_at`: a dead row's `updated_at` is
    when its last attempt failed, which moves on every write and says nothing
    about how stale the undelivered report is, while the period is the clock the
    replay actually lives on (`replay_recipient` refuses a period past
    `DELIVERY_RETENTION_DAYS`). `oldest_dead_period_age_seconds` is therefore
    directly comparable with `replay_window_days` — "the oldest dead period is
    27 days old against a 30-day window" is a decision; `sending` rows keep
    `updated_at`, because there the question is how long the send has hung.

    Every count and age here is scoped to rows an operator could still replay:
    `replay_recipient` refuses a period older than `DELIVERY_RETENTION_DAYS`
    (D9 §8.5) and nothing purges this table yet (B4), so an unscoped count would
    latch on the first dead row and page for ever. Rows outside the window are
    silent on this view, not deleted; `replay_window_days` says which window was
    applied.

    Like `job_queue.queue_snapshot`, this is best-effort: an unreadable database
    returns `ok: False` rather than raising, so the rest of the snapshot lives.
    """
    clock = now or datetime.now(UTC)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=UTC)
    cutoff = clock - threshold
    window = DELIVERY_RETENTION_DAYS if retention_days is None else retention_days
    # The same period test `replay_recipient` applies: a row older than the
    # window cannot be replayed, so it must not page.
    replayable = (
        (models.DigestRecipient.period_start >= clock - timedelta(days=window),)
        if window
        else ()
    )
    snapshot: dict[str, Any] = {
        "ok": False,
        "sending": 0,
        "unknown": 0,
        "oldest_unknown_age_seconds": None,
        "threshold_seconds": threshold.total_seconds(),
        "replay_window_days": window,
        "unknown_rows": [],
        "dead": 0,
        "oldest_dead_period_age_seconds": None,
    }
    sending_state = models.DigestRecipient.state == "sending"
    dead_state = models.DigestRecipient.state == "dead"
    stuck = (
        sending_state,
        models.DigestRecipient.updated_at <= cutoff,
        *replayable,
    )
    try:
        sending = (
            db.query(func.count())
            .select_from(models.DigestRecipient)
            .filter(sending_state, *replayable)
            .scalar()
        )
        unknown = (
            db.query(func.count())
            .select_from(models.DigestRecipient)
            .filter(*stuck)
            .scalar()
        )
        oldest = (
            db.query(func.min(models.DigestRecipient.updated_at))
            .filter(*stuck)
            .scalar()
        )
        dead = (
            db.query(func.count())
            .select_from(models.DigestRecipient)
            .filter(dead_state, *replayable)
            .scalar()
        )
        # The period, not `updated_at`: the dead row's own write only says when
        # its last attempt failed. See the docstring.
        oldest_dead = (
            db.query(func.min(models.DigestRecipient.period_start))
            .filter(dead_state, *replayable)
            .scalar()
        )
        stuck_rows = (
            db.query(models.DigestRecipient)
            .filter(*stuck)
            # Oldest first: the longest-unresolved recipient is the one to replay.
            .order_by(models.DigestRecipient.updated_at.asc())
            .limit(max(0, int(sample)))
            .all()
        )
    except Exception:  # noqa: BLE001 - a snapshot reports, it never raises
        return snapshot

    snapshot.update(
        ok=True,
        sending=int(sending or 0),
        unknown=int(unknown or 0),
        oldest_unknown_age_seconds=_age_seconds(oldest, clock),
        dead=int(dead or 0),
        oldest_dead_period_age_seconds=_age_seconds(oldest_dead, clock),
        unknown_rows=[
            {
                "id": str(row.id),
                "company_id": str(row.company_id),
                "period_start": (
                    row.period_start.isoformat() if row.period_start else None
                ),
                "attempt": int(row.attempt or 0),
                "age_seconds": _age_seconds(row.updated_at, clock),
            }
            for row in stuck_rows
        ],
    )
    return snapshot


async def send_period(
    db: Session,
    company_id: UUID,
    period_start: datetime,
    period_end: datetime,
    stale_before: datetime,
) -> dict:
    """Claim, build, render and email one digest period, one row per recipient.

    Stage 0 writes the state D-1 and D-2 are phrased in: a row per resolved
    recipient (`pending`), a commit to `sending` **before** each SMTP call, then
    `sent` with the address cleared — or `last_error` and the state D-1 gives
    that failure. The claim survives every send attempt, and the exits are D-2's
    four: `sent` (every row delivered), `partial` with `retry: true` (a
    `pending` row remains for the next digest hour), `partial` with
    `retry: false` (only `sending`/`dead` left, the operator's), and the
    zero-recipient `skipped`. `empty` and a lost claim keep their old writes.

    D-2 rule (5): `attempt` rises before every send and the retry is bounded —
    a provable pre-DATA failure leaves `pending` only while the row is under
    `SEND_ATTEMPT_CEILING`, and `dead` once it has used them up.
    """
    claim = claim_period(db, company_id, period_start, period_end, stale_before)
    if claim is None:
        return {
            "status": "skipped",
            "reason": "period already claimed or sent",
            "period_start": period_start.isoformat(),
        }

    data = build_digest(db, company_id, period_start, period_end)
    if (
        data["message_count"] == 0
        and data["new_contacts"] == 0
        and data["conversation_volume"] == 0
    ):
        db.delete(claim)
        db.commit()
        return {
            "status": "empty",
            "reason": "no activity in this period",
            "period_start": period_start.isoformat(),
        }

    recipients = recipients_for(db, company_id)
    if not recipients:
        # Resolved before any row exists, so releasing the claim orphans nothing.
        db.delete(claim)
        db.commit()
        return {
            "status": "skipped",
            "sent": 0,
            "recipients": 0,
            "pending": 0,
            "sending": 0,
            "dead": 0,
            "retry": False,
            "reason": "no recipients configured",
            "period_start": period_start.isoformat(),
        }

    rows = _claim_recipient_rows(db, company_id, period_start, recipients)
    name = company_name(db, company_id)
    subject = (
        f"{name or 'Your'} weekly digest "
        f"({period_start.date().isoformat()})"
    )
    body = render_digest_html(data, name)

    for row in rows:
        if row.state != "pending":
            continue
        row.state = "sending"
        row.attempt = (row.attempt or 0) + 1
        # Committed before the call: a crash now leaves `sending`, not `pending`,
        # so the next digest hour cannot mail this recipient a second time.
        db.commit()
        try:
            await send_email_async(row.recipient, subject, body)
        except Exception as exc:
            row.state, row.last_error = classify_recipient_failure(exc)
            # D-2 rule (5): the retryable state stops at the ceiling. The row is
            # `dead` — the period settles as partial with `retry: false` and the
            # operator's replay (D-3) is the only way to try again.
            if row.state == "pending" and row.attempt >= SEND_ATTEMPT_CEILING:
                row.state = "dead"
            db.commit()
            # The recipient address and the digest body stay out of the line.
            log_exception(
                "digest.recipient_failed", exc, company_id=str(company_id)
            )
            continue
        row.state = "sent"
        row.recipient = None
        row.last_error = None
        db.commit()

    rows = (
        db.query(models.DigestRecipient)
        .filter(
            models.DigestRecipient.company_id == company_id,
            models.DigestRecipient.period_start == period_start,
        )
        .all()
    )
    summary = _recipient_summary(rows)

    if summary["pending"]:
        return {
            "status": "partial",
            **summary,
            "retry": True,
            "reason": "pending recipients retry at the next digest hour",
            "period_start": period_start.isoformat(),
        }
    if summary["sent"] < len(rows):
        return {
            "status": "partial",
            **summary,
            "retry": False,
            "reason": "operator replay required for sending/dead recipients",
            "period_start": period_start.isoformat(),
        }

    claim.sent_at = datetime.now(UTC)
    claim.recipient_count = summary["sent"]
    db.commit()

    # Integration hook (F7): the digest really went out, so the owner's tools can
    # announce it. Delivered after the claim is stamped, so a failure here can
    # neither resend nor break the send that already happened.
    await emit_event_async(
        db,
        company_id,
        "digest.generated",
        {
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
            "recipients": summary["sent"],
            "conversation_volume": data["conversation_volume"],
            "message_count": data["message_count"],
            "new_contacts": data["new_contacts"],
        },
    )
    return {
        "status": "sent",
        **summary,
        "retry": False,
        "period_start": period_start.isoformat(),
    }


class RecipientReplayRefused(Exception):
    """A row that may not be replayed, and the state that refused it."""

    def __init__(self, state: str | None, reason: str):
        super().__init__(reason)
        self.state = state
        self.reason = reason


@dataclass(frozen=True)
class RecipientReplayResult:
    """What one recipient replay did, for the operator CLI to print."""

    row_id: str
    company_id: str
    period_start: str
    state_before: str
    attempt_before: int
    attempt_after: int
    outcome: str
    period_completed: bool


# D-3: `sending` is the case the path exists for, `dead` is replayable with a
# reason. `pending` belongs to the next digest hour and `sent` is delivered.
REPLAYABLE_STATES = ("sending", "dead")


async def replay_recipient(
    db: Session,
    row_id: UUID | str,
    *,
    actor: str,
    reason: str | None = None,
    now: datetime | None = None,
    retention_days: int | None = None,
) -> RecipientReplayResult:
    """One operator-authorized send taken from a row that already has an outcome.

    Stage 1 of V6-20a (D-3). This is not a job replay: it needs no lease, no
    `job_queue` row and no handler, because the row itself is the state. The
    order is the contract:

    1. lock the row and refuse without a write unless it is `sending` or `dead`;
    2. rebuild the message from the period — the body is not stored — and record
       in the audit that it was rebuilt;
    3. move the row to `sending`, raise `attempt` and write the one
       `digest.recipient.replay` audit row in **one commit before** the send, so
       a crash mid-replay still leaves the grant recorded;
    4. send once, then stamp `sent` and clear the address, or record D-1's state
       and `last_error`;
    5. stamp `digest_log.sent_at`/`recipient_count` and emit `digest.generated`
       when this row was the last outstanding one and nothing is `pending` —
       exactly what a full delivery does (D-2).

    The address and the body stay out of the audit and the log; the CLI prints
    the address to the operator only.
    """
    if not str(actor or "").strip():
        raise ValueError("actor is required")
    # The CLI passes the id it printed, so accept its text form too.
    try:
        row_id = row_id if isinstance(row_id, UUID) else UUID(str(row_id))
    except ValueError as exc:
        raise LookupError(f"{row_id} is not a row id") from exc
    row = (
        db.query(models.DigestRecipient)
        .filter(models.DigestRecipient.id == row_id)
        .with_for_update()
        .one_or_none()
    )
    if row is None:
        raise LookupError(f"no digest_recipients row {row_id}")
    state_before = row.state
    if state_before not in REPLAYABLE_STATES:
        raise RecipientReplayRefused(
            state_before,
            f"state {state_before!r} is not replayable (pending belongs to the "
            "next digest hour, sent is already delivered)",
        )
    if not row.recipient:
        raise RecipientReplayRefused(
            state_before, "the row has no address to send to"
        )
    if state_before == "dead" and not str(reason or "").strip():
        raise ValueError("a reason is required to replay a dead row")

    clock = now or datetime.now(UTC)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=UTC)
    window = DELIVERY_RETENTION_DAYS if retention_days is None else retention_days
    period_start = row.period_start
    if period_start.tzinfo is None:
        period_start = period_start.replace(tzinfo=UTC)
    if window and period_start < clock - timedelta(days=window):
        raise RecipientReplayRefused(
            state_before,
            f"period is older than DELIVERY_RETENTION_DAYS ({window})",
        )

    claim = (
        db.query(models.DigestLog)
        .filter(
            models.DigestLog.company_id == row.company_id,
            models.DigestLog.period_start == row.period_start,
        )
        .first()
    )
    if claim is None:
        raise LookupError("the period has no digest_log claim to rebuild from")

    # Rebuilt before the flip, so a build failure leaves the row untouched.
    data = build_digest(db, row.company_id, row.period_start, claim.period_end)
    name = company_name(db, row.company_id)
    subject = f"{name or 'Your'} weekly digest ({period_start.date().isoformat()})"
    body = render_digest_html(data, name)
    address = row.recipient
    attempt_before = row.attempt or 0

    row.state = "sending"
    row.attempt = attempt_before + 1
    row.updated_at = clock
    platform.record_audit(
        db,
        action="digest.recipient.replay",
        target_type="digest_recipients",
        target_id=str(row.id),
        actor_label=str(actor).strip(),
        detail={
            "company_id": str(row.company_id),
            "period_start": period_start.isoformat(),
            "state_before": state_before,
            "attempt_before": attempt_before,
            "attempt_after": attempt_before + 1,
            "rebuilt": True,
            "reason": str(reason).strip() if reason else None,
            # Append-only and written before the send: the result lands on the
            # row and in the failure log, never by rewriting this audit row.
            "outcome": "granted",
        },
        commit=False,
    )
    # The grant and its audit row commit together, before the SMTP call.
    db.commit()

    try:
        await send_email_async(address, subject, body)
    except Exception as exc:
        row.state, row.last_error = classify_recipient_failure(exc)
        db.commit()
        log_exception(
            "digest.recipient_replay_failed", exc, company_id=str(row.company_id)
        )
        return RecipientReplayResult(
            row_id=str(row.id),
            company_id=str(row.company_id),
            period_start=period_start.isoformat(),
            state_before=state_before,
            attempt_before=attempt_before,
            attempt_after=attempt_before + 1,
            outcome=row.state,
            period_completed=False,
        )

    row.state = "sent"
    row.recipient = None
    row.last_error = None
    db.commit()

    completed = _complete_replayed_period(
        db, row.company_id, row.period_start, claim, clock
    )
    if completed:
        await emit_event_async(
            db,
            row.company_id,
            "digest.generated",
            {
                "period_start": period_start.isoformat(),
                "period_end": claim.period_end.isoformat(),
                "recipients": completed,
                "conversation_volume": data["conversation_volume"],
                "message_count": data["message_count"],
                "new_contacts": data["new_contacts"],
            },
        )
    return RecipientReplayResult(
        row_id=str(row.id),
        company_id=str(row.company_id),
        period_start=period_start.isoformat(),
        state_before=state_before,
        attempt_before=attempt_before,
        attempt_after=attempt_before + 1,
        outcome="sent",
        period_completed=bool(completed),
    )


def _complete_replayed_period(
    db: Session,
    company_id: UUID,
    period_start: datetime,
    claim: models.DigestLog,
    now: datetime,
) -> int | None:
    """Stamp a period this replay finished; the sent count, else None.

    D-2: `sent_at` only when every row is `sent`, and never while a row is
    `pending` — the next digest hour owns that one. D-3: a replay that delivers
    the last outstanding row completes the period and emits the same event a
    normal full delivery does, so a period finished by hand never reads as
    undelivered while the gate calls it settled.

    `now` is the replay's own clock, the one its flip and its audit row carry:
    one invocation must not read two different "now"s, so the stamp never asks
    the wall clock again.
    """
    states = [
        state
        for (state,) in db.query(models.DigestRecipient.state)
        .filter(
            models.DigestRecipient.company_id == company_id,
            models.DigestRecipient.period_start == period_start,
        )
        .all()
    ]
    if not states or any(state != "sent" for state in states):
        return None
    if claim.sent_at is not None:
        return None
    claim.sent_at = now
    claim.recipient_count = len(states)
    db.commit()
    return len(states)
