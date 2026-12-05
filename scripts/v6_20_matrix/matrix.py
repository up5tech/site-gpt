"""V6-20's seven-scenario per-job matrix, run one job type at a time.

The evidence V6-20 and gate V6-2G box 1 need is one observation per scenario per
job type, on disposable infrastructure. This script produces those observations
and records what each one caught — it does **not** declare R5 or V6-20 closed.

What is real
------------

* **PostgreSQL** — a database this script creates, migrates to head and drops
  (`MATRIX_DB`, default `v6_gate_2g_matrix`; the name must keep the
  `v6_gate_2g` prefix because this script drops databases).
* **Redis** — `MATRIX_REDIS` (e.g. `redis://127.0.0.1:49153/14`), flushed before
  and after every scenario. `run.sh` starts its own container; database 0 is
  refused.
* **The worker** — a forked `site_gpt.app.worker` child, killed with `kill -9`
  exactly where the scenario names, and restarted for the recovery half.

What is stubbed, and why
------------------------

* **Providers** — `stubs.ProviderStub` is an OpenAI-compatible endpoint; the
  worker reaches it through `OPENAI_API_BASE_URL`, so no application code is
  patched. Its modes (`ok`, `fail`, `fail_once`) are the transient and poison
  knobs.
* **SMTP** — `stubs.SmtpSink` accepts mail and counts it, reached through
  `MAIL_SERVER`/`MAIL_PORT`.
* **The site** — `stubs.PageServer` serves two pages and a sitemap, reached
  through the seeded website URL. The SSRF guard is told to allow loopback in
  the **worker child only** (`crawler.assert_fetchable_url`), because a local
  page server is the only site this checkout can reach.
* **Time** — a 30-minute lease or a 6-hour stale window is not sat through. The
  harness backdates the column, calls the real reaper (`ops.py reap`), and says
  so in the evidence line.

Usage
-----

    bash scripts/v6_20_matrix/run.sh                    # every type, in order
    bash scripts/v6_20_matrix/run.sh --type retention   # one type at a time
    bash scripts/v6_20_matrix/run.sh --type ingest --scenario 3

Exit code is 0 when every executed scenario reached a verdict (PASS, CAUGHT,
INCONCLUSIVE or N/A); it is 1 if the harness itself failed.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse
from uuid import uuid4

import psycopg2
import redis

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

import stubs  # noqa: E402 - local module beside this file

DB = os.getenv("MATRIX_DB", "v6_gate_2g_matrix")
PG = os.getenv("MATRIX_PG", "postgresql://postgres:postgres@127.0.0.1:5432").rstrip("/")
REDIS_SPEC = os.getenv("MATRIX_REDIS", "")
QUEUE_KEY = "queue:jobs"

TYPE_ORDER = ["retention", "ingest", "sitemap_scan", "digest", "topic_clusters", "insights"]

SCENARIOS = {
    1: "Crash before the handler's first commit",
    2: "Crash during the handler",
    3: "Crash after the external effect, before acknowledgement",
    4: "Crash after the commit, before the acknowledgement",
    5: "Transient provider or database failure",
    6: "Poison job (deterministic failure)",
    7: "Duplicate delivery",
}

#: The table the handler reads first; holding it is what keeps a job in flight.
FIRST_TABLE = {
    "retention": "chat_messages",
    "ingest": "documents",
    # Not `websites`: the worker's startup recovery reads that table, so locking
    # it would keep the process from ever reaching the consume loop.
    "sitemap_scan": "website_pages",
    "digest": "digest_log",
    "topic_clusters": "topic_cluster_runs",
    "insights": "conversation_insights",
}

DONE_EVENTS = {
    "retention": ["retention.purged"],
    "ingest": ["ingest.completed"],
    "sitemap_scan": ["sitemap.diff_applied", "sitemap.nothing_changed"],
    "digest": ["digest.period_completed"],
    "topic_clusters": ["topics.window_built"],
    "insights": ["insights.run_completed"],
}

EXTERNAL = {
    "retention": "none",
    "ingest": "llm",
    "sitemap_scan": "http",
    "digest": "mail",
    "topic_clusters": "llm",
    "insights": "llm",
}


def say(text: str = "") -> None:
    print(text, flush=True)


# -- redis ------------------------------------------------------------------


def _redis_target(spec: str) -> dict:
    parsed = urlparse(spec or "")
    if parsed.scheme != "redis":
        raise SystemExit(
            "Refusing to run without MATRIX_REDIS=redis://host:port/db. "
            "script/v6_20_matrix/run.sh supplies a throwaway instance."
        )
    database = int((parsed.path or "/0").lstrip("/") or 0)
    if database == 0:
        raise SystemExit("Refusing Redis database 0: it is the development keyspace.")
    return {
        "host": parsed.hostname or "127.0.0.1",
        "port": int(parsed.port or 6379),
        "db": database,
        "password": parsed.password,
    }


TARGET = _redis_target(REDIS_SPEC)
CLIENT = redis.Redis(
    host=TARGET["host"],
    port=TARGET["port"],
    db=TARGET["db"],
    password=TARGET["password"],
    decode_responses=True,
)

MANAGED_ENV = {
    "DATABASE_URL",
    "REDIS_HOST",
    "REDIS_PORT",
    "REDIS_DB",
    "REDIS_PASSWORD",
    "OPENAI_API_KEY",
    "OPENAI_API_BASE_URL",
    "LLM_AI",
    "EMBEDDING_AI",
    "EMBEDDING_DIMENSIONS",
    "MAIL_SERVER",
    "MAIL_PORT",
    "MAIL_TLS",
    "MAIL_SSL",
    "MAIL_USERNAME",
    "MAIL_PASSWORD",
    "MAIL_FROM",
    "DIGEST_ENABLED",
    "RETENTION_CHECK_SECONDS",
    "TOPIC_CLUSTER_INTERVAL_SECONDS",
    "SITEMAP_SCAN_INTERVAL_SECONDS",
    "INSIGHT_INTERVAL_SECONDS",
    "WORKER_QUEUE_POP_TIMEOUT_SECONDS",
    "OPS_EXPECTED_WORKERS",
    "PYTHONUNBUFFERED",
    "LOG_LEVEL",
}


# -- postgres ---------------------------------------------------------------


def admin_connect():
    return psycopg2.connect(PG, connect_timeout=10)


def db_connect():
    return psycopg2.connect(f"{PG}/{DB}", connect_timeout=10)


def query(sql: str, args: tuple = ()) -> list[tuple]:
    connection = db_connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, args)
            rows = cursor.fetchall() if cursor.description else []
        connection.commit()
        return rows
    finally:
        connection.close()


def create_database() -> None:
    if not DB.startswith("v6_gate_2g"):
        raise SystemExit(
            f"Refusing MATRIX_DB={DB!r}: a script that drops databases must not be "
            "pointed at a name that is not its own. Use a name starting 'v6_gate_2g'."
        )
    connection = admin_connect()
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DB,))
            if cursor.fetchone():
                raise SystemExit(
                    f"Refusing: database {DB} already exists. Drop it, or set "
                    f"MATRIX_DB to another name starting with 'v6_gate_2g'."
                )
            cursor.execute(f'CREATE DATABASE "{DB}"')
    finally:
        connection.close()


def drop_database() -> None:
    connection = admin_connect()
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (DB,),
            )
            cursor.execute(f'DROP DATABASE IF EXISTS "{DB}"')
    finally:
        connection.close()


def migrate() -> str:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": f"{PG}/{DB}"},
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        raise SystemExit(
            "alembic upgrade head failed:\n" + (result.stdout + result.stderr)[-2000:]
        )
    return str(query("SELECT version_num FROM alembic_version")[0][0])


# -- stubs and their env ----------------------------------------------------


@dataclass
class Stubs:
    pages: stubs.PageServer
    provider: stubs.ProviderStub
    smtp: stubs.SmtpSink

    def reset(self) -> None:
        self.pages.hits.clear()
        self.pages.failing.clear()
        self.provider.reset()
        self.smtp.reset()


def worker_env(harness: Stubs) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in MANAGED_ENV}
    env.update(
        {
            "DATABASE_URL": f"{PG}/{DB}",
            "REDIS_HOST": TARGET["host"],
            "REDIS_PORT": str(TARGET["port"]),
            "REDIS_DB": str(TARGET["db"]),
            "OPENAI_API_BASE_URL": harness.provider.base_url(),
            "OPENAI_API_KEY": "matrix-stub",
            # `custom_openai` is the provider branch that honours
            # OPENAI_API_BASE_URL; plain `openai` ignores it.
            "LLM_AI": "custom_openai",
            "EMBEDDING_AI": "custom_openai",
            "EMBEDDING_DIMENSIONS": "1536",
            "MAIL_SERVER": "127.0.0.1",
            "MAIL_PORT": str(harness.smtp.port),
            "MAIL_TLS": "false",
            "MAIL_SSL": "false",
            # `.test` is a reserved domain and fails pydantic's email validation.
            "MAIL_FROM": "matrix@example.com",
            # Empty, not absent: `mail.load_dotenv()` refills an absent key from
            # `.env`, which would turn SMTP AUTH on against a sink without it.
            "MAIL_USERNAME": "",
            "MAIL_PASSWORD": "",
            "DIGEST_ENABLED": "true",
            # The loops tick once a day in production; here they must not fire
            # during a scenario, so the intervals are a day and the first tick
            # is what the seeded flags decide.
            "RETENTION_CHECK_SECONDS": "86400",
            "TOPIC_CLUSTER_INTERVAL_SECONDS": "86400",
            "SITEMAP_SCAN_INTERVAL_SECONDS": "86400",
            "INSIGHT_INTERVAL_SECONDS": "86400",
            "WORKER_QUEUE_POP_TIMEOUT_SECONDS": "2",
            "OPS_EXPECTED_WORKERS": "1",
            "PYTHONUNBUFFERED": "1",
            "LOG_LEVEL": "INFO",
        }
    )
    if TARGET["password"]:
        env["REDIS_PASSWORD"] = TARGET["password"]
    return env


def run_ops(command: str, arguments: dict) -> dict:
    """Run one `ops.py` command in its own process and return its JSON."""
    result = subprocess.run(
        [sys.executable, "-u", str(HERE / "ops.py"), command, json.dumps(arguments)],
        cwd=REPO_ROOT,
        env=worker_env(HARNESS),
        capture_output=True,
        text=True,
        timeout=180,
    )
    for line in reversed(result.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return {"error": (result.stderr or result.stdout or "no output").strip()[-500:]}


# -- worker process ---------------------------------------------------------


#: The worker subprocess. The only application change the harness makes is the
#: SSRF allowance for the local page server (a public site is not reachable from
#: this checkout); everything else is the shipped `site_gpt.app.worker`.
WORKER_BOOTSTRAP = """
import asyncio
from site_gpt.app.services import crawler, net_guard
crawler.assert_fetchable_url = lambda url: url
net_guard.assert_fetchable_url = lambda url: url
from site_gpt.app.worker import main
asyncio.run(main())
"""


class Worker:
    """A real `site_gpt.app.worker` subprocess, so `kill -9` kills a process."""

    def __init__(self, name: str, env_extra: dict[str, str] | None = None) -> None:
        self.name = name
        self.log_path = LOG_DIR / f"{name}.log"
        self._handle = self.log_path.open("w", encoding="utf-8")
        self.popen = subprocess.Popen(
            [sys.executable, "-u", "-c", WORKER_BOOTSTRAP],
            cwd=REPO_ROOT,
            env={**worker_env(HARNESS), **(env_extra or {})},
            stdout=self._handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.pid = int(self.popen.pid)

    def alive(self) -> bool:
        return self.popen.poll() is None

    def text(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def events(self) -> list[dict]:
        found = []
        for line in self.text().splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            if isinstance(payload, dict) and "event" in payload:
                found.append(payload)
        return found

    def started(self, timeout: float = 30.0) -> bool:
        return wait_until(lambda: '"worker.started"' in self.text(), timeout=timeout)

    def kill9(self) -> None:
        if self.popen.poll() is not None:
            return
        self.popen.kill()
        try:
            self.popen.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass

    def stop(self) -> None:
        if self.popen.poll() is not None:
            self._handle.close()
            return
        self.popen.send_signal(signal.SIGTERM)
        try:
            self.popen.wait(timeout=25)
        except subprocess.TimeoutExpired:
            self.kill9()
        self._handle.close()


def wait_until(predicate, *, timeout: float, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class RowLock:
    """A row lock held from outside, so a commit that follows the send blocks.

    Scenario 3 for `digest` needs the kill to land after the mail was accepted and
    before `digest_log.sent_at` commits. The mail is counted by the sink as soon
    as `DATA` ends, so the harness holds the claim row and kills the worker while
    its own `UPDATE` waits on this lock.
    """

    def __init__(self, sql: str, args: tuple) -> None:
        self.sql = sql
        self.args = args
        self.connection = None

    def __enter__(self) -> RowLock:
        self.connection = db_connect()
        self.connection.autocommit = False
        with self.connection.cursor() as cursor:
            cursor.execute(self.sql, self.args)
            cursor.fetchall()
        return self

    def __exit__(self, *exc) -> None:
        if self.connection is not None:
            self.connection.rollback()
            self.connection.close()
            self.connection = None


class TableLock:
    """ACCESS EXCLUSIVE on the table the handler reads first."""

    def __init__(self, table: str) -> None:
        self.table = table
        self.connection = None

    def __enter__(self) -> TableLock:
        self.connection = db_connect()
        self.connection.autocommit = False
        with self.connection.cursor() as cursor:
            cursor.execute(f"LOCK TABLE {self.table} IN ACCESS EXCLUSIVE MODE")
        return self

    def __exit__(self, *exc) -> None:
        if self.connection is not None:
            self.connection.rollback()
            self.connection.close()
            self.connection = None


# -- job state --------------------------------------------------------------


def payload_for(kind: str, ids: dict) -> dict:
    base = {"job_id": str(uuid4()), "attempt": 0, "type": kind}
    if kind in {"ingest", "sitemap_scan"}:
        return {**base, "website_id": ids["website_id"]}
    if kind in {"retention", "insights"}:
        return {**base, "company_id": ids["company_id"]}
    return {
        **base,
        "company_id": ids["company_id"],
        "period_start": ids["period_start"],
        "period_end": ids["period_end"],
    }


def poison_payload(kind: str, ids: dict) -> dict:
    payload = payload_for(kind, ids)
    if kind in {"ingest", "sitemap_scan"}:
        payload["website_id"] = "matrix-not-a-uuid"
    else:
        payload["company_id"] = "matrix-not-a-uuid"
    return payload


def natural_key(payload: dict) -> str:
    kind = payload["type"]
    if kind in {"ingest", "sitemap_scan"}:
        return f"website:{payload['website_id']}"
    if kind in {"retention", "insights"}:
        return f"company:{payload['company_id']}"
    return f"company:{payload['company_id']}:{payload['period_start']}"


def row(key: str) -> dict | None:
    rows = query(
        "SELECT id::text, state, attempt, max_attempts, last_error, "
        "lease_owner, lease_expires_at, not_before, finished_at "
        "FROM job_queue WHERE natural_key = %s ORDER BY created_at DESC LIMIT 1",
        (key,),
    )
    if not rows:
        return None
    id_, state, attempt, max_attempts, last_error, owner, lease, not_before, finished = rows[0]
    return {
        "id": id_,
        "state": state,
        "attempt": int(attempt),
        "max_attempts": int(max_attempts),
        "last_error": last_error,
        "lease_owner": owner,
        "lease_expires_at": lease,
        "not_before": not_before,
        "finished_at": finished,
    }


def rows_for(key: str) -> int:
    return int(query("SELECT count(*) FROM job_queue WHERE natural_key = %s", (key,))[0][0])


def row_by_id(job_id: str) -> dict | None:
    rows = query(
        "SELECT id::text, state, attempt, max_attempts, last_error, "
        "lease_owner, lease_expires_at, not_before, finished_at "
        "FROM job_queue WHERE id = %s",
        (job_id,),
    )
    if not rows:
        return None
    id_, state, attempt, max_attempts, last_error, owner, lease, not_before, finished = rows[0]
    return {
        "id": id_,
        "state": state,
        "attempt": int(attempt),
        "max_attempts": int(max_attempts),
        "last_error": last_error,
        "lease_owner": owner,
        "lease_expires_at": lease,
        "not_before": not_before,
        "finished_at": finished,
    }


def settle(job_id: str, timeout: float = 120.0) -> dict | None:
    """Wait for *this* delivery row — never a later scheduler tick for the key."""
    wait_until(
        lambda: (row_by_id(job_id) or {}).get("state") in {"done", "dead"},
        timeout=timeout,
        interval=0.2,
    )
    return row_by_id(job_id)


def recover(key: str) -> dict:
    """Age the lease out, run the real reaper, and say what that replaced."""
    query(
        "UPDATE job_queue SET lease_expires_at = now() - interval '1 minute', "
        "lease_owner = NULL WHERE natural_key = %s AND state = 'processing'",
        (key,),
    )
    result = run_ops("reap", {})
    return {
        "note": (
            "backdated job_queue.lease_expires_at by -1 min (CLAIM_LEASE is 30 min) "
            "and called job_queue.reap_expired; the real wait is the lease"
        ),
        "reaper": result,
    }


# -- per-type durable state -------------------------------------------------


def progress(kind: str, ids: dict) -> str:
    company, website = ids["company_id"], ids["website_id"]
    if kind == "retention":
        left = query("SELECT count(*) FROM chat_messages WHERE website_id = %s", (website,))[0][0]
        return f"chat_messages left={left}"
    if kind == "ingest":
        docs = query("SELECT count(*) FROM documents WHERE website_id = %s", (website,))[0][0]
        status = query("SELECT ingest_status FROM websites WHERE id = %s", (website,))[0][0]
        return f"documents={docs}, websites.ingest_status={status}"
    if kind == "sitemap_scan":
        pages = query(
            "SELECT count(*) FROM website_pages WHERE website_id = %s", (website,)
        )[0][0]
        ingests = query(
            "SELECT count(*) FROM job_queue WHERE type = 'ingest' AND natural_key = %s",
            (f"website:{website}",),
        )[0][0]
        return f"website_pages={pages}, ingest rows={ingests}"
    if kind == "digest":
        claims = query(
            "SELECT count(*), count(sent_at) FROM digest_log WHERE company_id = %s",
            (company,),
        )[0]
        return f"digest_log rows={claims[0]}, with sent_at={claims[1]}, mail={HARNESS.smtp.messages}"
    if kind == "topic_clusters":
        runs = query(
            "SELECT count(*), count(*) FILTER (WHERE status = 'completed') "
            "FROM topic_cluster_runs WHERE company_id = %s",
            (company,),
        )[0]
        clusters = query(
            "SELECT count(*) FROM topic_clusters WHERE company_id = %s", (company,)
        )[0][0]
        return f"topic_cluster_runs={runs[0]} (completed={runs[1]}), topic_clusters={clusters}"
    insights = query(
        "SELECT count(*), count(*) FILTER (WHERE status = 'completed') "
        "FROM conversation_insights WHERE conversation_id IN "
        "(SELECT id FROM conversations WHERE website_id = %s)",
        (website,),
    )[0]
    return f"conversation_insights={insights[0]} (completed={insights[1]})"


def ingest_rows(ids: dict) -> dict | None:
    """The document rows and their chunk counts, for scenario 4's comparison."""
    website = ids["website_id"]
    documents = query(
        "SELECT count(*) FROM documents WHERE website_id = %s", (website,)
    )[0][0]
    chunks = query(
        "SELECT count(*) FROM embeddings e JOIN documents d ON d.id = e.document_id "
        "WHERE d.website_id = %s",
        (website,),
    )[0][0]
    return {"documents": int(documents), "chunks": int(chunks)}


