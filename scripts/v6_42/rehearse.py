#!/usr/bin/env python
"""V6-42 backup and restore rehearsal: a restore, not a backup-and-hope.

Plan invariant #8 says a backup job that succeeded is not restore evidence, so
this script takes a backup and then **restores it into a second, separate
throwaway database** and checks what came back. Nothing here trusts the backup
step's own success.

What it does, in order:

1. **Refuses a foreign database before connecting.** Both database names must
   start with `v6_backup_`; `scripts/db_guard.require_disposable` exits 2
   otherwise, before any connection is opened. The script creates, uses and
   drops only databases it made itself.
2. **Seeds** a throwaway database (one row per application table) and a
   throwaway upload volume with the layout `api/upload.py` writes.
3. **Backs up**: a logical `pg_dump` and a `tar` archive of the upload volume,
   each encrypted with `openssl enc` (AES-256, PBKDF2) using a passphrase taken
   from the environment — never from argv, never written into an artifact, the
   log or the report. The plaintext never reaches the disk: the dump and the
   archive are piped straight into `openssl`.
4. **Restores** the encrypted artifacts into a second throwaway database and a
   separate directory, again through a pipe.
5. **Checks** what came back:
   * the restored `alembic_version` equals the single head read from the
     migration chain, and `alembic upgrade head` against it is a no-op;
   * every application table's row count matches the source, table by table;
   * every `attachments` row has its file in the restored upload volume and
     every restored file has a row — plus a **negative control** that runs the
     same check against a deliberately empty volume, so a check that cannot fail
     proves nothing;
   * the application boots against the restored database and answers `/health`
     and `/health/ready`;
   * the 30-day backup expiry is exercised on the rehearsal's own backup store.
6. **Reports**: a machine-readable JSON result and a short Markdown evidence
   report with the recovery point, the measured durations, the integrity
   checks, the RPO/RTO comparison and the owner.

Usage:

    V6_42_BACKUP_PASSPHRASE=… uv run python scripts/v6_42/rehearse.py

    bash scripts/v6_42/run.sh              # the whole rehearsal
    bash scripts/v6_42/run.sh --keep       # leave the databases for debugging

Exit codes: 0 every check passed, 1 a check failed, 2 the run was refused.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import db_guard  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

#: Every database this script creates, uses and drops starts with this.
PREFIX = "v6_backup_"
SOURCE_DB = os.getenv("V6_42_SOURCE_DB", "v6_backup_source")
RESTORE_DB = os.getenv("V6_42_RESTORE_DB", "v6_backup_restore")
#: The passphrase's *name* is fixed; its value only ever exists in the
#: environment of the `openssl` child process.
PASSPHRASE_VAR = "V6_42_BACKUP_PASSPHRASE"
#: The PostgreSQL server this run may create its own databases on.
BASE_URL_VAR = "V6_42_DATABASE_URL"

#: Recorded decision D3: 24-hour recovery point objective, 8-hour recovery time
#: objective, daily backups.
RPO_HOURS = 24
RTO_HOURS = 8
#: Recorded decision D7: backups are kept 30 days.
RETENTION_DAYS = 30
#: The single approver named in `docs/preflight-v6.md` → Recorded decisions.
OWNER = "Jacky"

#: `openssl enc` parameters. The iteration count is pinned so a restore months
#: later uses the same derivation.
OPENSSL_CIPHER = "aes-256-cbc"
PBKDF2_ITERATIONS = 200_000
#: The container image used when `pg_dump`/`psql` are not on the host PATH.
POSTGRES_IMAGE = os.getenv("V6_42_PG_IMAGE", "postgres:16-alpine")
#: How the container reaches the host's PostgreSQL (Docker Desktop).
CONTAINER_HOST = os.getenv("V6_42_CONTAINER_HOST", "host.docker.internal")

EVIDENCE_DIR = ROOT / "scripts" / "v6_42" / "evidence"


def say(message: str = "") -> None:
    print(message, flush=True)


# -- checks -----------------------------------------------------------------


@dataclass
class Check:
    """One named check and what it observed."""

    name: str
    ok: bool
    detail: str = ""

    def as_dict(self) -> dict:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


@dataclass
class Report:
    """The evidence the rehearsal produces, collected as it runs."""

    checks: list[Check] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append(Check(name=name, ok=bool(ok), detail=detail))
        mark = "ok" if ok else "FAIL"
        say(f"  [{mark}] {name}" + (f" — {detail}" if detail else ""))
        return bool(ok)

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)


# -- PostgreSQL tooling ------------------------------------------------------


def psycopg2_url(base: str, database: str) -> str:
    """`base` with `database` swapped and the plain psycopg2 driver."""
    return (
        make_url(base)
        .set(database=database, drivername="postgresql")
        .render_as_string(hide_password=False)
    )


class PgTools:
    """`pg_dump` and `psql`, from the host PATH or a PostgreSQL container.

    `pg_dump` is not installed on the machine this rehearsal was recorded on,
    so the fallback is the `postgres:16-alpine` image, whose client reaches the
    host's server over `host.docker.internal`. The connection is passed in the
    environment (PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE), never as a URL
    with the password in it, so the secret appears in no process list — for the
    container it travels in an `--env-file` with mode 0600.
    """

    def __init__(self, base: str, workdir: Path) -> None:
        url = make_url(base)
        self.host = url.host or "127.0.0.1"
        self.port = str(url.port or 5432)
        self.user = url.username or "postgres"
        self.password = url.password or ""
        self.workdir = workdir
        self.mode = (
            "path"
            if shutil.which("pg_dump") and shutil.which("psql")
            else "docker"
        )
        if self.mode == "docker" and not shutil.which("docker"):
            raise SystemExit(
                "neither pg_dump/psql nor docker is available; this rehearsal "
                "needs a PostgreSQL client"
            )

    def _env_file(self, database: str) -> Path:
        """A 0600 file with the connection for `database`."""
        if "\n" in self.password or "\r" in self.password:
            raise SystemExit("the database password contains a newline; refusing")
        path = self.workdir / f"pg-{database}.env"
        lines = [
            f"PGHOST={CONTAINER_HOST if self.mode == 'docker' else self.host}",
            f"PGPORT={self.port}",
            f"PGUSER={self.user}",
            f"PGPASSWORD={self.password}",
            f"PGDATABASE={database}",
        ]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        path.chmod(0o600)
        return path

    def _wrap(
        self, tool: str, extra: list[str], database: str
    ) -> tuple[list[str], dict]:
        """The command and the environment for one client call."""
        env = {**os.environ, "PGDATABASE": database}
        if self.mode == "docker":
            env_file = self._env_file(database)
            command = [
                "docker",
                "run",
                "--rm",
                "-i",
                "--env-file",
                str(env_file),
                POSTGRES_IMAGE,
                tool,
                *extra,
            ]
            return command, env
        env.update(
            {
                "PGHOST": self.host,
                "PGPORT": self.port,
                "PGUSER": self.user,
                "PGPASSWORD": self.password,
            }
        )
        return [tool, *extra], env

    def dump_command(self, database: str) -> tuple[list[str], dict]:
        """A plain-format dump on stdout, without ownership or privileges."""
        return self._wrap(
            "pg_dump",
            ["--format=plain", "--no-owner", "--no-privileges"],
            database,
        )

    def restore_command(self, database: str) -> tuple[list[str], dict]:
        """`psql` reading the dump from stdin, stopping at the first error."""
        return self._wrap(
            "psql",
            ["-v", "ON_ERROR_STOP=1", "-q", "-f", "-"],
            database,
        )


# -- streaming helpers -------------------------------------------------------


def pump(reader, writer, digest) -> int:
    """Copy `reader` into `writer`, hashing the bytes on the way."""
    total = 0
    while True:
        chunk = reader.read(65536)
        if not chunk:
            break
        digest.update(chunk)
        writer.write(chunk)
        total += len(chunk)
    writer.flush()
    return total


def openssl_command(*, decrypt: bool) -> list[str]:
    """The `openssl enc` invocation. The passphrase comes from the
    environment by name, so it is in no process list."""
    command = [
        "openssl",
        "enc",
        "-aes-256-cbc",
        "-pbkdf2",
        "-iter",
        str(PBKDF2_ITERATIONS),
        "-salt",
        "-pass",
        f"env:{PASSPHRASE_VAR}",
    ]
    if decrypt:
        command.insert(2, "-d")
    return command


def encrypt_stream(
    source_command: list[str],
    source_env: dict,
    artifact: Path,
    log: Path,
) -> tuple[str, int]:
    """Run `source_command`, encrypt its stdout into `artifact`.

    Returns the plaintext's SHA-256 and byte count. The plaintext is never
    written to disk: it goes from the producer's pipe into `openssl`.
    """
    digest = hashlib.sha256()
    with artifact.open("wb") as out, log.open("wb") as err:
        source = subprocess.Popen(
            source_command,
            stdout=subprocess.PIPE,
            stderr=err,
            env=source_env,
        )
        enc = subprocess.Popen(
            openssl_command(decrypt=False),
            stdin=subprocess.PIPE,
            stdout=out,
            stderr=err,
            env=source_env,
        )
        assert source.stdout is not None and enc.stdin is not None
        size = pump(source.stdout, enc.stdin, digest)
        enc.stdin.close()
        enc_code = enc.wait()
        source_code = source.wait()
    if source_code != 0 or enc_code != 0:
        raise SystemExit(
            f"backup step failed (source exit {source_code}, openssl exit "
            f"{enc_code}):\n{log.read_text(errors='replace')[-2000:]}"
        )
    return digest.hexdigest(), size


def decrypt_stream(
    artifact: Path,
    consumer_command: list[str],
    consumer_env: dict,
    log: Path,
) -> tuple[str, int]:
    """Decrypt `artifact` and feed the plaintext into `consumer_command`.

    Returns the plaintext's SHA-256 and byte count — the same digest the
    backup side computed, which is how a corrupted artifact is caught.
    """
    digest = hashlib.sha256()
    with artifact.open("rb") as source, log.open("wb") as err:
        dec = subprocess.Popen(
            openssl_command(decrypt=True),
            stdin=source,
            stdout=subprocess.PIPE,
            stderr=err,
            env=consumer_env,
        )
        consumer = subprocess.Popen(
            consumer_command,
            stdin=subprocess.PIPE,
            stdout=err,
            stderr=err,
            env=consumer_env,
        )
        assert dec.stdout is not None and consumer.stdin is not None
        size = pump(dec.stdout, consumer.stdin, digest)
        consumer.stdin.close()
        consumer_code = consumer.wait()
        dec_code = dec.wait()
    if dec_code != 0 or consumer_code != 0:
        raise SystemExit(
            f"restore step failed (openssl exit {dec_code}, consumer exit "
            f"{consumer_code}):\n{log.read_text(errors='replace')[-2000:]}"
        )
    return digest.hexdigest(), size


# -- seeding -----------------------------------------------------------------

#: One row per application table, so the row-count comparison covers the whole
#: schema rather than a convenient subset.
def seed_rows(company_id: str, user_id: str, website_id: str) -> list[tuple]:
    from psycopg2.extras import Json

    now = datetime.now(UTC)
    old = now - timedelta(days=7)
    period = now.replace(hour=0, minute=0, second=0, microsecond=0)
    conversation_id = str(uuid4())
    document_id = str(uuid4())
    extra_document_id = str(uuid4())
    plan_id = str(uuid4())
    embedding = "[" + ",".join(["0"] * 1536) + "]"
    return [
        (
            "companies",
            "id, name, created_at, updated_at",
            [company_id, "Rehearsal tenant", now, now],
        ),
        (
            "users",
            "id, company_id, email, password_hash, first_name, last_name, "
            "created_at, updated_at",
            [
                user_id,
                company_id,
                "owner@rehearsal.invalid",
                "not-a-real-hash",
                "Rehearsal",
                "Owner",
                now,
                now,
            ],
        ),
        (
            "settings",
            "id, company_id, key, value, created_at, updated_at",
            [str(uuid4()), company_id, "retention_days", "90", now, now],
        ),
        (
            "websites",
            "id, company_id, url, name, site_map_url, created_at, updated_at",
            [
                website_id,
                company_id,
                "https://rehearsal.invalid/",
                "Rehearsal site",
                "https://rehearsal.invalid/sitemap.xml",
                now,
                now,
            ],
        ),
        (
            "website_pages",
            "id, website_id, url, created_at, updated_at",
            [str(uuid4()), website_id, "https://rehearsal.invalid/about", now, now],
        ),
        (
            "documents",
            "id, website_id, title, content, url, created_at, updated_at",
            [
                document_id,
                website_id,
                "About",
                "Rehearsal page content.",
                "https://rehearsal.invalid/about",
                now,
                now,
            ],
        ),
        (
            "extra_documents",
            "id, company_id, name, created_at, updated_at",
            [extra_document_id, company_id, "handbook.txt", now, now],
        ),
        (
            "embeddings",
            "id, extra_document_id, content, embedding, created_at, updated_at",
            [
                str(uuid4()),
                extra_document_id,
                "Rehearsal embedding.",
                embedding,
                now,
                now,
            ],
        ),
        (
            "chat_messages",
            "id, session_id, message, role, website_id, created_at, updated_at",
            [
                str(uuid4()),
                "rehearsal-session",
                "What are your opening hours?",
                "user",
                website_id,
                now,
                now,
            ],
        ),
        (
            "conversations",
            "id, website_id, session_id, state, last_message_at, created_at, "
            "updated_at",
            [
                conversation_id,
                website_id,
                "rehearsal-session",
                "bot",
                now,
                now,
                now,
            ],
        ),
        (
            "conversation_insights",
            "id, conversation_id, status, created_at, updated_at",
            [str(uuid4()), conversation_id, "completed", now, now],
        ),
        (
            "chat_feedback",
            "id, website_id, session_id, rating, status, created_at, updated_at",
            [str(uuid4()), website_id, "rehearsal-session", "up", "new", now, now],
        ),
        (
            "handoff_requests",
            "id, website_id, session_id, status, created_at, updated_at",
            [str(uuid4()), website_id, "rehearsal-session", "pending", now, now],
        ),
        (
            "digest_log",
            "id, company_id, period_start, period_end, recipient_count, "
            "created_at, updated_at",
            [str(uuid4()), company_id, period, period, 1, now, now],
        ),
        (
            "digest_recipients",
            "id, company_id, period_start, state, attempt, created_at, updated_at",
            [str(uuid4()), company_id, period, "pending", 0, now, now],
        ),
        (
            "topic_clusters",
            "id, company_id, period_start, cluster_key, label, sampled_messages, "
            "eligible_messages, created_at, updated_at",
            [
                str(uuid4()),
                company_id,
                period,
                "hours",
                "Opening hours",
                5,
                5,
                now,
                now,
            ],
        ),
        (
            "topic_cluster_runs",
            "id, company_id, period_start, status, created_at, updated_at",
            [str(uuid4()), company_id, period, "completed", now, now],
        ),
        (
            "integrations",
            "id, company_id, type, name, config, events, enabled, created_at, "
            "updated_at",
            [
                str(uuid4()),
                company_id,
                "webhook",
                "Rehearsal hook",
                "{}",
                "[]",
                True,
                now,
                now,
            ],
        ),
        (
            "integration_deliveries",
            "id, company_id, integration_type, integration_name, event_id, "
            "event_type, payload, status, attempts, created_at, updated_at",
            [
                str(uuid4()),
                company_id,
                "webhook",
                "Rehearsal hook",
                str(uuid4()),
                "chat.completed",
                "{}",
                "pending",
                0,
                now,
                now,
            ],
        ),
        (
            "session_tokens",
            "id, website_id, session_id, token_hash, expires_at, created_at, "
            "updated_at",
            [
                str(uuid4()),
                website_id,
                "rehearsal-session",
                "not-a-real-hash",
                now + timedelta(days=1),
                now,
                now,
            ],
        ),
        (
            "embed_tokens",
            "id, website_id, token_prefix, token_hash, created_at, updated_at",
            [str(uuid4()), website_id, "emb_", "not-a-real-hash", now, now],
        ),
        (
            "api_keys",
            "id, company_id, name, key_prefix, key_hash, scopes, created_at, "
            "updated_at",
            [
                str(uuid4()),
                company_id,
                "Rehearsal key",
                "sgpt_",
                "not-a-real-hash",
                "ingest",
                now,
                now,
            ],
        ),
        (
            "contacts",
            "id, website_id, session_id, first_name, last_name, email, "
            "created_at, updated_at",
            [
                str(uuid4()),
                website_id,
                "rehearsal-session",
                "Rehearsal",
                "Visitor",
                "visitor@rehearsal.invalid",
                now,
                now,
            ],
        ),
        (
            "subscriptions",
            "id, company_id, plan_code, status, cancel_at_period_end, "
            "created_at, updated_at",
            [str(uuid4()), company_id, "rehearsal", "active", False, now, now],
        ),
        (
            "billing_events",
            "id, stripe_event_id, type, stripe_created_at, created_at, updated_at",
            [str(uuid4()), "evt_rehearsal", "checkout.completed", now, now, now],
        ),
        (
            "platform_owners",
            "id, user_id, created_at, updated_at",
            [str(uuid4()), user_id, now, now],
        ),
        (
            "platform_audit_logs",
            "id, action, target_type, created_at, updated_at",
            [str(uuid4()), "plan.publish", "plan", now, now],
        ),
        (
            "tenant_audit_logs",
            "id, company_id, action, target_type, created_at, updated_at",
            [str(uuid4()), company_id, "settings.update", "settings", now, now],
        ),
        (
            "catalog_plans",
            "id, code, name, description, features, limits, self_serve_checkout, "
            "status, created_at, updated_at",
            [
                plan_id,
                "rehearsal",
                "Rehearsal plan",
                "A plan that only exists in the rehearsal.",
                Json([]),
                Json({}),
                False,
                "draft",
                now,
                now,
            ],
        ),
        (
            "plan_prices",
            "id, plan_id, interval, currency, price_minor, active, created_at, "
            "updated_at",
            [str(uuid4()), plan_id, "month", "vnd", 0, True, now, now],
        ),
        (
            "platform_settings",
            "id, key, value, created_at, updated_at",
            [str(uuid4()), "public_status_message", Json("Rehearsal"), now, now],
        ),
        (
            "job_queue",
            "id, type, natural_key, payload, state, attempt, max_attempts, "
            "created_at, updated_at",
            [
                str(uuid4()),
                "ingest",
                "rehearsal-job",
                "{}",
                "queued",
                0,
                3,
                now,
                now,
            ],
        ),
    ]


#: The upload volume's contents: `api/upload.py` writes
#: `uploads/<uuid4hex><ext>` and keeps the name in `attachments.file_url`.
UPLOAD_FILES: list[tuple[str, bytes]] = [
    (f"{uuid4().hex}.txt", b"rehearsal upload: a plain text file\n"),
    (f"{uuid4().hex}.pdf", b"%PDF-1.4\n% rehearsal upload\n"),
    (f"nested/{uuid4().hex}.md", b"# rehearsal upload\n\nnested directory.\n"),
]


def seed_database(
    database_url: str, upload_files: list[tuple[str, int, str]]
) -> None:
    """Write one row per application table into the seeded database."""
    import psycopg2

    company_id = str(uuid4())
    user_id = str(uuid4())
    website_id = str(uuid4())
    rows = seed_rows(company_id, user_id, website_id)

    connection = psycopg2.connect(database_url, connect_timeout=15)
    try:
        with connection.cursor() as cursor:
            for table, columns, values in rows:
                placeholders = ", ".join(["%s"] * len(values))
                cursor.execute(
                    f'INSERT INTO "{table}" ({columns}) VALUES ({placeholders})', values
                )
            # One row per uploaded file, with the size and type the file really
            # has, so the table and the volume agree in both directions.
            cursor.execute("SELECT id FROM extra_documents LIMIT 1")
            row = cursor.fetchone()
            extra_document_id = row[0] if row else None
            for name, size, content_type in upload_files:
                cursor.execute(
                    "INSERT INTO attachments (id, extra_document_id, user_id, "
                    "filename, status, file_url, file_size, file_type, source, "
                    "created_at, updated_at) VALUES (%s, %s, %s, %s, 'ready', %s, "
                    "%s, %s, 'local', now(), now())",
                    (
                        str(uuid4()),
                        extra_document_id,
                        user_id,
                        name.rsplit("/", 1)[-1],
                        name,
                        size,
                        content_type,
                    ),
                )
        connection.commit()
    finally:
        connection.close()


#: The content type each seeded upload carries.
UPLOAD_TYPES = {
    ".txt": "text/plain",
    ".pdf": "application/pdf",
    ".md": "text/markdown",
}


def seed_upload_volume(volume: Path) -> list[tuple[str, int, str]]:
    """Write the upload volume's files; return (name, size, type) for each."""
    written: list[tuple[str, int, str]] = []
    for name, payload in UPLOAD_FILES:
        path = volume / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        extension = os.path.splitext(name)[1].lower()
        written.append(
            (name, len(payload), UPLOAD_TYPES.get(extension, "application/octet-stream"))
        )
    return written


