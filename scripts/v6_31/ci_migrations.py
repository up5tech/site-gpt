"""V6-31: migration-chain, current-head and PostgreSQL checks for CI.

The run creates and drops its own databases on the PostgreSQL server named by
`V6_31_DATABASE_URL` (or `DATABASE_URL`). Both names must start with
`v6_ci_` — this script drops databases, so a name it did not create is refused
before any connection is made:

    V6_31_DATABASE_URL=postgresql+psycopg2://…/postgres \\
        uv run python scripts/v6_31/ci_migrations.py

Checks, in order:

1. **empty database → head** — `v6_ci_migrations` is dropped, recreated and
   upgraded from nothing; its `alembic_version` must equal the single head.
2. **previous head → head** — the same database is recreated at the head's own
   `down_revision` and upgraded forward, so the supported upgrade path is tested
   without replaying the whole historical downgrade chain (the V3/V4 gates own
   that, and they need checkouts this one does not).
3. **PostgreSQL-only tests** — `tests.test_job_queue` and
   `tests.test_digest_recipients_postgres` run against `v6_ci_queue` through
   `JOB_QUEUE_TEST_DATABASE_URL`; they skip in the provider-free fast set, which
   has no server.

Every database is dropped again at the end (`--keep` leaves them for debugging).
Only the redacted server URL is printed, and subprocess output is scrubbed of the
password before it is shown, so a failing run's log carries no credential.

Exit codes: 0 all checks passed, 1 a check failed, 2 configuration refused.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import db_guard  # noqa: E402

PREFIX = "v6_ci_"
MIGRATIONS_DB = os.getenv("V6_31_DB", "v6_ci_migrations")
QUEUE_DB = os.getenv("V6_31_QUEUE_DB", "v6_ci_queue")
ALEMBIC = ROOT / "alembic.ini"


def say(message: str) -> None:
    print(f">> {message}", flush=True)


def run(command: list[str], env: dict[str, str], url: str) -> subprocess.CompletedProcess:
    finished = subprocess.run(
        command, cwd=ROOT, env=env, capture_output=True, text=True
    )
    output = db_guard.scrub(finished.stdout + finished.stderr, url)
    if output.strip():
        print(output.rstrip(), flush=True)
    return finished


def head_and_previous() -> tuple[str, str | None]:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(ALEMBIC)))
    heads = script.get_heads()
    if len(heads) != 1:
        raise SystemExit(f"expected exactly one Alembic head, found {heads}")
    head = heads[0]
    down = script.get_revision(head).down_revision
    if isinstance(down, (tuple, list)):
        down = down[0] if len(down) == 1 else None
    return head, down


def current(url: str) -> str | None:
    from alembic.migration import MigrationContext
    from sqlalchemy import create_engine

    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            return MigrationContext.configure(connection).get_current_revision()
    finally:
        engine.dispose()


def alembic(url: str, action: str, revision: str) -> None:
    say(f"alembic {action} {revision}")
    env = {**os.environ, "DATABASE_URL": url}
    finished = run(
        [sys.executable, "-m", "alembic", action, revision], env=env, url=url
    )
    if finished.returncode != 0:
        raise SystemExit(f"alembic {action} {revision} failed")


def check_migrations(base: str, keep: bool) -> None:
    head, previous = head_and_previous()
    say(f"single head: {head}")

    migrations_url = db_guard.with_database(base, MIGRATIONS_DB)
    queue_url = db_guard.with_database(base, QUEUE_DB)
    created: list[str] = []

    try:
        say(f"empty database -> head ({MIGRATIONS_DB})")
        db_guard.create_database(base, MIGRATIONS_DB)
        created.append(MIGRATIONS_DB)
        alembic(migrations_url, "upgrade", "head")
        reached = current(migrations_url)
        if reached != head:
            raise SystemExit(f"expected {head} after upgrade head, found {reached}")

        if previous:
            say(f"previous head -> head ({previous} -> {head})")
            db_guard.create_database(base, MIGRATIONS_DB)
            alembic(migrations_url, "upgrade", previous)
            reached = current(migrations_url)
            if reached != previous:
                raise SystemExit(
                    f"expected {previous} after upgrading to it, found {reached}"
                )
            alembic(migrations_url, "upgrade", "head")
            reached = current(migrations_url)
            if reached != head:
                raise SystemExit(
                    f"expected {head} after the forward upgrade, found {reached}"
                )
        else:
            say("no previous revision exists, so there is no upgrade path to test")

        say(f"PostgreSQL-only tests ({QUEUE_DB})")
        db_guard.create_database(base, QUEUE_DB)
        created.append(QUEUE_DB)
        env = {
            **os.environ,
            "DATABASE_URL": migrations_url,
            "JOB_QUEUE_TEST_DATABASE_URL": queue_url,
            "APP_ENV": "test",
        }
        finished = run(
            [
                sys.executable,
                "-m",
                "unittest",
                "tests.test_job_queue",
                "tests.test_digest_recipients_postgres",
            ],
            env=env,
            url=base,
        )
        if finished.returncode != 0:
            raise SystemExit("PostgreSQL-only tests failed")
    finally:
        if keep:
            if created:
                say(f"kept {', '.join(created)}; drop them when done")
        else:
            for name in created:
                db_guard.drop_database(base, name)
            say("dropped the throwaway databases")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--keep", action="store_true", help="keep the databases for debugging"
    )
    args = parser.parse_args()

    # Refusals happen before any connection is opened.
    db_guard.require_disposable(MIGRATIONS_DB, PREFIX, "scripts/v6_31/ci_migrations.py")
    db_guard.require_disposable(QUEUE_DB, PREFIX, "scripts/v6_31/ci_migrations.py")
    if MIGRATIONS_DB == QUEUE_DB:
        raise SystemExit("V6_31_DB and V6_31_QUEUE_DB must differ")

    base = db_guard.load_base_url()
    say(f"server: {db_guard.redact_url(base)}")
    try:
        check_migrations(base, args.keep)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - a failed check is the report
        raise SystemExit(f"{type(exc).__name__}: {db_guard.scrub(str(exc), base)}")
    say("PASS: migration chain, current head and PostgreSQL-only checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