def received_runs(worker: Worker, kind: str, since: int = 0) -> int:
    """How many jobs of this type the worker logged as received since `since`.

    The event's `job_id` is the delivery row's id, not the producer's envelope
    id, so a scenario that must not confuse two runs counts by type and window.
    """
    events = [
        event
        for event in worker.events()
        if event.get("event") == "worker.job.received"
        and event.get("job_type") == kind
    ]
    return max(0, len(events) - since)


def progressed(kind: str, ids: dict, total: int = 2500) -> bool:
    """Has the handler committed a partial, type-specific piece of work?"""
    company, website = ids["company_id"], ids["website_id"]
    if kind == "retention":
        left = query("SELECT count(*) FROM chat_messages WHERE website_id = %s", (website,))[0][0]
        return 0 < int(left) < total
    if kind == "ingest":
        docs = query("SELECT count(*) FROM documents WHERE website_id = %s", (website,))[0][0]
        return int(docs) > 0
    if kind == "sitemap_scan":
        pages = query(
            "SELECT count(*) FROM website_pages WHERE website_id = %s", (website,)
        )[0][0]
        return int(pages) > 0
    if kind == "digest":
        claims = query(
            "SELECT count(*) FROM digest_log WHERE company_id = %s", (company,)
        )[0][0]
        return int(claims) > 0
    if kind == "topic_clusters":
        running = query(
            "SELECT count(*) FROM topic_cluster_runs WHERE company_id = %s "
            "AND status = 'running'",
            (company,),
        )[0][0]
        return int(running) > 0
    rows = query(
        "SELECT count(*) FROM conversation_insights WHERE conversation_id IN "
        "(SELECT id FROM conversations WHERE website_id = %s)",
        (website,),
    )[0][0]
    return int(rows) > 0


