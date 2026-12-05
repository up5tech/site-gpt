"""Shared guard for scripts that create and drop PostgreSQL databases.

V6-31: a destructive script must only drop a database it created itself. Every
script owns a name prefix (``v3_gate``, ``v4_gate``, ``v5_gate_5g``,
``v6_gate_2g``, ``v6_ci_``) and refuses, **before connecting**, any name that
does not start with it. That makes ``GATE_DB=postgres``, a production-looking
name or a typo a refusal instead of a dropped database.

The module also keeps connection URLs out of the output: `redact_url` renders a
URL with the password hidden and `scrub` removes a known password from text a
subprocess printed, so a failing job's log cannot carry a credential (V6-31's
"artifacts contain no secrets").
"""

from __future__ import annotations

import os
import sys

import dotenv
import psycopg2
from sqlalchemy.engine import make_url

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def require_disposable(name: str, prefix: str, script: str) -> str:
    """Exit with code 2 unless `name` is this script's own throwaway database."""
    if not name or not name.startswith(prefix):
        print(
            f"refusing {script}: database {name!r} does not start with "
            f"{prefix!r}; this script drops databases and may only touch its own",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return name


def load_base_url(name: str = "V6_31_DATABASE_URL") -> str:
    """A PostgreSQL URL from `name`, then `DATABASE_URL`, then `.env`."""
    dotenv.load_dotenv(os.path.join(ROOT, ".env"))
    url = os.environ.get(name) or os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit(
            f"set {name} or DATABASE_URL to a PostgreSQL server this run may "
            "create its own databases on"
        )
    if not url.startswith("postgresql"):
        raise SystemExit(f"{name}/DATABASE_URL must be PostgreSQL, not {url.split(':', 1)[0]}")
    return url


def with_database(url: str, name: str) -> str:
    """The same URL with only the database name replaced, driver preserved."""
    return make_url(url).set(database=name).render_as_string(hide_password=False)


def admin_url(url: str) -> str:
    """A psycopg2 URL for the server's `postgres` database."""
    parsed = make_url(url).set(database="postgres", drivername="postgresql")
    return parsed.render_as_string(hide_password=False)


def redact_url(url: str) -> str:
    """The URL with its password hidden, safe for a log line."""
    return make_url(url).render_as_string(hide_password=True)


def scrub(text: str, url: str) -> str:
    """Remove the URL's password and full form from captured subprocess text."""
    password = make_url(url).password
    if password:
        text = text.replace(password, "***")
    return text.replace(url, redact_url(url))


def _admin(url: str):
    connection = psycopg2.connect(admin_url(url), connect_timeout=10)
    connection.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
    return connection


def create_database(url: str, name: str) -> None:
    """Drop and recreate `name` (the caller has already guarded it)."""
    connection = _admin(url)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "select pg_terminate_backend(pid) from pg_stat_activity "
                "where datname = %s",
                (name,),
            )
            cursor.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            cursor.execute(f'CREATE DATABASE "{name}"')
    finally:
        connection.close()


def drop_database(url: str, name: str) -> None:
    """Drop `name` if it exists, terminating its connections first."""
    connection = _admin(url)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "select pg_terminate_backend(pid) from pg_stat_activity "
                "where datname = %s",
                (name,),
            )
            cursor.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        connection.close()
