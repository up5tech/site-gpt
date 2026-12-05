"""V6-44 — the rollback rehearsal, run where it can actually be run.

**What this is.** The plan's Done-when for V6-44 is a *staging* proof: "staging
proves the operator can stop rollout, return to the prior healthy version and
preserve data without moving an immutable tag". No staging environment exists
for this project, so this script does not claim that. It proves the part of the
claim that can be proved where it runs — on a throwaway database — and it says
so in its own output and in its evidence file.

**The claim it proves.** A rollback is *not* an `alembic downgrade`. It is the
previous artifact serving the schema the current release expanded. This script:

1. guards its database name with ``scripts/db_guard.require_disposable``
   (``v6_rollback_``) **before** it opens a connection;
2. creates a throwaway database and migrates it to the single head;
3. finds the **previous release** — the commit that predates the migration the
   current head added — from the migration chain itself, not from a constant;
4. checks that release out into a temporary ``git worktree`` and starts *its*
   API against the same, already-expanded database;
5. writes a tenant with the current release, rolls the application back to the
   previous release, and shows that the previous release still serves, still
   reads the tenant the current release wrote, and that the tables the
   expansion added are simply ignored by it;
6. rolls forward again and shows the tenant is still there;
7. drops the database and removes the worktree, whether the rehearsal passed or
   failed.

**What it does not prove.** Nothing about a customer-facing rollout: no canary
cohort, no traffic split, no success or abort threshold, no staging. The
rollout *definition* is in ``docs/rollout-v6.md``; the staging *proof* is
blocked on a managed staging environment and stays blocked.

Exit codes: 0 every check passed, 1 a check failed, 2 a prerequisite is missing
or the database-name guard refused the run.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import db_guard  # noqa: E402

PREFIX = "v6_rollback_"
DB_NAME = os.getenv("V6_44_DB", "v6_rollback_rehearsal")
SCRIPT = "scripts/v6_44/rehearse_rollback.py"
EVIDENCE_DIR = ROOT / "scripts" / "v6_44" / "evidence"

#: The API's environment for this run. The provider settings point at a closed
#: loopback port with no credential: the rehearsal never needs a model, and the
#: worktree holds no ``.env`` at all, so no live credential is reachable from
#: either process.
API_ENV = {
    "APP_ENV": "development",
    "BILLING_ENABLED": "false",
    "PLATFORM_CONSOLE_ENABLED": "false",
    "RATE_LIMIT_BACKEND": "memory",
    "SESSION_TOKEN_MODE": "compat",
    "EMBED_TOKEN_MODE": "compat",
    "LLM_AI": "custom_openai",
    "EMBEDDING_AI": "custom_openai",
    "LLM_MODEL": "gpt-4o-mini",
    "LLM_EMBEDDING_MODEL": "text-embedding-3-small",
    "OPENAI_API_KEY": "",
    "OPENAI_API_BASE_URL": "http://127.0.0.1:9/v1",
}

PASS = "PASS"
FAIL = "FAIL"


class Checks:
    """The rehearsal's rows: each one a fact the run measured."""

    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = []

    def add(self, ident: str, title: str, ok: bool, detail: str) -> bool:
        self.rows.append(
            {
                "id": ident,
                "title": title,
                "status": PASS if ok else FAIL,
                "detail": detail,
            }
        )
        print(f">> {PASS if ok else FAIL} {ident} — {title}: {detail}", flush=True)
        return ok

    @property
    def failed(self) -> list[dict[str, object]]:
        return [row for row in self.rows if row["status"] == FAIL]


def say(message: str) -> None:
    print(f">> {message}", flush=True)


def refuse(message: str) -> None:
    """Stop before the run starts: exit 2, never a pass and never a failure."""
    print(message, file=sys.stderr, flush=True)
    raise SystemExit(2)