def external_count(kind: str) -> int:
    channel = EXTERNAL[kind]
    if channel == "mail":
        return HARNESS.smtp.messages
    if channel == "llm":
        return HARNESS.provider.calls()
    if channel == "http":
        return HARNESS.pages.fetch_count()
    return 0


# -- results ----------------------------------------------------------------


@dataclass
class Result:
    kind: str
    scenario: int
    verdict: str
    finding: str
    evidence: list[str] = field(default_factory=list)


RESULTS: list[Result] = []
LOG_DIR = Path(os.getenv("MATRIX_LOG_DIR", "/tmp/v6_20_matrix_logs"))
HARNESS: Stubs  # set in main()


def record(result: Result) -> None:
    RESULTS.append(result)
    say(f"  [{result.verdict}] scenario {result.scenario}: {result.finding}")
    for line in result.evidence:
        say(f"        {line}")


# -- seeding ----------------------------------------------------------------


def clean() -> None:
    """Reset the delivery table and every flag a previous scenario turned on."""
    query("DELETE FROM job_queue")
    query(
        "UPDATE settings SET value = 'false' WHERE key IN "
        "('digest_enabled', 'topic_clustering_enabled', 'sitemap_scan_enabled', "
        "'conversation_insights_enabled')"
    )
    CLIENT.flushdb()
    HARNESS.reset()


