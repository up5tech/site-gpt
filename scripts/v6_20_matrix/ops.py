"""App-side operations the matrix runs in a short-lived child process.

The orchestrator deliberately never imports `site_gpt.app`: it forks workers, and
a forked process must not inherit a live SQLAlchemy engine or Redis socket. So
every write the harness needs — seeding a tenant, producing a job the way a
producer does, reaping, reading the ops snapshot — happens here, in its own
process, with the real application code:

    python scripts/v6_20_matrix/ops.py seed '{"kind": "retention", ...}'

Each command prints one JSON object on stdout; the exit code is the verdict.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import text

from site_gpt.app import models
from site_gpt.app.db.session import SessionLocal
from site_gpt.app.services import job_queue
from site_gpt.app.services import redis as redis_service


def _setting(db, company_id, key: str, value: str) -> None:
    db.execute(
        text(
            "INSERT INTO settings (id, key, value, company_id, created_at, updated_at) "
            "VALUES (:id, :key, :value, :company_id, now(), now())"
        ),
        {"id": str(uuid4()), "key": key, "value": value, "company_id": company_id},
    )


def _seed(args: dict) -> dict:
    kind = args["kind"]
    label = args.get("label") or kind
    now = datetime.now(UTC)
    company = models.Company(name=f"matrix {kind} {label}", description="")
    db = SessionLocal()
    try:
        db.add(company)
        db.flush()
        website = models.Website(
            url=args.get("url") or "http://127.0.0.1:1/",
            name=f"matrix {kind} {label} site",
            description="",
            company_id=company.id,
            site_map_url=args.get("sitemap") or "http://127.0.0.1:1/sitemap.xml",
            status="active",
            ingest_status="none",
        )
        db.add(website)
        db.flush()
        website_id = str(website.id)
        company_id = str(company.id)

        if kind == "ingest":
            # `crawl_website` crawls the website's page rows, not a URL, so the
            # admin's sitemap sync is what would normally have created these.
            db.add_all(
                [
                    models.WebsitePage(
                        website_id=website.id,
                        url=args.get("url") or "http://127.0.0.1:1/",
                        name=f"matrix {label} home",
                        description="",
                        status="active",
                    ),
                    models.WebsitePage(
                        website_id=website.id,
                        url=(args.get("url") or "http://127.0.0.1:1/").rstrip("/")
                        + "/article",
                        name=f"matrix {label} article",
                        description="",
                        status="active",
                    ),
                ]
            )

        # A period the weekly types accept: last seven whole days.
        end = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start = end - timedelta(days=7)

        if kind == "retention":
            _setting(db, company_id, "retention_days", "1")
            old = now - timedelta(days=10)
            db.add_all(
                [
                    models.ChatMessage(
                        session_id=f"retention-{label}",
                        message=f"expired row {index}",
                        role="user",
                        website_id=website.id,
                        created_at=old,
                        updated_at=old,
                    )
                    for index in range(args.get("rows", 2500))
                ]
            )
        elif kind == "digest":
            _setting(db, company_id, "digest_enabled", "true")
            _setting(db, company_id, "digest_recipients", "matrix@example.com")
            recent = now - timedelta(days=2)
            db.add_all(
                [
                    models.ChatMessage(
                        session_id=f"digest-{label}",
                        message=f"visitor question {index}",
                        role="user",
                        website_id=website.id,
                        answered=True,
                        created_at=recent + timedelta(minutes=index),
                        updated_at=recent + timedelta(minutes=index),
                    )
                    for index in range(6)
                ]
            )
        elif kind == "topic_clusters":
            _setting(db, company_id, "topic_clustering_enabled", "true")
            asked = now - timedelta(days=2)
            db.add_all(
                [
                    models.ChatMessage(
                        session_id=f"topics-{label}-{index // 4}",
                        message=f"how do I configure option {index}",
                        role="user",
                        website_id=website.id,
                        answered=True,
                        created_at=asked + timedelta(minutes=index),
                        updated_at=asked + timedelta(minutes=index),
                    )
                    for index in range(24)
                ]
            )
        elif kind == "insights":
            _setting(db, company_id, "conversation_insights_enabled", "true")
            settled = now - timedelta(hours=3)
            for index in range(8):
                conversation = models.Conversation(
                    website_id=website.id,
                    session_id=f"insight-{label}-{index}",
                    state="bot",
                    last_message_at=settled + timedelta(minutes=index),
                )
                db.add(conversation)
                db.flush()
                db.add_all(
                    [
                        models.ChatMessage(
                            session_id=conversation.session_id,
                            message=f"visitor asks about plan {index}",
                            role="user",
                            website_id=website.id,
                            created_at=settled + timedelta(minutes=index),
                            updated_at=settled + timedelta(minutes=index),
                        ),
                        models.ChatMessage(
                            session_id=conversation.session_id,
                            message=f"the assistant answers plan {index}",
                            role="assistant",
                            website_id=website.id,
                            answered=True,
                            created_at=settled + timedelta(minutes=index, seconds=30),
                            updated_at=settled + timedelta(minutes=index, seconds=30),
                        ),
                    ]
                )
        db.commit()
    finally:
        db.close()
    return {
        "company_id": company_id,
        "website_id": website_id,
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
    }


def _produce(args: dict) -> dict:
    payload = args["payload"]
    created = redis_service.enqueue_row(dict(payload))
    return {"created": bool(created)}


def _reap(args: dict) -> dict:
    db = SessionLocal()
    try:
        return {"reaped": int(job_queue.reap_expired(db))}
    finally:
        db.close()


def _snapshot(args: dict) -> dict:
    db = SessionLocal()
    try:
        return {"snapshot": job_queue.queue_snapshot(db)}
    finally:
        db.close()


COMMANDS = {
    "seed": _seed,
    "produce": _produce,
    "reap": _reap,
    "snapshot": _snapshot,
}


def main() -> int:
    if len(sys.argv) < 3:
        print(json.dumps({"error": "usage: ops.py <command> <json>"}))
        return 2
    command, raw = sys.argv[1], sys.argv[2]
    if command not in COMMANDS:
        print(json.dumps({"error": f"unknown command {command!r}"}))
        return 2
    try:
        result = COMMANDS[command](json.loads(raw))
    except Exception as exc:  # noqa: BLE001 - the orchestrator records the reason
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}))
        return 1
    print(json.dumps(result, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
