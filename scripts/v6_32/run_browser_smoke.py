"""V6-32 — the browser acceptance smoke runner.

One command, end to end:

1. **Guard the database name.** ``scripts/db_guard.require_disposable`` refuses
   any name that does not start with ``v6_browser_`` *before* a connection is
   opened, so this script can only ever drop a database it created.
2. **Create a throwaway PostgreSQL database** on the server named by
   ``V6_32_DATABASE_URL`` / ``DATABASE_URL`` / ``.env``, and migrate it to the
   single Alembic head.
3. **Start the API** against that database on a free loopback port, with no
   provider credential and no provider reachable (see ``API_ENV`` below).
4. **Build the SPA** with ``VITE_BACKEND_URL`` pointing at that API — the
   frontend bakes the backend origin in at build time
   (``frontend/src/utils/api.ts``) — and serve the built ``frontend/dist`` with
   ``vite preview``, which provides the SPA history fallback the router needs.
5. **Run the Playwright suite** in ``tests/browser/`` with ``BASE_URL`` and
   ``API_URL`` exported.
6. **Tear everything down** and drop the database, whether the suite passed or
   failed.

Exit codes: 0 every spec passed, 1 a spec failed (or a step failed), 2 a
prerequisite is missing or the database-name guard refused the run.

The suite needs no LLM, no embedding model, no SMTP, no Stripe and no Redis.
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import db_guard  # noqa: E402

PREFIX = "v6_browser_"
DB_NAME = os.getenv("V6_32_DB", "v6_browser_smoke")
BROWSER_DIR = ROOT / "tests" / "browser"
FRONTEND_DIR = ROOT / "frontend"
SCRIPT = "scripts/v6_32/run_browser_smoke.py"

#: The API's environment for this run.
#:
#: The provider settings are deliberately pointed at a closed loopback port with
#: no credential: the chat path must fail fast and in a controlled way, because
#: the suite never has a live model to answer with. Nothing here reaches the
#: public internet, and no `.env` value is inherited for the provider (the
#: values below are set before the process starts, so `load_dotenv` leaves them
#: alone).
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


def wait_for(url: str, *, timeout: float = 90.0, label: str = "") -> None:
    """Block until `url` answers, or fail with the reason."""
    deadline = time.time() + timeout
    last: str = "no attempt made"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                if 200 <= response.status < 500:
                    return
                last = f"HTTP {response.status}"
        except urllib.error.HTTPError as exc:
            # The server answered; a 404 is enough to know it is listening.
            return
        except Exception as exc:  # noqa: BLE001 - any failure is "not ready yet"
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(0.3)
    raise SystemExit(f"{label or url} did not become ready in {timeout:.0f}s ({last})")


def run(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    label: str = "",
    check: bool = True,
) -> subprocess.CompletedProcess:
    """Run a command, streaming its output, and return the finished process."""
    say(f"{label or ' '.join(command)} (in {cwd})")
    finished = subprocess.run(command, cwd=cwd, env=env)
    if check and finished.returncode != 0:
        raise SystemExit(f"{label or ' '.join(command)} failed with {finished.returncode}")
    return finished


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


def chromium_installed() -> bool:
    """Whether this Playwright version's Chromium is already downloaded."""
    try:
        finished = subprocess.run(
            ["npx", "playwright", "install", "--dry-run", "chromium"],
            cwd=BROWSER_DIR,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    for line in finished.stdout.splitlines():
        if "Install location:" in line and "chromium" in line:
            location = line.split("Install location:", 1)[1].strip()
            return Path(location).exists()
    return False


def ensure_browser_package(install_browser: bool) -> None:
    """`npm ci` the browser package and make sure Chromium is present."""
    if not (BROWSER_DIR / "node_modules").exists():
        run(
            ["npm", "ci", "--no-audit", "--no-fund"],
            cwd=BROWSER_DIR,
            label="npm ci (tests/browser)",
        )
    if chromium_installed():
        return
    if not install_browser:
        refuse(
            "Chromium is not downloaded for this Playwright version. Run "
            "`cd tests/browser && npm run install-browser` (or re-run this "
            "script with --install-browser). This is a missing prerequisite, "
            "not a test failure."
        )
    run(
        ["npx", "playwright", "install", "chromium"],
        cwd=BROWSER_DIR,
        label="playwright install chromium",
    )


def ensure_frontend_package() -> None:
    """`npm ci` the frontend when its dependencies are missing."""
    if (FRONTEND_DIR / "node_modules").exists():
        return
    run(
        ["npm", "ci", "--no-audit", "--no-fund"],
        cwd=FRONTEND_DIR,
        label="npm ci (frontend)",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--keep", action="store_true", help="keep the throwaway database for debugging"
    )
    parser.add_argument(
        "--install-browser",
        action="store_true",
        help="download Playwright's Chromium if it is missing",
    )
    args = parser.parse_args()

    # The refusal happens before any connection is opened.
    db_guard.require_disposable(DB_NAME, PREFIX, SCRIPT)

    if shutil.which("node") is None:
        refuse("node is required to run the browser suite")
    if shutil.which("npm") is None:
        refuse("npm is required to install the browser package")

    base = db_guard.load_base_url()
    say(f"server: {db_guard.redact_url(base)}")

    ensure_browser_package(args.install_browser)
    ensure_frontend_package()

    url = db_guard.with_database(base, DB_NAME)
    api_port = free_port()
    preview_port = free_port()
    api_url = f"http://127.0.0.1:{api_port}"
    base_url = f"http://127.0.0.1:{preview_port}"

    api_env = {**os.environ, **API_ENV, "DATABASE_URL": url}
    # The API's and the preview server's own logs live outside Playwright's
    # `test-results/` directory, which the runner clears at the start of a run.
    log_dir = ROOT / "tests" / "browser" / "run-logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    api_process: subprocess.Popen | None = None
    preview_process: subprocess.Popen | None = None
    created = False
    result = 1

    try:
        say(f"creating the throwaway database {DB_NAME}")
        db_guard.create_database(base, DB_NAME)
        created = True

        run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=ROOT,
            env={**os.environ, "DATABASE_URL": url},
            label="alembic upgrade head",
        )

        api_process = start(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "site_gpt.app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(api_port),
            ],
            cwd=ROOT,
            env=api_env,
            log=log_dir / "api.log",
            label="API",
        )
        wait_for(f"{api_url}/health", label="the API")

        run(
            ["npm", "run", "build"],
            cwd=FRONTEND_DIR,
            env={**os.environ, "VITE_BACKEND_URL": api_url},
            label="npm run build (frontend)",
        )

        preview_process = start(
            [
                "npm",
                "run",
                "preview",
                "--",
                "--port",
                str(preview_port),
                "--host",
                "127.0.0.1",
                "--strictPort",
            ],
            cwd=FRONTEND_DIR,
            env={**os.environ},
            log=log_dir / "preview.log",
            label="SPA preview",
        )
        wait_for(base_url, label="the SPA preview")

        say(f"API:  {api_url}")
        say(f"SPA:  {base_url}")
        say(f"database: {db_guard.redact_url(url)}")

        finished = run(
            ["npx", "playwright", "test"],
            cwd=BROWSER_DIR,
            env={**os.environ, "BASE_URL": base_url, "API_URL": api_url},
            label="playwright test",
            check=False,
        )
        result = finished.returncode
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - a failed step is the report
        say(f"FAILED: {type(exc).__name__}: {exc}")
        result = 1
    finally:
        stop(preview_process, "the SPA preview")
        stop(api_process, "the API")
        if created and not args.keep:
            try:
                db_guard.drop_database(base, DB_NAME)
                say(f"dropped the throwaway database {DB_NAME}")
            except Exception as exc:  # noqa: BLE001 - a failed drop must be loud
                say(
                    f"FAILED to drop {DB_NAME}: {type(exc).__name__}: {exc}. "
                    "Drop it by hand; it is this script's own throwaway database."
                )
        elif created:
            say(f"kept {DB_NAME}; drop it when you are done")

    if result == 0:
        say("PASS: the browser acceptance smoke suite")
    else:
        say(f"FAIL: the browser acceptance smoke suite ({result})")
    return result


if __name__ == "__main__":
    raise SystemExit(main())