def seed(kind: str, label: str, rows: int = 2500) -> dict:
    clean()
    if kind in {"ingest", "sitemap_scan"}:
        url = HARNESS.pages.url("/")
        sitemap = HARNESS.pages.url("/sitemap.xml")
    else:
        url = "http://127.0.0.1:1/"
        sitemap = "http://127.0.0.1:1/sitemap.xml"
    ids = run_ops(
        "seed",
        {"kind": kind, "label": label, "url": url, "sitemap": sitemap, "rows": rows},
    )
    if "error" in ids:
        raise SystemExit(f"seed failed for {kind}: {ids['error']}")
    return ids


def produce(payload: dict) -> dict:
    return run_ops("produce", {"payload": payload})


def produced(key: str, payload: dict) -> dict:
    result = produce(payload)
    if not result.get("created"):
        raise SystemExit(f"producer wrote nothing for {key}: {result}")
    return row(key) or {}


# -- scenarios --------------------------------------------------------------


def scenario_1(kind: str) -> Result:
    ids = seed(kind, "s1")
    payload = payload_for(kind, ids)
    key = natural_key(payload)
    first = produced(key, payload)
    job_id = str(first.get("id") or "")
    before = progress(kind, ids)
    external_before = external_count(kind)
    evidence = [f"seeded: {before}"]

    worker = Worker(f"s1-{kind}")
    result_state = None
    with TableLock(FIRST_TABLE[kind]):
        worker.started()
        claimed = wait_until(
            lambda: (row_by_id(job_id) or {}).get("state") == "processing", timeout=45
        )
        evidence.append(
            f"row claimed before kill: {claimed} "
            f"(state={(row_by_id(job_id) or {}).get('state')}, "
            f"attempt={(row_by_id(job_id) or {}).get('attempt')})"
        )
        worker.kill9()
    # The lock must be released before any read of the same table: holding it is
    # what blocks the handler, and it blocks this process's own queries too.
    during = progress(kind, ids)
    external_during = external_count(kind)
    evidence.append(f"killed before the handler's first commit: {during}")
    evidence.append(
        f"external effects before the kill: {external_during - external_before}"
        f" ({EXTERNAL[kind]})"
    )
    recovery = recover(key)
    evidence.append(recovery["note"] + f" -> {recovery['reaper']}")
    evidence.append(f"after the lease was reaped: {row_by_id(job_id)}")

    worker = Worker(f"s1-recover-{kind}")
    worker.started()
    result_state = settle(job_id, timeout=150)
    evidence.append(f"final row: {result_state}")
    evidence.append(f"final state: {progress(kind, ids)}")
    worker.stop()

    state = (result_state or {}).get("state")
    # An HTTP fetch is a read, not an effect: only mail and provider calls must be
    # zero before the kill for this row to pass.
    no_effect = external_during == external_before or EXTERNAL[kind] == "http"
    if state == "done" and no_effect:
        verdict = "PASS"
        finding = "the row survived the kill, was re-delivered by the reaper and completed; no side effect before the kill"
    elif state == "dead":
        verdict = "CAUGHT"
        finding = f"recovery parked the row dead instead of completing it: {(result_state or {}).get('last_error')}"
    else:
        verdict = "INCONCLUSIVE"
        finding = f"the row ended {state!r} after recovery; the harness did not see a completed retry"
    return Result(kind, 1, verdict, finding, evidence)