def free_port() -> int:
    """A loopback port that is free right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for(url: str, *, timeout: float = 90.0, label: str = "") -> str:
    """Block until `url` answers 2xx, and return the body."""
    deadline = time.time() + timeout
    last = "no attempt made"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                body = response.read().decode("utf-8", "replace")
                if 200 <= response.status < 300:
                    return body
                last = f"HTTP {response.status}"
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
        except Exception as exc:  # noqa: BLE001 - any failure is "not ready yet"
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(0.3)
    raise SystemExit(f"{label or url} did not become ready in {timeout:.0f}s ({last})")


def post_json(url: str, payload: dict[str, object], *, timeout: float = 30.0) -> tuple[int, str]:
    """POST JSON and return the status and the body."""
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def start(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log: Path,
    label: str,
) -> subprocess.Popen:
    """Start a long-running process with its output in `log`."""
    say(f"{label}: {' '.join(command)} (in {cwd})")
    log.parent.mkdir(parents=True, exist_ok=True)
    handle = log.open("w", encoding="utf-8")
    return subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdout=handle,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )


def stop(process: subprocess.Popen | None, label: str) -> None:
    """Stop a process group politely, then forcefully."""
    if process is None or process.poll() is not None:
        return
    say(f"stopping {label}")
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()
        process.wait(timeout=10)


def git(*args: str, cwd: Path | None = None) -> str:
    """Run a git command and return its output."""
    finished = subprocess.run(
        ["git", *args],
        cwd=str(cwd or ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if finished.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {finished.stderr.strip()}")
    return finished.stdout.strip()


def alembic_head() -> str:
    """The one migration head this checkout carries."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    heads = script.get_heads()
    if len(heads) != 1:
        raise SystemExit(f"refusing to run: the migrations have {len(heads)} heads: {heads}")
    return heads[0]


def migration_file(head: str) -> Path | None:
    """The file that declares `head`, if the chain has one."""
    for path in sorted((ROOT / "alembic" / "versions").glob("*.py")):
        if f'"{head}"' in path.read_text(encoding="utf-8"):
            return path
    return None


def previous_release(head: str) -> tuple[str, str]:
    """The release that predates the schema the current head added.

    The answer is derived from the migration chain and the history, so it stays
    correct as the chain grows: the commit that added the head's migration is
    the release that introduced the expansion, and its parent is the release
    that has to keep working after it.
    """
    path = migration_file(head)
    if path is None:
        return git("rev-parse", "HEAD~1"), "HEAD~1"
    relative = str(path.relative_to(ROOT))
    added = git("log", "--diff-filter=A", "--format=%H", "-1", "--", relative)
    if not added:
        return git("rev-parse", "HEAD~1"), "HEAD~1"
    parent = git("rev-parse", f"{added}^")
    subject = git("log", "-1", "--format=%s", parent)
    return parent, f"{parent[:12]} ({subject})"