# -- database inspection -----------------------------------------------------


def query(database_url: str, sql: str, args: tuple = ()) -> list[tuple]:
    import psycopg2

    connection = psycopg2.connect(database_url, connect_timeout=15)
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, args)
            rows = cursor.fetchall() if cursor.description else []
        connection.commit()
        return rows
    finally:
        connection.close()


def application_tables(database_url: str) -> list[str]:
    """Every base table in `public` except Alembic's own bookkeeping table."""
    rows = query(
        database_url,
        "SELECT c.table_name FROM information_schema.columns c "
        "JOIN information_schema.tables t ON t.table_name = c.table_name "
        "AND t.table_schema = c.table_schema "
        "WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE' "
        "GROUP BY c.table_name ORDER BY c.table_name",
    )
    return [str(row[0]) for row in rows if row[0] != "alembic_version"]


def row_count(database_url: str, table: str) -> int:
    import psycopg2
    from psycopg2 import sql as pgsql

    connection = psycopg2.connect(database_url, connect_timeout=15)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                pgsql.SQL("SELECT count(*) FROM {}").format(pgsql.Identifier(table))
            )
            return int(cursor.fetchone()[0])
    finally:
        connection.close()


def alembic_head() -> str:
    """The single head, read from the migration chain (never hardcoded)."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    heads = script.get_heads()
    if len(heads) != 1:
        raise SystemExit(f"expected exactly one Alembic head, found {heads}")
    return str(heads[0])


def server_versions(database_url: str) -> dict:
    """The PostgreSQL server version and the pgvector extension version.

    pgvector's on-disk `vector` format has changed between releases, so a
    restore is only faithful against a server whose pgvector matches the one
    the data was written with. The plan asks for both versions by name.
    """
    server = str(query(database_url, "SELECT version()")[0][0])
    rows = query(
        database_url,
        "SELECT extversion FROM pg_extension WHERE extname = 'vector'",
    )
    vector = str(rows[0][0]) if rows else None
    return {"postgres": server, "pgvector": vector}


def alembic_version(database_url: str) -> str | None:
    rows = query(database_url, "SELECT version_num FROM alembic_version")
    return str(rows[0][0]) if rows else None


def alembic_upgrade(database_url: str) -> subprocess.CompletedProcess:
    """`alembic upgrade head` against `database_url`, output captured."""
    return subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env={**os.environ, "DATABASE_URL": database_url},
        capture_output=True,
        text=True,
        timeout=600,
    )


# -- upload-volume consistency ------------------------------------------------


def upload_consistency(database_url: str, uploads_dir: Path) -> dict:
    """Every attachment row has its file, and every file has its row.

    This is the check that catches a half-restored system: a database restored
    without its upload volume, or a volume restored without the rows that
    point at it.
    """
    rows = query(database_url, "SELECT file_url FROM attachments")
    referenced = [str(row[0]) for row in rows]
    present: list[str] = []
    if uploads_dir.exists():
        for path in sorted(uploads_dir.rglob("*")):
            if path.is_file():
                present.append(path.relative_to(uploads_dir).as_posix())
    missing = [name for name in referenced if not (uploads_dir / name).is_file()]
    orphans = [name for name in present if name not in referenced]
    return {
        "attachment_rows": len(referenced),
        "files_in_volume": len(present),
        "missing_files": missing,
        "orphan_files": orphans,
        "consistent": not missing and not orphans,
    }


# -- application boot ---------------------------------------------------------


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def fetch_json(url: str, timeout: float = 5.0) -> tuple[int, dict | None]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310
            body = response.read().decode("utf-8", errors="replace")
            return int(response.status), json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return int(exc.code), json.loads(body) if body else None
        except ValueError:
            return int(exc.code), None
    except (urllib.error.URLError, OSError, ValueError):
        return 0, None


def boot_and_probe(database_url: str, log: Path) -> dict:
    """Start the API against the restored database and ask its probes."""
    port = free_port()
    env = {**os.environ, "DATABASE_URL": database_url, "APP_ENV": "development"}
    with log.open("wb") as handle:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "site_gpt.app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=ROOT,
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
        )
        try:
            health_status, health = fetch_json(
                f"http://127.0.0.1:{port}/health", timeout=3
            )
            deadline = time.monotonic() + 60
            while health_status == 0 and time.monotonic() < deadline:
                time.sleep(0.5)
                health_status, health = fetch_json(
                    f"http://127.0.0.1:{port}/health", timeout=3
                )
            ready_status, ready = fetch_json(
                f"http://127.0.0.1:{port}/health/ready", timeout=10
            )
        finally:
            process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
    return {
        "port": port,
        "health_status": health_status,
        "health": health,
        "ready_status": ready_status,
        "ready": ready,
        "log_tail": log.read_text(errors="replace")[-800:],
    }


# -- retention ----------------------------------------------------------------


def artifact_stamp(name: str) -> datetime | None:
    """The timestamp an artifact's name carries."""
    stem = name.rsplit(".enc", 1)[0]
    for part in reversed(stem.split("-")):
        try:
            return datetime.strptime(part, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def apply_retention(store: Path, days: int, now: datetime) -> dict:
    """Expire the artifacts older than the retention window."""
    cutoff = now - timedelta(days=days)
    expired: list[str] = []
    kept: list[str] = []
    for path in sorted(store.glob("*.enc")):
        stamp = artifact_stamp(path.name)
        if stamp is None:
            kept.append(path.name)
            continue
        if stamp < cutoff:
            path.unlink()
            expired.append(path.name)
        else:
            kept.append(path.name)
    return {
        "retention_days": days,
        "cutoff": cutoff.isoformat(),
        "expired": expired,
        "kept": kept,
    }


# -- evidence -----------------------------------------------------------------


def render_markdown(result: dict) -> str:
    """The short Markdown evidence report."""
    backup = result["backup"]
    restore = result["restore"]
    alembic_state = result["alembic"]
    versions = result["versions"]
    redis_state = result["redis"]
    counts = result["row_counts"]
    uploads = result["upload_consistency"]
    objectives = result["objectives"]
    retention = result["retention"]
    encryption = result["encryption"]
    boot = result["app_boot"]

    lines: list[str] = []
    add = lines.append
    add("# V6-42 restore rehearsal — evidence")
    add("")
    add(
        f"**Owner:** {result['owner']} (repository owner, the single approver "
        "recorded in `docs/preflight-v6.md` → Recorded decisions)."
    )
    add(f"**Recorded at:** {result['generated_at']}")
    add(f"**Result:** {'PASS' if result['ok'] else 'FAIL'}")
    add("")
    add("## Recovery point and timings")
    add("")
    add(f"- Recovery point (dump started): `{backup['recovery_point']}`")
    add(f"- Backup duration: **{backup['duration_seconds']:.3f} s**")
    add(f"- Restore duration: **{restore['duration_seconds']:.3f} s**")
    add(
        f"- Backup artifacts: {backup['artifacts'][0]['kind']} "
        f"({backup['artifacts'][0]['bytes']} bytes encrypted), "
        f"{backup['artifacts'][1]['kind']} "
        f"({backup['artifacts'][1]['bytes']} bytes encrypted)"
    )
    add("")
    add("## Alembic state")
    add("")
    add(f"- Head read from the migration chain: `{alembic_state['head']}`")
    add(
        f"- Restored `alembic_version`: `{alembic_state['restored_version']}` "
        f"— {'matches' if alembic_state['matches'] else 'DOES NOT MATCH'}"
    )
    add(
        f"- `alembic upgrade head` against the restored database: "
        f"{'a no-op' if alembic_state['upgrade_head_is_noop'] else 'NOT a no-op'}"
    )
    add("")
    add("## PostgreSQL and pgvector version")
    add("")
    add(f"- Source server: `{versions['source']['postgres']}`")
    add(f"- Restored server: `{versions['restored']['postgres']}`")
    same = "the same version as the source" if versions["match"] else "DIFFERENT"
    add(
        f"- pgvector extension: `{versions['restored']['pgvector']}` — {same}"
    )
    add("")
    add("## Redis (not backed up)")
    add("")
    add(f"- {redis_state['assumption']}")
    add("")
    add("## Row counts (source → restored)")
    add("")
    add("| Table | Source | Restored | Match |")
    add("|---|---|---|---|")
    for row in counts["tables"]:
        add(
            f"| `{row['table']}` | {row['source']} | {row['restored']} | "
            f"{'yes' if row['match'] else 'NO'} |"
        )
    add("")
    add(
        f"**Totals:** {counts['total_source']} source rows, "
        f"{counts['total_restored']} restored rows across "
        f"{len(counts['tables'])} tables — "
        f"{'every table matches' if counts['all_match'] else 'MISMATCH'}."
    )
    add("")
    add("## Upload-to-row consistency")
    add("")
    add(
        f"- `attachments` rows in the restored database: "
        f"{uploads['attachment_rows']}; files in the restored upload volume: "
        f"{uploads['files_in_volume']}"
    )
    add(
        f"- Rows whose file is missing from the restored volume: "
        f"{len(uploads['missing_files'])}"
    )
    add(
        f"- Files in the restored volume with no row: "
        f"{len(uploads['orphan_files'])}"
    )
    add(
        f"- Result: **{'consistent' if uploads['consistent'] else 'INCONSISTENT'}**"
    )
    control = uploads["negative_control"]
    add(
        f"- Negative control (the same check against an empty volume): "
        f"{control['missing_files']} missing of {control['attachment_rows']} "
        f"rows — the check detects a half-restore."
    )
    add("")
    add("## RPO / RTO")
    add("")
    add(
        f"- RPO objective: **{objectives['rpo_hours']} h** (D3); the daily "
        f"schedule meets it exactly, so the worst-case loss is "
        f"{objectives['rpo_hours']} h."
    )
    add(
        f"- RTO objective: **{objectives['rto_hours']} h** (D3); the measured "
        f"restore took {objectives['restore_seconds']:.3f} s, leaving "
        f"{objectives['rto_headroom_seconds']:.0f} s of headroom "
        f"({'fits' if objectives['fits_rto'] else 'DOES NOT FIT'})."
    )
    add(f"- {objectives['caveat']}")
    add("")
    add("## Encryption, retention and access")
    add("")
    add(
        f"- Backup artifacts are encrypted with `{encryption['command']}`; the "
        f"passphrase comes from the environment variable "
        f"`{encryption['passphrase_variable']}` and is never passed on a "
        f"command line, never written into an artifact, the log or this report."
    )
    add(
        f"- Retention: **{retention['retention_days']} days** (D7). The expiry "
        f"was exercised on the rehearsal's own backup store: "
        f"{len(retention['expired'])} artifact(s) older than the cutoff were "
        f"expired and {len(retention['kept'])} kept."
    )
    add(f"- {retention['enforced_by']}")
    add("")
    add("## The restored application boots")
    add("")
    add(
        f"- `GET /health` → HTTP {boot['health_status']}, "
        f"`{json.dumps(boot['health'], sort_keys=True)}`"
    )
    add(
        f"- `GET /health/ready` → HTTP {boot['ready_status']}, "
        f"`{json.dumps(boot['ready'], sort_keys=True)}`"
    )
    add("")
    add("## Checks")
    add("")
    for check in result["checks"]:
        add(f"- {'PASS' if check['ok'] else 'FAIL'} — {check['name']}"
            + (f" ({check['detail']})" if check["detail"] else ""))
    add("")
    add("## What this does and does not prove")
    add("")
    add(
        "- It proves the **procedure**: that a logical dump and an upload-volume "
        "archive taken from this application restore into a working database "
        "with the right Alembic state, the same rows and the same files, and "
        "that the application boots against it."
    )
    add(
        "- It does **not** prove the managed deployment's own backup "
        "configuration: the managed PostgreSQL daily snapshot, the upload "
        "volume's copy schedule, the provider's encryption at rest and the "
        "restore throughput on production-sized data are operator actions, "
        "recorded in `docs/backup-restore-v6.md`."
    )
    add(
        "- A backup job that reports success is **not** restore evidence "
        "(plan invariant #8); this report is the evidence."
    )
    add("")
    return "\n".join(lines)


# -- the rehearsal -----------------------------------------------------------


def rehearse(base: str, workdir: Path, report: Report) -> dict:
    """Run the whole rehearsal and return the evidence."""
    tools = PgTools(base, workdir)
    source_url = psycopg2_url(base, SOURCE_DB)
    restore_url = psycopg2_url(base, RESTORE_DB)

    result: dict = {
        "schema": "v6-42-restore-evidence/1",
        "generated_at": datetime.now(UTC).isoformat(),
        "owner": OWNER,
        "server": db_guard.redact_url(base),
        "client_mode": tools.mode,
        "source_database": SOURCE_DB,
        "restore_database": RESTORE_DB,
    }

    # -- seed ----------------------------------------------------------------
    say("seeding the throwaway source database and upload volume")
    db_guard.create_database(base, SOURCE_DB)
    upgrade = alembic_upgrade(source_url)
    if upgrade.returncode != 0:
        raise SystemExit(
            "alembic upgrade head failed on the source database:\n"
            + (upgrade.stdout + upgrade.stderr)[-2000:]
        )
    volume = workdir / "uploads"
    volume.mkdir(parents=True, exist_ok=True)
    upload_files = seed_upload_volume(volume)
    seed_database(source_url, upload_files)
    source_tables = application_tables(source_url)
    say(f"  seeded {len(source_tables)} application tables")

    # -- backup --------------------------------------------------------------
    say("taking the backup")
    store = workdir / "backups"
    store.mkdir(parents=True, exist_ok=True)
    recovery_point = datetime.now(UTC)
    stamp = recovery_point.strftime("%Y%m%dT%H%M%SZ")
    backup_started = time.monotonic()

    dump_command, dump_env = tools.dump_command(SOURCE_DB)
    dump_artifact = store / f"database-{stamp}.enc"
    dump_digest, dump_plain_bytes = encrypt_stream(
        dump_command, dump_env, dump_artifact, workdir / "dump.log"
    )

    tar_command = [
        "tar",
        "-czf",
        "-",
        "-C",
        str(volume),
        ".",
    ]
    upload_artifact = store / f"uploads-{stamp}.enc"
    upload_digest, upload_plain_bytes = encrypt_stream(
        tar_command, {**os.environ}, upload_artifact, workdir / "upload.log"
    )
    backup_duration = time.monotonic() - backup_started
    result["backup"] = {
        "recovery_point": recovery_point.isoformat(),
        "duration_seconds": backup_duration,
        "artifacts": [
            {
                "kind": "database logical dump",
                "file": dump_artifact.name,
                "bytes": dump_artifact.stat().st_size,
                "plaintext_bytes": dump_plain_bytes,
                "plaintext_sha256": dump_digest,
                "sha256": sha256_file(dump_artifact),
            },
            {
                "kind": "upload volume archive",
                "file": upload_artifact.name,
                "bytes": upload_artifact.stat().st_size,
                "plaintext_bytes": upload_plain_bytes,
                "plaintext_sha256": upload_digest,
                "sha256": sha256_file(upload_artifact),
            },
        ],
    }
    say(
        f"  dump {dump_artifact.stat().st_size} bytes, "
        f"uploads {upload_artifact.stat().st_size} bytes in "
        f"{backup_duration:.3f}s"
    )

    # -- restore -------------------------------------------------------------
    say("restoring into the second throwaway database")
    db_guard.create_database(base, RESTORE_DB)
    restored_uploads = workdir / "restored_uploads"
    restored_uploads.mkdir(parents=True, exist_ok=True)
    restore_started = time.monotonic()

    restore_command, restore_env = tools.restore_command(RESTORE_DB)
    restored_dump_digest, _ = decrypt_stream(
        dump_artifact, restore_command, restore_env, workdir / "restore-db.log"
    )

    untar_command = ["tar", "-xzf", "-", "-C", str(restored_uploads)]
    restored_upload_digest, _ = decrypt_stream(
        upload_artifact, untar_command, {**os.environ}, workdir / "restore-uploads.log"
    )
    restore_duration = time.monotonic() - restore_started
    result["restore"] = {
        "duration_seconds": restore_duration,
        "database": RESTORE_DB,
        "upload_directory": "restored_uploads (inside the rehearsal's work directory)",
    }
    say(f"  restored in {restore_duration:.3f}s")

    # -- checks --------------------------------------------------------------
    say("checking what came back")
    report.check(
        "the encrypted dump decrypts to the same bytes",
        restored_dump_digest == dump_digest,
        f"sha256 {dump_digest[:16]}…",
    )
    report.check(
        "the encrypted upload archive decrypts to the same bytes",
        restored_upload_digest == upload_digest,
        f"sha256 {upload_digest[:16]}…",
    )

    head = alembic_head()
    restored_version = alembic_version(restore_url)
    noop = alembic_upgrade(restore_url)
    noop_output = noop.stdout + noop.stderr
    is_noop = noop.returncode == 0 and "Running upgrade" not in noop_output
    result["alembic"] = {
        "head": head,
        "restored_version": restored_version,
        "matches": restored_version == head,
        "upgrade_head_is_noop": is_noop,
        "upgrade_head_output": noop_output.strip()[-400:],
    }
    report.check(
        "the restored database is at the single Alembic head",
        restored_version == head,
        f"head {head}, restored {restored_version}",
    )
    report.check(
        "alembic upgrade head against the restored database is a no-op",
        is_noop,
        "no migration ran" if is_noop else noop_output[-200:],
    )

    source_versions = server_versions(source_url)
    restored_versions = server_versions(restore_url)
    versions_match = source_versions == restored_versions
    result["versions"] = {
        "source": source_versions,
        "restored": restored_versions,
        "match": versions_match,
    }
    report.check(
        "the restored database runs the same PostgreSQL and pgvector versions",
        versions_match,
        f"pgvector {restored_versions['pgvector']}",
    )

    source_counts = {table: row_count(source_url, table) for table in source_tables}
    restored_tables = application_tables(restore_url)
    table_rows = []
    for table in source_tables:
        restored = row_count(restore_url, table) if table in restored_tables else None
        table_rows.append(
            {
                "table": table,
                "source": source_counts[table],
                "restored": restored,
                "match": restored == source_counts[table],
            }
        )
    all_match = all(row["match"] for row in table_rows)
    result["row_counts"] = {
        "tables": table_rows,
        "total_source": sum(row["source"] for row in table_rows),
        "total_restored": sum(row["restored"] or 0 for row in table_rows),
        "all_match": all_match,
    }
    report.check(
        "every application table has the same row count after the restore",
        all_match,
        f"{len(table_rows)} tables, "
        f"{sum(row['source'] for row in table_rows)} rows",
    )

    consistency = upload_consistency(restore_url, restored_uploads)
    control = upload_consistency(restore_url, workdir / "empty_volume")
    control_detects = len(control["missing_files"]) == control["attachment_rows"]
    consistency["negative_control"] = {
        "description": "the same check against an empty upload volume",
        "attachment_rows": control["attachment_rows"],
        "missing_files": len(control["missing_files"]),
        "detects_half_restore": control_detects,
    }
    result["upload_consistency"] = consistency
    report.check(
        "every attachments row has its file in the restored upload volume, and "
        "every file has a row",
        consistency["consistent"],
        f"{consistency['attachment_rows']} rows, "
        f"{consistency['files_in_volume']} files, "
        f"{len(consistency['missing_files'])} missing, "
        f"{len(consistency['orphan_files'])} orphaned",
    )
    report.check(
        "the upload-to-row check detects a half-restore (negative control)",
        control_detects,
        f"{len(control['missing_files'])} of {control['attachment_rows']} rows "
        "missing against an empty volume",
    )

    boot = boot_and_probe(restore_url, workdir / "api.log")
    result["app_boot"] = boot
    health_ok = (
        boot["health_status"] == 200
        and isinstance(boot["health"], dict)
        and boot["health"].get("db") is True
    )
    ready_ok = (
        boot["ready_status"] == 200
        and isinstance(boot["ready"], dict)
        and boot["ready"].get("db") is True
    )
    report.check(
        "the restored application boots and answers /health with a live database",
        health_ok,
        f"HTTP {boot['health_status']} {json.dumps(boot['health'], sort_keys=True)}",
    )
    report.check(
        "the restored application answers /health/ready",
        ready_ok,
        f"HTTP {boot['ready_status']} {json.dumps(boot['ready'], sort_keys=True)}",
    )

    # -- retention -----------------------------------------------------------
    say("exercising the 30-day expiry on the rehearsal's backup store")
    now = datetime.now(UTC)
    for age in (0, 29, 31, 45):
        stamp = (now - timedelta(days=age)).strftime("%Y%m%dT%H%M%SZ")
        aged = store / f"synthetic-{stamp}.enc"
        aged.write_bytes(b"rehearsal artifact used to exercise the expiry rule\n")
    retention = apply_retention(store, RETENTION_DAYS, now)
    retention["enforced_by"] = (
        "In the real deployment the expiry is the managed provider's backup "
        "lifecycle rule (D7: \"Backup expiry is enforced by the backup "
        "schedule, not by the application\"). The application runs no backup "
        "scheduler, so the sweep exercised here is the rehearsal's own copy of "
        "that rule, not the deployed one."
    )
    result["retention"] = retention
    expired_expected = 2
    report.check(
        f"the {RETENTION_DAYS}-day expiry expires exactly the artifacts older "
        "than the cutoff",
        len(retention["expired"]) == expired_expected
        and len(retention["kept"]) == 4,
        f"expired {len(retention['expired'])}, kept {len(retention['kept'])} "
        "(two synthetic artifacts were older than the cutoff)",
    )

    result["encryption"] = {
        "command": (
            f"openssl enc -aes-256-cbc -pbkdf2 -iter {PBKDF2_ITERATIONS} -salt"
        ),
        "passphrase_variable": PASSPHRASE_VAR,
        "passphrase_on_argv": False,
        "note": (
            "The passphrase is read from the environment by name and passed to "
            "`openssl enc -pass env:…`, so it is in no process list, no "
            "artifact, no log and no report. The managed provider's own "
            "encryption at rest is an operator action, not this script's."
        ),
    }
    result["objectives"] = {
        "rpo_hours": RPO_HOURS,
        "rto_hours": RTO_HOURS,
        "backup_interval_hours": 24,
        "worst_case_data_loss_hours": RPO_HOURS,
        "restore_seconds": restore_duration,
        "rto_headroom_seconds": RTO_HOURS * 3600 - restore_duration,
        "fits_rto": restore_duration <= RTO_HOURS * 3600,
        "caveat": (
            "The measured restore is of a rehearsal-sized database; a "
            "production restore is bounded by the provider's restore "
            "throughput and the data volume, and must be re-measured on the "
            "managed deployment before launch."
        ),
    }
    result["redis"] = {
        "backed_up": False,
        "assumption": (
            "Redis is rebuildable and is not in the backup (D3). The durable "
            "`job_queue` rows are in the database dump and `queue:jobs` holds "
            "only a wake-up nudge, so a restored deployment resumes from the "
            "table. Redis durability settings (`maxmemory-policy noeviction`, "
            "`appendonly yes`) remain an operator check on the managed "
            "instance."
        ),
    }
    result["checks"] = [check.as_dict() for check in report.checks]
    result["ok"] = report.ok
    return result


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_evidence(result: dict, evidence_dir: Path) -> tuple[Path, Path]:
    """Write the JSON result and the Markdown report."""
    evidence_dir.mkdir(parents=True, exist_ok=True)
    json_path = evidence_dir / "restore-evidence.json"
    markdown_path = evidence_dir / "restore-evidence.md"
    json_path.write_text(
        json.dumps(result, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    markdown_path.write_text(render_markdown(result), encoding="utf-8")
    return json_path, markdown_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--keep",
        action="store_true",
        help="keep the throwaway databases and the work directory",
    )
    parser.add_argument(
        "--evidence-dir",
        default=str(EVIDENCE_DIR),
        help="where the JSON and Markdown evidence are written",
    )
    args = parser.parse_args()

    # Refusals happen before any connection is opened: a script that drops
    # databases may only touch the ones it created itself.
    db_guard.require_disposable(SOURCE_DB, PREFIX, "scripts/v6_42/rehearse.py")
    db_guard.require_disposable(RESTORE_DB, PREFIX, "scripts/v6_42/rehearse.py")
    if SOURCE_DB == RESTORE_DB:
        print(
            "refusing scripts/v6_42/rehearse.py: the source and restore "
            "databases must differ, or the restore would overwrite its own "
            "source",
            file=sys.stderr,
        )
        raise SystemExit(2)

    if not os.environ.get(PASSPHRASE_VAR):
        print(
            f"refusing scripts/v6_42/rehearse.py: set {PASSPHRASE_VAR} to the "
            "backup passphrase; it is read from the environment so it never "
            "appears in a process list",
            file=sys.stderr,
        )
        raise SystemExit(2)

    base = db_guard.load_base_url(BASE_URL_VAR)
    say(f"server: {db_guard.redact_url(base)}")

    workdir = Path(tempfile.mkdtemp(prefix="v6_42_"))
    report = Report()
    result: dict = {}
    try:
        result = rehearse(base, workdir, report)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - the failure is the evidence
        raise SystemExit(f"{type(exc).__name__}: {db_guard.scrub(str(exc), base)}")
    finally:
        # The databases are this run's to delete, and only because the guard
        # accepted their names.
        if args.keep:
            say(
                f"kept the throwaway databases {SOURCE_DB}, {RESTORE_DB} and the "
                f"work directory {workdir}"
            )
        else:
            for name in (SOURCE_DB, RESTORE_DB):
                db_guard.drop_database(base, name)
            say(f"dropped the throwaway databases {SOURCE_DB}, {RESTORE_DB}")
            shutil.rmtree(workdir, ignore_errors=True)

    json_path, markdown_path = write_evidence(result, Path(args.evidence_dir))
    say(f"evidence: {json_path}")
    say(f"evidence: {markdown_path}")

    if not result.get("ok"):
        say("FAIL: at least one check did not pass")
        return 1
    say("PASS: the backup restored into a second database with every check green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