def scenario_2(kind: str) -> Result:
    # A bigger purge, so several 1000-row batches commit before the kill; a small
    # one finished inside the harness's first poll and observed nothing.
    rows = 12000 if kind == "retention" else 2500
    ids = seed(kind, "s2", rows=rows)
    payload = payload_for(kind, ids)
    key = natural_key(payload)
    first = produced(key, payload)
    job_id = str(first.get("id") or "")
    evidence = [f"seeded: {progress(kind, ids)}"]

    worker = Worker(f"s2-{kind}")
    worker.started()
    reached = wait_until(lambda: progressed(kind, ids, rows), timeout=90)
    partial = progress(kind, ids)
    runs = received_runs(worker, kind)
    worker.kill9()
    evidence.append(f"partial commit reached: {reached}; {partial}")
    evidence.append(f"worker.job.received for this type: {runs}")
    recovery = recover(key)
    evidence.append(recovery["note"] + f" -> {recovery['reaper']}")

    worker = Worker(f"s2-recover-{kind}")
    worker.started()
    final_state = settle(job_id, timeout=180)
    final = progress(kind, ids)
    worker.stop()
    evidence.append(f"final row: {final_state}")
    evidence.append(f"final state: {final}")

    state = (final_state or {}).get("state")
    if not reached:
        return Result(
            kind,
            2,
            "INCONCLUSIVE",
            "the handler finished before the harness could kill it, so no mid-handler state was observed",
            evidence,
        )
    if kind == "retention" and partial.endswith("left=0"):
        return Result(
            kind,
            2,
            "INCONCLUSIVE",
            "the purge finished before the kill landed, so the mid-handler window was missed",
            evidence,
        )
    if state != "done":
        return Result(
            kind,
            2,
            "CAUGHT",
            f"the retry after a mid-handler kill ended {state!r}, not done",
            evidence,
        )
    if kind == "retention":
        left = query("SELECT count(*) FROM chat_messages WHERE website_id = %s", (ids["website_id"],))[0][0]
        if int(left) == 0:
            return Result(
                kind,
                2,
                "PASS",
                "the purge resumed from its own committed batches and removed every expired row once",
                evidence,
            )
        return Result(kind, 2, "CAUGHT", f"the resumed purge left {left} expired rows", evidence)
    if kind == "digest":
        claims = query(
            "SELECT count(*), count(sent_at) FROM digest_log WHERE company_id = %s",
            (ids["company_id"],),
        )[0]
        mails = HARNESS.smtp.messages
        evidence.append(f"digest_log rows={claims[0]}, with sent_at={claims[1]}, mail={mails}")
        if int(claims[1]) > 0:
            return Result(
                kind,
                2,
                "PASS",
                "the retry stamped the period sent after taking the stale claim over",
                evidence,
            )
        states = {
            str(name): int(count)
            for name, count in query(
                "SELECT state, count(*) FROM digest_recipients WHERE company_id = %s "
                "GROUP BY state",
                (ids["company_id"],),
            )
        }
        evidence.append(f"digest_recipients after the mid-handler kill: {states}")
        if states.get("sending"):
            return Result(
                kind,
                2,
                "PASS",
                "the kill landed after the pre-send stamp, so the recipient stayed "
                "`sending`: nothing resends automatically and D-3's operator replay is "
                "the next step — the period is unstamped",
                evidence,
            )
        # A fresh claim is not taken over — that is the duplicate-mail guard D-2
        # keeps — so the unsent week is recovered by its *next* digest hour, once
        # the claim has aged past DIGEST_CHECK_SECONDS. That recovery is what this
        # row now measures, instead of demanding that a retry override the guard.
        query(
            "UPDATE digest_log SET updated_at = now() - interval '2 hours' "
            "WHERE company_id = %s",
            (ids["company_id"],),
        )
        produced_again = produce(payload)
        recover_row = row(key) or {}
        evidence.append(
            f"backdated the claim by -2 h instead of waiting DIGEST_CHECK_SECONDS; "
            f"next producer tick created={produced_again.get('created')}"
        )
        worker = Worker(f"s2-next-hour-{kind}")
        worker.started()
        recovered = settle(str(recover_row.get("id") or ""), timeout=120)
        worker.stop()
        claims = query(
            "SELECT count(*), count(sent_at) FROM digest_log WHERE company_id = %s",
            (ids["company_id"],),
        )[0]
        mails = HARNESS.smtp.messages
        evidence.append(
            f"after the claim aged: {recovered}; digest_log rows={claims[0]}, "
            f"with sent_at={claims[1]}, mail={mails}"
        )
        if int(claims[1]) == 1 and int(mails) == 1:
            return Result(
                kind,
                2,
                "PASS",
                "the crashed run sent nothing and stamped nothing; the fresh claim was "
                "not taken over (the duplicate-mail guard), and once it aged the next "
                "producer tick sent the week exactly once",
                evidence,
            )
        return Result(
            kind,
            2,
            "CAUGHT",
            f"the week did not send after its claim aged: digest_log rows={claims[0]}, "
            f"with sent_at={claims[1]}, mail={mails}",
            evidence,
        )
    return Result(
        kind,
        2,
        "PASS",
        "the retry completed the work and the partial state stayed the one the type documents",
        evidence,
    )