def tables(connection) -> list[str]:
    """The tables the database carries."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
        )
        return [row[0] for row in cursor.fetchall()]


def row_counts(connection, names: list[str]) -> dict[str, int]:
    """The row count of each named table."""
    counts: dict[str, int] = {}
    with connection.cursor() as cursor:
        for name in names:
            cursor.execute(f'SELECT count(*) FROM "{name}"')
            counts[name] = int(cursor.fetchone()[0])
    return counts


def write_evidence(
    checks: Checks,
    *,
    head: str,
    previous: str,
    previous_label: str,
    expansion_tables: list[str],
    before: dict[str, int],
    after: dict[str, int],
) -> None:
    """Write the evidence files the rehearsal produced."""
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    passed = len(checks.rows) - len(checks.failed)
    document = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "commit": git("rev-parse", "HEAD"),
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "scope": {
            "proved": (
                "the previous release serves the schema the current release expanded, "
                "and the data the current release wrote survives the rollback"
            ),
            "not_proved": (
                "a staging rollout: no staging environment exists, so no canary "
                "cohort, traffic split, success threshold or abort was exercised. "
                "The rollout definition is docs/rollout-v6.md; the staging proof "
                "stays blocked."
            ),
        },
        "head_revision": head,
        "previous_release": {"sha": previous, "label": previous_label},
        "expansion_tables": expansion_tables,
        "rows_before_rollback": before,
        "rows_after_rollback": after,
        "checks": checks.rows,
        "passed": passed,
        "failed": len(checks.failed),
    }
    (EVIDENCE_DIR / "rollback-evidence.json").write_text(
        json.dumps(document, indent=2, sort_keys=False) + "\n", encoding="utf-8"
    )

    lines = [
        "# V6-44 rollback rehearsal — evidence",
        "",
        f"Generated {document['generated_at']} · commit `{document['commit'][:12]}` · "
        f"branch `{document['branch']}`",
        "",
        "**This is a local rehearsal on a throwaway database.** It is not the staging",
        "proof V6-44 asks for: no staging environment exists, so no canary cohort, no",
        "traffic split and no abort threshold was exercised. The rollout *definition*",
        "is [`docs/rollout-v6.md`](../../docs/rollout-v6.md); the staging *proof* stays",
        "blocked.",
        "",
        "## What was rehearsed",
        "",
        f"- The current head is `{head}`.",
        f"- The previous release is `{previous_label}` — the commit that predates the",
        "  migration the current head added, found from the migration chain itself.",
        f"- The expansion added these tables: {', '.join(f'`{t}`' for t in expansion_tables)}.",
        "- The current release was started against the expanded schema, a tenant was",
        "  written through its own API, the application was rolled back to the previous",
        "  release, and the previous release was shown to still serve and still read that",
        "  tenant. The application was then rolled forward again.",
        "",
        "## Rows",
        "",
        "| Table | Before the rollback | After the rollback |",
        "|---|---|---|",
    ]
    for name in sorted(set(before) | set(after)):
        lines.append(
            f"| `{name}` | {before.get(name, 0)} | {after.get(name, 0)} |"
        )
    lines += ["", "## Checks", "", "| Check | Status | Detail |", "|---|---|---|"]
    for row in checks.rows:
        lines.append(f"| {row['id']} — {row['title']} | **{row['status']}** | {row['detail']} |")
    lines += ["", f"**{passed} passed, {len(checks.failed)} failed.**", ""]
    (EVIDENCE_DIR / "rollback-evidence.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Rehearse an application rollback.")
    parser.add_argument(
        "--keep-database",
        action="store_true",
        help="leave the throwaway database in place (for inspection)",
    )
    args = parser.parse_args()

    if shutil.which("git") is None:
        refuse("git is required: the previous release is checked out from the history")
    if shutil.which("uv") is None:
        refuse("uv is required: the API is started with the project's own interpreter")

    # The guard runs BEFORE any connection, so a foreign name is a refusal and
    # never a dropped database.
    db_guard.require_disposable(DB_NAME, PREFIX, SCRIPT)

    base = db_guard.load_base_url("V6_44_DATABASE_URL")
    say(f"server: {db_guard.redact_url(base)}")

    head = alembic_head()
    previous, previous_label = previous_release(head)
    say(f"current head: {head}")
    say(f"previous release: {previous_label}")

    checks = Checks()
    checks.add(
        "R1",
        "the previous release predates the current head's migration",
        previous != git("rev-parse", "HEAD"),
        f"the head's migration was added after {previous[:12]}, so the rollback "
        "is against a real schema expansion",
    )

    worktree = Path(tempfile.mkdtemp(prefix="v6_44_previous_"))
    # `git worktree add` creates the directory itself; it refuses a path that
    # exists and is not empty.
    shutil.rmtree(worktree, ignore_errors=True)
    api_current: subprocess.Popen | None = None
    api_previous: subprocess.Popen | None = None
    created = False
    logs = Path(tempfile.mkdtemp(prefix="v6_44_logs_"))
    result = 1
    expansion_tables: list[str] = []
    before: dict[str, int] = {}
    after: dict[str, int] = {}

    try:
        say(f"checking the previous release out into {worktree}")
        git("worktree", "add", "--detach", str(worktree), previous)

        url = db_guard.with_database(base, DB_NAME)
        # `with_database` keeps the SQLAlchemy driver (`postgresql+psycopg2`),
        # which psycopg2 itself cannot parse. The app gets the SQLAlchemy URL;
        # psycopg2 gets the plain one.
        from sqlalchemy.engine import make_url

        psql_url = (
            make_url(base)
            .set(database=DB_NAME, drivername="postgresql")
            .render_as_string(hide_password=False)
        )
        current_env = {**os.environ, **API_ENV, "DATABASE_URL": url}
        previous_env = {
            **os.environ,
            **API_ENV,
            "DATABASE_URL": url,
            # The previous release's own source, ahead of the installed package.
            "PYTHONPATH": str(worktree / "src"),
        }

        # Which code does the previous release actually run? Ask it.
        resolved = subprocess.run(
            [
                sys.executable,
                "-c",
                "import site_gpt, pathlib; print(pathlib.Path(site_gpt.__file__).resolve())",
            ],
            cwd=str(worktree),
            env=previous_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        resolved_path = resolved.stdout.strip()
        checks.add(
            "R2",
            "the previous release's own code is what runs",
            resolved.returncode == 0
            and resolved_path.startswith(str(worktree.resolve())),
            f"the process imported {resolved_path}",
        )

        say(f"creating the throwaway database {DB_NAME}")
        db_guard.create_database(base, DB_NAME)
        created = True

        migrated = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=str(ROOT),
            env={**os.environ, "DATABASE_URL": url},
            capture_output=True,
            text=True,
            timeout=600,
        )
        if migrated.returncode != 0:
            raise SystemExit(f"alembic upgrade head failed: {migrated.stderr.strip()[-400:]}")

        import psycopg2

        connection = psycopg2.connect(psql_url)
        try:
            present = tables(connection)
            expansion_tables = [
                name
                for name in present
                if name in {"job_queue", "digest_recipients"}
            ]
            checks.add(
                "R3",
                "the expanded schema is in place",
                "job_queue" in present,
                f"{len(present)} tables, including "
                f"{', '.join(f'`{t}`' for t in expansion_tables) or 'no expansion table'}",
            )

            current_port = free_port()
            current_url = f"http://127.0.0.1:{current_port}"
            api_current = start(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "site_gpt.app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(current_port),
                ],
                cwd=str(ROOT),
                env=current_env,
                log=logs / "current.log",
                label="the current release",
            )
            wait_for(f"{current_url}/health", label="the current release")
            health = json.loads(wait_for(f"{current_url}/health", label="the current release"))
            checks.add(
                "R4",
                "the current release serves the expanded schema",
                bool(health.get("db")),
                f"GET {current_url}/health answered 200 with db={health.get('db')}, "
                f"status={health.get('status')}",
            )

            email = "rollback-rehearsal@example.invalid"
            password = "rollback-rehearsal-password"
            status, body = post_json(
                f"{current_url}/api/register",
                {
                    "company_name": "Rollback rehearsal",
                    "first_name": "Rollback",
                    "last_name": "Rehearsal",
                    "email": email,
                    "password": password,
                },
            )
            checks.add(
                "R5",
                "the current release writes a tenant",
                status == 200,
                f"POST /api/register answered {status} {body.strip()[:120]}",
            )
            before = row_counts(connection, ["companies", "users"])
        finally:
            connection.close()

        # The rollback: the previous artifact takes the traffic.
        stop(api_current, "the current release")
        api_current = None

        previous_port = free_port()
        previous_url = f"http://127.0.0.1:{previous_port}"
        api_previous = start(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "site_gpt.app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(previous_port),
            ],
            cwd=str(worktree),
            env=previous_env,
            log=logs / "previous.log",
            label="the previous release",
        )
        wait_for(f"{previous_url}/health", label="the previous release")
        previous_health = json.loads(
            wait_for(f"{previous_url}/health", label="the previous release")
        )
        checks.add(
            "R6",
            "the previous release serves the same expanded schema",
            bool(previous_health.get("db")),
            f"GET {previous_url}/health answered 200 with db={previous_health.get('db')}, "
            f"status={previous_health.get('status')}",
        )

        status, body = post_json(
            f"{previous_url}/api/token", {"email": email, "password": password}
        )
        token_ok = status == 200 and "access_token" in body
        checks.add(
            "R7",
            "the previous release reads the tenant the current release wrote",
            token_ok,
            f"POST /api/token answered {status}"
            + (" with a token" if token_ok else f" {body.strip()[:120]}"),
        )

        connection = psycopg2.connect(psql_url)
        try:
            after = row_counts(connection, ["companies", "users"])
            untouched = row_counts(connection, expansion_tables) if expansion_tables else {}
        finally:
            connection.close()
        checks.add(
            "R8",
            "no data was lost across the rollback",
            before == after,
            f"companies/users before {before}, after {after}",
        )
        checks.add(
            "R9",
            "the tables the expansion added are ignored, not destroyed",
            all(count == 0 for count in untouched.values()),
            f"{untouched} — the previous release never wrote to them and they are intact",
        )

        # Roll forward again.
        stop(api_previous, "the previous release")
        api_previous = None
        forward_port = free_port()
        forward_url = f"http://127.0.0.1:{forward_port}"
        api_current = start(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "site_gpt.app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(forward_port),
            ],
            cwd=str(ROOT),
            env=current_env,
            log=logs / "current-again.log",
            label="the current release, rolled forward",
        )
        wait_for(f"{forward_url}/health", label="the current release")
        status, body = post_json(
            f"{forward_url}/api/token", {"email": email, "password": password}
        )
        checks.add(
            "R10",
            "the current release is healthy again after the rollback",
            status == 200 and "access_token" in body,
            f"GET /health answered 200 and POST /api/token answered {status}",
        )

        # The guard, recorded rather than asserted.
        refusal = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--refuse-foreign-name"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        checks.add(
            "R11",
            "the database-name guard refuses a foreign name",
            refusal.returncode == 2,
            f"a foreign name was refused with exit {refusal.returncode}",
        )

        result = 0 if not checks.failed else 1
    finally:
        stop(api_current, "the current release")
        stop(api_previous, "the previous release")
        try:
            git("worktree", "remove", "--force", str(worktree))
        except SystemExit:
            pass
        shutil.rmtree(worktree, ignore_errors=True)
        if created and not args.keep_database:
            say(f"dropping the throwaway database {DB_NAME}")
            try:
                db_guard.drop_database(base, DB_NAME)
            except Exception as exc:  # noqa: BLE001 - reported, never swallowed
                print(f"could not drop {DB_NAME}: {exc}", file=sys.stderr)
        shutil.rmtree(logs, ignore_errors=True)

    write_evidence(
        checks,
        head=head,
        previous=previous,
        previous_label=previous_label,
        expansion_tables=expansion_tables,
        before=before,
        after=after,
    )

    passed = len(checks.rows) - len(checks.failed)
    print()
    print(f"{passed} passed, {len(checks.failed)} failed")
    for row in checks.failed:
        print(f"  FAILED {row['id']} — {row['title']}: {row['detail']}")
    if not checks.failed:
        print(
            "PASS: the previous release serves the expanded schema and the tenant "
            "survived the rollback. This is a local rehearsal, not the staging proof."
        )
    return result


if __name__ == "__main__":
    if "--refuse-foreign-name" in sys.argv:
        # The guard's own refusal path, exercised as a check.
        db_guard.require_disposable("site_gpt_db", PREFIX, SCRIPT)
        raise SystemExit(0)
    raise SystemExit(main())