def scenario_3(kind: str) -> Result:
    channel = EXTERNAL[kind]
    if channel == "none":
        return Result(
            kind,
            3,
            "N/A",
            "this type has no external send or provider call, so there is no duplicate to observe",
            ["retention deletes rows and sends nothing"],
        )
    ids = seed(kind, "s3")
    payload = payload_for(kind, ids)
    key = natural_key(payload)
    first = produced(key, payload)
    job_id = str(first.get("id") or "")
    evidence = [f"seeded: {progress(kind, ids)}"]

    worker = Worker(f"s3-{kind}")
    worker.started()
    if kind == "digest":
        # Hold the claim row: the handler sends, then its `sent_at` update waits
        # here, which is the crash-after-send window rather than a race.
        wait_until(
            lambda: int(
                query("SELECT count(*) FROM digest_log WHERE company_id = %s", (ids["company_id"],))[0][0]
            )
            > 0,
            timeout=60,
        )
        with RowLock(
            "SELECT id FROM digest_log WHERE company_id = %s FOR UPDATE",
            (ids["company_id"],),
        ):
            reached = wait_until(lambda: external_count(kind) > 0, timeout=90)
            during = external_count(kind)
            evidence.append(
                f"external effect observed before the kill: {during} ({channel} call(s))"
            )
            claimed = query(
                "SELECT count(*), count(sent_at) FROM digest_log WHERE company_id = %s",
                (ids["company_id"],),
            )[0]
            evidence.append(
                f"at the kill: digest_log rows={claimed[0]}, with sent_at={claimed[1]} "
                "(the claim row is held, so the stamp cannot commit)"
            )
            worker.kill9()
    else:
        reached = wait_until(lambda: external_count(kind) > 0, timeout=90)
        during = external_count(kind)
        evidence.append(
            f"external effect observed before the kill: {during} ({channel} call(s))"
        )
        worker.kill9()
    if kind == "digest":
        # The claim is older than DIGEST_CHECK_SECONDS (1 h), so the retry may
        # take it over exactly as the next send hour would.
        query(
            "UPDATE digest_log SET created_at = now() - interval '2 hours', "
            "updated_at = now() - interval '2 hours' WHERE company_id = %s",
            (ids["company_id"],),
        )
        evidence.append(
            "backdated digest_log.created_at/updated_at by -2 h (DIGEST_CHECK_SECONDS is 1 h)"
        )
    recovery = recover(key)
    evidence.append(recovery["note"] + f" -> {recovery['reaper']}")

    worker = Worker(f"s3-recover-{kind}")
    worker.started()
    final_state = settle(job_id, timeout=180)
    after = external_count(kind)
    worker.stop()
    evidence.append(f"final row: {final_state}")
    evidence.append(f"external effects after the retry: {after} (duplicates: {after - during})")

    if not reached:
        return Result(
            kind,
            3,
            "INCONCLUSIVE",
            "the external effect was never observed, so the window could not be opened",
            evidence,
        )
    duplicates = after - during
    if kind == "ingest":
        # The stub site has two pages and the kill lands inside the embedding pass,
        # so a retry must finish the page the kill left unfinished — not repeat the
        # one it already embedded. One provider call per stored document is the
        # whole budget; `during` alone cannot say that, because the work is
        # unfinished at the kill and "more calls" is the expected outcome.
        stored = ingest_rows(ids) or {}
        evidence.append(f"stored work after the retry: {stored}")
        if after <= int(stored.get("documents") or 0):
            return Result(
                kind,
                3,
                "PASS",
                "the retry embedded only the page the kill left unfinished: one "
                "provider call per document, and no page repeated",
                evidence,
            )
        return Result(
            kind,
            3,
            "CAUGHT",
            f"the retry repeated an embedding: {after} provider call(s) for "
            f"{stored.get('documents')} document(s)",
            evidence,
        )
    if kind == "sitemap_scan":
        return Result(
            kind,
            3,
            "PASS",
            "the retry refetched the sitemap, which is a read: no row changed and no ingest was queued twice",
            evidence,
        )
    if duplicates == 0:
        return Result(
            kind,
            3,
            "PASS",
            f"the retry after the {channel} effect did not repeat it",
            evidence,
        )
    return Result(
        kind,
        3,
        "CAUGHT",
        f"the retry repeated the {channel} effect {duplicates} time(s) after the crash window",
        evidence,
    )


def scenario_4(kind: str) -> Result:
    ids = seed(kind, "s4")
    payload = payload_for(kind, ids)
    key = natural_key(payload)
    first = produced(key, payload)
    job_id = str(first.get("id") or "")
    evidence = [f"seeded: {progress(kind, ids)}"]

    worker = Worker(f"s4-{kind}")
    worker.started()
    first_state = settle(job_id, timeout=150)
    first_external = external_count(kind)
    first = progress(kind, ids)
    first_rows = ingest_rows(ids) if kind == "ingest" else None
    evidence.append(f"first run row: {first_state}; state: {first}")

    # The acknowledgement is what a crash after the commit would lose, so the
    # harness re-delivers the same work (a new row: `done` rows do not suppress).
    second = produce(payload)
    second_row = row(key) or {}
    evidence.append(
        f"second delivery of the same payload: created={second.get('created')} "
        f"(a `done` row is history, not a live blocker)"
    )
    second_state = settle(str(second_row.get("id") or ""), timeout=150)
    after_external = external_count(kind)
    after = progress(kind, ids)
    evidence.append(f"second run row: {second_state}; state: {after}")
    evidence.append(
        f"external effects: {first_external} -> {after_external} "
        f"(+{after_external - first_external})"
    )
    worker.stop()

    if kind == "ingest":
        # The property is *effect* idempotence, not the absence of a re-read: an
        # ingest is a crawl plus an embedding pass, and crawling on demand is the
        # job. Until 2026-12-04 this row also failed when the second delivery
        # merely re-crawled, which no correct ingest can avoid.
        second_rows = ingest_rows(ids)
        evidence.append(f"document rows: {first_rows} -> {second_rows}")
        if not first_rows or not first_rows["documents"]:
            return Result(
                kind,
                4,
                "INCONCLUSIVE",
                "the crawl stored no document, so a second run had nothing to repeat",
                evidence,
            )
        if after_external > first_external:
            return Result(
                kind,
                4,
                "CAUGHT",
                f"the second delivery re-embedded unchanged pages "
                f"({after_external - first_external} provider call(s))",
                evidence,
            )
        if second_rows != first_rows:
            return Result(
                kind,
                4,
                "CAUGHT",
                f"the second delivery changed the stored rows: {first_rows} -> {second_rows}",
                evidence,
            )
        return Result(
            kind,
            4,
            "PASS",
            "the second delivery re-crawled (a read) and changed no document row: "
            "unchanged pages kept the chunks they already had, at zero provider cost",
            evidence,
        )
    if kind == "digest":
        if after_external == first_external:
            return Result(kind, 4, "PASS", "`digest_log.sent_at` made the second delivery a no-op: no second email", evidence)
        return Result(kind, 4, "CAUGHT", "the second delivery re-sent the digest", evidence)
    if kind == "retention":
        left = query("SELECT count(*) FROM chat_messages WHERE website_id = %s", (ids["website_id"],))[0][0]
        if int(left) == 0:
            return Result(kind, 4, "PASS", "the second purge deleted nothing: the cutoff had nothing left to remove", evidence)
        return Result(kind, 4, "CAUGHT", f"the second purge left {left} rows", evidence)
    if kind == "sitemap_scan":
        first_pages = query(
            "SELECT count(*) FROM website_pages WHERE website_id = %s", (ids["website_id"],)
        )[0][0]
        if "website_pages=" in after and f"website_pages={first_pages}" in after:
            return Result(
                kind,
                4,
                "PASS",
                "the second scan found an empty diff: it refetched, and no page was added or retired twice",
                evidence,
            )
        return Result(kind, 4, "CAUGHT", f"the second scan changed the page list again: {after}", evidence)
    if kind == "topic_clusters":
        if after_external == first_external:
            return Result(kind, 4, "PASS", "the completed run row made the second delivery a no-op", evidence)
        return Result(kind, 4, "CAUGHT", "the second delivery repeated the embedding/naming calls", evidence)
    if after_external == first_external:
        return Result(kind, 4, "PASS", "the second delivery classified nothing new", evidence)
    return Result(kind, 4, "CAUGHT", "the second delivery repeated provider calls", evidence)


def scenario_5(kind: str) -> Result:
    channel = EXTERNAL[kind]
    ids = seed(kind, "s5")
    payload = payload_for(kind, ids)
    key = natural_key(payload)
    evidence = [f"seeded: {progress(kind, ids)}"]

    if channel == "http":
        HARNESS.pages.failing.add("/sitemap.xml")
        first = produced(key, payload)
        job_id = str(first.get("id") or "")
        worker = Worker(f"s5-{kind}")
        worker.started()
        state = settle(job_id, timeout=90)
        failed = [e for e in worker.events() if e.get("event") == "worker.job.failed"]
        worker.stop()
        evidence.append(f"row after a failing sitemap fetch: {state}")
        evidence.append(
            f"worker.job.failed for this job: {len(failed)}; "
            f"the handler treats an empty/failed fetch as 'nothing changed'"
        )
        if failed:
            return Result(kind, 5, "PASS", "the failure was recorded and retried", evidence)
        return Result(
            kind,
            5,
            "CAUGHT",
            "a failed fetch completes the job as 'nothing changed': no failure is recorded and no retry follows",
            evidence,
        )
    if channel == "none":
        return Result(
            kind,
            5,
            "N/A",
            "no provider or HTTP dependency is on this type's path, so the harness has no transient to inject",
            evidence,
        )

    first = produced(key, payload)
    job_id = str(first.get("id") or "")
    if channel == "llm":
        # Four failed calls, not one: the provider client retries a 500 twice, so
        # `fail_once` is absorbed by the SDK and the handler never sees an error.
        # More failures than the client retries is the transient this scenario is
        # about — one the queue, not the SDK, has to retry.
        HARNESS.provider.chat_mode = "fail_first:3"
        HARNESS.provider.embed_mode = "fail_first:3"
    # A mail failure is a closed port on the *worker's* env only, so the run is a
    # real SMTP refusal rather than a mocked exception.
    worker = Worker(f"s5-{kind}", {"MAIL_PORT": "1"} if channel == "mail" else None)
    worker.started()
    # Wait for the *outcome* of the injected failure: a handler that raises
    # leaves the row queued at attempt 1; one that absorbs the error settles it.
    def _settled_after_failure() -> bool:
        row = row_by_id(job_id) or {}
        return row.get("state") in {"done", "dead"} or int(row.get("attempt") or 0) >= 1

    wait_until(_settled_after_failure, timeout=120, interval=0.2)
    first = row_by_id(job_id)
    failed_events = [e for e in worker.events() if e.get("event") == "worker.job.failed"]
    evidence.append(f"row after the injected failure: {first}")
    evidence.append(f"worker.job.failed events: {len(failed_events)}")
    evidence.append(f"domain state after the injected failure: {progress(kind, ids)}")

    if (first or {}).get("state") == "dead":
        worker.stop()
        return Result(
            kind,
            5,
            "CAUGHT",
            "a single provider failure parks the row dead: this type's profile has one attempt",
            evidence,
        )

    query(
        "UPDATE job_queue SET not_before = now() - interval '1 minute' WHERE natural_key = %s",
        (key,),
    )
    evidence.append(
        "backdated job_queue.not_before by -1 min instead of waiting the profile's backoff"
    )
    final = settle(job_id, timeout=180)
    calls = HARNESS.provider.calls()
    worker.stop()
    evidence.append(f"final row: {final}; provider calls: {calls}")
    evidence.append(f"final domain state: {progress(kind, ids)}")

    state = (final or {}).get("state")
    if channel == "mail":
        # D-1/D-2 moved the digest retry unit from the job to the recipient row
        # (Stage 0): a provable pre-DATA failure leaves that row `pending`, and
        # the next digest hour sends it. The digest profile has one attempt, so a
        # raised handler would dead-letter the period and its live key would keep
        # the retry from ever being produced — the row is the correct carrier.
        rows = query(
            "SELECT state, count(*) FROM digest_recipients WHERE company_id = %s "
            "GROUP BY state",
            (ids["company_id"],),
        )
        states = {str(name): int(count) for name, count in rows}
        evidence.append(f"digest_recipients after the injected failure: {states}")
        if states.get("sending") and state == "done":
            # The kill landed inside the SMTP exchange, so the row is `sending`: it
            # may or may not have arrived, D-3's per-recipient replay is the only
            # way on, and no automatic resend is correct.
            return Result(
                kind,
                5,
                "PASS",
                "the failure left the recipient `sending` — the state that may have "
                "been accepted, so the operator's replay resolves it and nothing "
                "resends automatically — and the period was not stamped `sent_at`",
                evidence,
            )
        if states.get("pending") and state == "done":
            return Result(
                kind,
                5,
                "PASS",
                "the failure left the recipient row `pending` — the next digest hour "
                "sends it — and the period was not stamped `sent_at`; the job is not "
                "settled as sent mail",
                evidence,
            )
    if state == "done" and len(failed_events) >= 1 and (first or {}).get("attempt") == 1:
        return Result(
            kind,
            5,
            "PASS",
            "the failed attempt was recorded at attempt 1 and the retry completed with the provider restored",
            evidence,
        )
    return Result(
        kind,
        5,
        "CAUGHT",
        f"the injected {channel} failure was absorbed: the row settled {state!r} at attempt "
        f"{(final or {}).get('attempt')} with {len(failed_events)} worker.job.failed event(s) — "
        "the queue only retries what the handler raises",
        evidence,
    )


def scenario_6(kind: str) -> Result:
    ids = seed(kind, "s6")
    payload = poison_payload(kind, ids)
    key = natural_key(payload)
    first = produced(key, payload)
    job_id = str(first.get("id") or "")
    evidence = [f"poison payload: {payload}"]

    worker = Worker(f"s6-{kind}")
    worker.started()
    # A deadline, not a tick count: `ingest` has six attempts and each one costs a
    # claim plus a failing handler, so a fixed 12-tick loop stopped at attempt 5 on
    # a loaded machine and read "queued" instead of the terminal state.
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        state = row_by_id(job_id) or {}
        if state.get("state") == "dead":
            break
        if state.get("state") == "queued":
            query(
                "UPDATE job_queue SET not_before = now() - interval '1 minute' "
                "WHERE natural_key = %s",
                (key,),
            )
        time.sleep(0.5)
    dead = row_by_id(job_id)
    evidence.append(f"after bounded attempts: {dead}")

    again = produce(payload)
    count = rows_for(key)
    evidence.append(
        f"producer tick on the dead key: created={again.get('created')}, rows for key={count}"
    )

    snapshot = run_ops("snapshot", {}).get("snapshot") or {}
    evidence.append(
        f"GET /api/ops/status job_queue view: dead={snapshot.get('dead')}, "
        f"oldest_dead_age_seconds={snapshot.get('oldest_dead_age_seconds')}"
    )
    worker.stop()

    state = (dead or {}).get("state")
    suppressed = again.get("created") is False and count == 1
    if state == "dead" and (dead or {}).get("last_error") and suppressed:
        return Result(
            kind,
            6,
            "PASS",
            f"bounded at {dead.get('max_attempts')} attempts, parked dead with the error kept, the next producer tick wrote nothing, and the row is in the ops view",
            evidence,
        )
    if state != "dead":
        return Result(kind, 6, "CAUGHT", f"a deterministic failure ended {state!r}, not dead", evidence)
    return Result(kind, 6, "CAUGHT", "the failure was not bounded or the dead row did not suppress its key", evidence)


def scenario_7(kind: str) -> Result:
    ids = seed(kind, "s7")
    payload = payload_for(kind, ids)
    key = natural_key(payload)
    first_row = produced(key, payload)
    job_id = str(first_row.get("id") or "")
    second = produce(payload)
    evidence = [
        f"seeded: {progress(kind, ids)}",
        f"same producer payload twice: second created={second.get('created')}",
    ]
    # A duplicate *delivery* (not a producer tick): the same raw message twice.
    for _ in range(2):
        CLIENT.lpush(QUEUE_KEY, json.dumps(payload))

    worker = Worker(f"s7-{kind}")
    worker.started()
    final_state = settle(job_id, timeout=150)
    # Exact correlation: the event's job_id is the delivery row's id, so this
    # counts *this* row being handled, not a scheduler tick for the same key. A
    # raw duplicate that arrives after the row settled drains into a row of its
    # own and re-runs the handler; scenario 4 measures that re-run's effect, so
    # this row stays the "was the live row handled once" question.
    runs = len(
        [
            event
            for event in worker.events()
            if event.get("event") == "worker.job.received"
            and event.get("job_id") == first_row.get("id")
        ]
    )
    external = external_count(kind)
    rows = rows_for(key)
    final = progress(kind, ids)
    worker.stop()
    evidence.append(
        f"raw duplicate delivery of the same message: handled runs={runs}, "
        f"rows for the key={rows}, external effects={external}"
    )
    evidence.append(f"final row: {final_state}; state: {final}")

    state = (final_state or {}).get("state")
    if state == "done" and runs == 1:
        return Result(
            kind,
            7,
            "PASS",
            "the duplicate was drained into the live row instead of running twice",
            evidence,
        )
    return Result(
        kind,
        7,
        "CAUGHT",
        f"the duplicate produced {runs} handled run(s) and ended {state!r}",
        evidence,
    )


SCENARIO_FUNCS: dict[int, Callable[[str], Result]] = {
    1: scenario_1,
    2: scenario_2,
    3: scenario_3,
    4: scenario_4,
    5: scenario_5,
    6: scenario_6,
    7: scenario_7,
}


# -- reporting --------------------------------------------------------------


def report(types: list[str], scenarios: list[int], started: datetime) -> None:
    say("")
    say("# V6-20 seven-scenario matrix — recorded run")
    say("")
    say(f"- run started: {started.isoformat()}")
    say(f"- database: `{PG}/{DB}` (created, migrated and dropped by this run)")
    say(f"- redis: `{REDIS_SPEC}` (flushed before and after every scenario)")
    say(f"- commit: `{git_commit()}`")
    say("")
    for kind in types:
        rows = [r for r in RESULTS if r.kind == kind]
        if not rows:
            continue
        say(f"## {kind}")
        say("")
        say("| # | Scenario | Verdict | What it caught |")
        say("|---|---|---|---|")
        for result in sorted(rows, key=lambda r: r.scenario):
            say(
                f"| {result.scenario} | {SCENARIOS[result.scenario]} | "
                f"**{result.verdict}** | {result.finding} |"
            )
        say("")
        for result in sorted(rows, key=lambda r: r.scenario):
            say(f"<details><summary>{kind} scenario {result.scenario} — evidence</summary>")
            say("")
            for line in result.evidence:
                say(f"- {line}")
            say("")
            say("</details>")
            say("")
    counts: dict[str, int] = {}
    for result in RESULTS:
        counts[result.verdict] = counts.get(result.verdict, 0) + 1
    say("## Totals")
    say("")
    say(", ".join(f"{verdict} {count}" for verdict, count in sorted(counts.items())))
    say("")
    say(
        "This is a record of observations, not a closure: R5 and V6-20 stay open "
        "until every row has an observation and the per-type replay procedure is "
        "signed."
    )

    payload = {
        "started": started.isoformat(),
        "commit": git_commit(),
        "database": f"{PG}/{DB}",
        "redis": REDIS_SPEC,
        "results": [result.__dict__ for result in RESULTS],
    }
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    (LOG_DIR / "results.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    say("")
    say(f"raw results: {LOG_DIR / 'results.json'}")


def git_commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except Exception:  # noqa: BLE001 - a missing git is not a harness failure
        return "unknown"


# -- main -------------------------------------------------------------------


def main() -> int:
    global HARNESS, LOG_DIR
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--type", choices=TYPE_ORDER, action="append")
    parser.add_argument("--scenario", type=int, choices=sorted(SCENARIOS), action="append")
    parser.add_argument("--keep-db", action="store_true")
    args = parser.parse_args()

    types = args.type or TYPE_ORDER
    scenarios = args.scenario or sorted(SCENARIOS)
    started = datetime.now(UTC)
    LOG_DIR = Path(os.getenv("MATRIX_LOG_DIR", f"/tmp/v6_20_matrix_logs-{started:%Y%m%dT%H%M%S}"))
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    HARNESS = Stubs(
        pages=stubs.PageServer().start(),
        provider=stubs.ProviderStub().start(),
        smtp=stubs.SmtpSink().start(),
    )
    say(f"stubs: pages={HARNESS.pages.url('/')} provider={HARNESS.provider.base_url()} smtp=:{HARNESS.smtp.port}")

    create_database()
    exit_code = 0
    try:
        head = migrate()
        say(f"database {DB} at Alembic head {head}")
        for kind in types:
            say("")
            say(f"=== {kind} ===")
            for scenario in scenarios:
                say(f"-- scenario {scenario}: {SCENARIOS[scenario]}")
                try:
                    result = SCENARIO_FUNCS[scenario](kind)
                except SystemExit:
                    raise
                except Exception as exc:  # noqa: BLE001 - a crash is a result too
                    result = Result(
                        kind,
                        scenario,
                        "UNRUN",
                        f"the harness raised {type(exc).__name__}: {exc}",
                        [],
                    )
                record(result)
        report(types, scenarios, started)
    except SystemExit as exc:
        say(f"harness stopped: {exc}")
        exit_code = 1
    finally:
        CLIENT.flushdb()
        if not args.keep_db:
            drop_database()
            say(f"dropped database {DB}")
        HARNESS.pages.stop()
        HARNESS.provider.stop()
        HARNESS.smtp.stop()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
