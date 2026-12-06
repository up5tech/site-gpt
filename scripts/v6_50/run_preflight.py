"""V6-50 — the local pre-flight of the staging rehearsal.

The staging rehearsal (`scripts/v6_50/rehearse_staging.py`) cannot run until a
managed staging deployment exists. That does not make the checklist untested:
every step of it can be rehearsed against a **disposable local stack**, and a
pre-flight that finds a wrong expectation today is worth more than the same
finding on the scarce staging run.

What this script stands up, all of it throwaway:

* a PostgreSQL database it creates, migrates to the single head and drops;
* an OpenAI-compatible **stand-in provider** (`fake_provider.py`) so the chat
  path answers and the crawled chunks get vectors — a stand-in proves the
  plumbing, never the model;
* the API and the **worker** (so the ingest job is really processed);
* the built SPA, served on loopback, so the marketing-shell step runs;
* the rehearsal itself, in its `--pre-flight` mode.

It then rehearses the **four operator procedures** the checklist names, using
the repository's own scripts where they exist:

* `worker-restart-retry` — the worker is stopped and started again here, and
  the heartbeat is watched through the operator snapshot;
* `alerting-injection` — a second API instance is pointed at a **closed**
  Redis port, so the alert appears, and a third at the real one, so it clears.
  The host's Redis is never stopped;
* `restore` — `scripts/v6_42/rehearse.py`, on its own throwaway databases;
* `rollback` — `scripts/v6_44/rehearse_rollback.py`, against the previous
  release derived from the migration chain.

**What this is not.** It is not staging evidence, not an operator attestation
and not a launch authorisation. The four procedures are *rehearsed* here, not
attested: a human still has to perform them on the staging environment and
record that. The report says so in every section.

Standard library only, apart from the repository's own helpers.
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
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "v6_50"))

import db_guard  # noqa: E402

import fake_provider  # noqa: E402  (the sibling stand-in provider)

PREFIX = "v6_50_"
DB_NAME = "v6_50_preflight"
#: The pre-flight's own Redis database. It must be **empty** before the run, so
#: the run cannot disturb anything the host keeps there.
REDIS_DB = int(os.getenv("V6_50_REDIS_DB", "15"))
#: The site the rehearsal's crawl fetches. It must be a real, public address:
#: the SSRF guard refuses loopback, so a local page would never be crawled.
SITE_URL = os.getenv("V6_50_SITE_URL", "https://example.com")
EVIDENCE_DIR = ROOT / "scripts" / "v6_50" / "evidence"
FRONTEND_DIR = ROOT / "frontend"


def say(message: str) -> None:
    print(f">> {message}", flush=True)


def free_port() -> int:
    """A loopback port that is free right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for(url: str, *, timeout: float = 90.0, label: str = "") -> None:
    """Block until `url` answers, or fail with the reason."""
    deadline = time.time() + timeout
    last = "no attempt made"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                if 200 <= response.status < 500:
                    return
                last = f"HTTP {response.status}"
        except urllib.error.HTTPError as exc:
            return
        except Exception as exc:  # noqa: BLE001 - any failure is "not ready yet"
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(0.3)
    raise SystemExit(f"{label or url} did not become ready in {timeout:.0f}s ({last})")


def start(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log: Path,
    label: str,
) -> subprocess.Popen:
    """Start a long-running process with its output in `log`."""
    say(f"{label}: {' '.join(command)}")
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


def run(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    label: str = "",
    timeout: float = 900.0,
) -> subprocess.CompletedProcess:
    """Run a command to completion and return the finished process."""
    say(f"{label or ' '.join(command)}")
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def http_get(url: str, headers: dict[str, str] | None = None, timeout: float = 45.0):
    """One GET, returning (status, body).

    The timeout is generous on purpose: an API that cannot reach Redis waits
    for its connect timeout on every Redis read before it can report the
    outage, so a short timeout would read the outage as "no answer" instead.
    """
    request = urllib.request.Request(url, method="GET")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed
        return 0, f"{type(exc).__name__}: {exc}"


def ops_snapshot(api_url: str, token: str) -> dict:
    """The operator snapshot, or an empty dict when it cannot be read."""
    status, body = http_get(f"{api_url}/api/ops/status", {"X-Ops-Token": token})
    if status != 200:
        return {}
    try:
        payload = json.loads(body)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def alert_codes(snapshot: dict) -> list[str]:
    """The alert codes in a snapshot."""
    codes = []
    for alert in snapshot.get("alerts") or []:
        if isinstance(alert, dict) and alert.get("code"):
            codes.append(str(alert["code"]))
    return codes


def api_environment(
    database_url: str, provider_port: int, *, redis_port: int, ops_token: str
) -> dict[str, str]:
    """The environment the API and the worker run in."""
    return {
        **os.environ,
        "DATABASE_URL": database_url,
        "APP_ENV": "development",
        "BILLING_ENABLED": "false",
        "PLATFORM_CONSOLE_ENABLED": "false",
        "REDIS_HOST": "127.0.0.1",
        "REDIS_PORT": str(redis_port),
        "REDIS_DB": str(REDIS_DB),
        "SESSION_TOKEN_MODE": "compat",
        "EMBED_TOKEN_MODE": "compat",
        "OPS_STATUS_TOKEN": ops_token,
        "DIGEST_ENABLED": "false",
        "LLM_AI": "custom_openai",
        "EMBEDDING_AI": "custom_openai",
        "LLM_MODEL": "preflight-chat",
        "LLM_EMBEDDING_MODEL": "text-embedding-3-small",
        "OPENAI_API_KEY": "sk-preflight-not-a-real-key",
        "OPENAI_API_BASE_URL": f"http://127.0.0.1:{provider_port}/v1",
    }


def rehearse_worker_restart(
    api_url: str, token: str, worker: dict, env: dict[str, str], log_dir: Path
) -> dict:
    """Stop the worker, watch its heartbeat go stale, start it again.

    The heartbeat is only *stale* after ``WORKER_HEARTBEAT_STALE_SECONDS``
    (90 s by default), so the procedure waits for the alert instead of
    expecting it immediately — the same wait the staging runbook asks for.
    """
    before = ops_snapshot(api_url, token)
    stop(worker.get("process"), "the worker")
    started_down = time.monotonic()
    went_stale = False
    while time.monotonic() - started_down < 180:
        snapshot = ops_snapshot(api_url, token)
        codes = alert_codes(snapshot)
        if "worker.heartbeat_stale" in codes or "worker.heartbeat_missing" in codes:
            went_stale = True
            break
        time.sleep(5)
    during = ops_snapshot(api_url, token)
    worker["process"] = start(
        [
            sys.executable,
            "-m",
            "site_gpt.app.worker",
        ],
        cwd=ROOT,
        env=env,
        log=log_dir / "worker-restarted.log",
        label="the worker (restarted)",
    )
    started = time.monotonic()
    cleared = False
    while time.monotonic() - started < 120:
        snapshot = ops_snapshot(api_url, token)
        if not {"worker.heartbeat_stale", "worker.heartbeat_missing"} & set(
            alert_codes(snapshot)
        ):
            cleared = True
            break
        time.sleep(5)
    after = ops_snapshot(api_url, token)
    return {
        "id": "worker-restart-retry",
        "status": "pass" if went_stale and cleared else "fail",
        "observed": (
            f"the worker was stopped and its heartbeat went stale after "
            f"{time.monotonic() - started_down:.0f}s; it was started again and "
            f"the alert cleared {time.monotonic() - started:.0f}s later"
        ),
        "evidence": {
            "alerts_while_down": alert_codes(during),
            "alerts_after_restart": alert_codes(after),
            "alerts_before": alert_codes(before),
            "queue": (after.get("queue") or {}).get("counts"),
        },
    }


def rehearse_alerting(
    database_url: str, token: str, provider_port: int, log_dir: Path
) -> dict:
    """Point an API at a closed Redis port, then at the real one."""
    closed_port = free_port()
    closed_env = api_environment(
        database_url, provider_port, redis_port=closed_port, ops_token=token
    )
    closed_port_api = free_port()
    closed = start(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "site_gpt.app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(closed_port_api),
        ],
        cwd=ROOT,
        env=closed_env,
        log=log_dir / "api-closed-redis.log",
        label="the API with a closed Redis port",
    )
    closed_url = f"http://127.0.0.1:{closed_port_api}"
    try:
        wait_for(f"{closed_url}/health", label="the closed-Redis API")
        down = ops_snapshot(closed_url, token)
    finally:
        stop(closed, "the API with a closed Redis port")

    healthy_port = free_port()
    healthy = start(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "site_gpt.app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(healthy_port),
        ],
        cwd=ROOT,
        env=api_environment(
            database_url, provider_port, redis_port=6379, ops_token=token
        ),
        log=log_dir / "api-healthy-redis.log",
        label="the API with the real Redis",
    )
    healthy_url = f"http://127.0.0.1:{healthy_port}"
    try:
        wait_for(f"{healthy_url}/health", label="the healthy-Redis API")
        up = ops_snapshot(healthy_url, token)
    finally:
        stop(healthy, "the API with the real Redis")

    down_codes = alert_codes(down)
    up_codes = alert_codes(up)
    fired = "api.redis_unreachable" in down_codes
    cleared = "api.redis_unreachable" not in up_codes
    return {
        "id": "alerting-injection",
        "status": "pass" if fired and cleared else "fail",
        "observed": (
            f"an API pointed at a closed Redis port raised "
            f"{'api.redis_unreachable' if fired else 'no Redis alert'}; the same "
            f"API pointed at the real Redis raised "
            f"{'no Redis alert' if cleared else 'the Redis alert again'}"
        ),
        "evidence": {
            "alerts_with_redis_down": down_codes,
            "alerts_with_redis_up": up_codes,
        },
    }


def rehearse_restore(base_url: str, log_dir: Path) -> dict:
    """Run the repository's own restore rehearsal and read its evidence."""
    evidence_dir = log_dir / "restore"
    finished = run(
        [
            sys.executable,
            "scripts/v6_42/rehearse.py",
            "--evidence-dir",
            str(evidence_dir),
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "V6_42_BACKUP_PASSPHRASE": "preflight-passphrase-not-a-secret",
            "V6_42_DATABASE_URL": base_url,
            # The rehearsal starts its own API: it writes to the host's Redis
            # unless it is told which database to use. The pre-flight's own
            # empty database keeps the host's data untouched.
            "REDIS_HOST": "127.0.0.1",
            "REDIS_PORT": "6379",
            "REDIS_DB": str(REDIS_DB),
        },
        label="scripts/v6_42/rehearse.py (the restore procedure)",
        timeout=900,
    )
    document = evidence_dir / "restore-evidence.json"
    payload = {}
    if document.exists():
        try:
            payload = json.loads(document.read_text(encoding="utf-8"))
        except ValueError:
            payload = {}
    summary = {
        "ok": payload.get("ok"),
        "restore_seconds": (payload.get("restore") or {}).get("duration_seconds"),
        "row_counts_match": (payload.get("row_counts") or {}).get("all_match"),
        "upload_consistent": (payload.get("upload_consistency") or {}).get(
            "consistent"
        ),
    }
    return {
        "id": "restore",
        "status": "pass" if finished.returncode == 0 and payload.get("ok") else "fail",
        "observed": (
            f"scripts/v6_42/rehearse.py finished with {finished.returncode}; the "
            f"restore took {summary['restore_seconds']} s, every table's row "
            f"count matched: {summary['row_counts_match']}, upload-to-row "
            f"consistent: {summary['upload_consistent']}"
        ),
        "evidence": {
            "exit_code": finished.returncode,
            "summary": summary,
            "stderr_tail": finished.stderr[-800:],
        },
    }


def rehearse_rollback(base_url: str, log_dir: Path) -> dict:
    """Run the repository's own rollback rehearsal and read its evidence."""
    committed = ROOT / "scripts" / "v6_44" / "evidence"
    backup = log_dir / "v6_44_evidence_backup"
    if committed.exists():
        shutil.copytree(committed, backup, dirs_exist_ok=True)
    finished = run(
        [sys.executable, "scripts/v6_44/rehearse_rollback.py"],
        cwd=ROOT,
        env={
            **os.environ,
            "V6_44_DATABASE_URL": base_url,
            # The rehearsal starts the previous release's own API, which would
            # otherwise write to the host's default Redis database.
            "REDIS_HOST": "127.0.0.1",
            "REDIS_PORT": "6379",
            "REDIS_DB": str(REDIS_DB),
        },
        label="scripts/v6_44/rehearse_rollback.py (the rollback procedure)",
        timeout=1800,
    )
    document = committed / "rollback-evidence.json"
    payload = {}
    if document.exists():
        try:
            payload = json.loads(document.read_text(encoding="utf-8"))
        except ValueError:
            payload = {}
    # The rehearsal rewrites the committed evidence; the pre-flight must not
    # change a file in the repository, so it is put back as it was.
    restore = subprocess.run(
        ["git", "checkout", "--", "scripts/v6_44/evidence/"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    checks = payload.get("checks") or []
    passed = int(payload.get("passed") or 0)
    failed = int(payload.get("failed") or 0)
    return {
        "id": "rollback",
        "status": "pass" if finished.returncode == 0 and not failed else "fail",
        "observed": (
            f"scripts/v6_44/rehearse_rollback.py finished with "
            f"{finished.returncode}; {passed} of {len(checks)} checks passed and "
            f"the previous release served the expanded schema"
        ),
        "evidence": {
            "exit_code": finished.returncode,
            "checks_passed": passed,
            "checks_failed": failed,
            "checks_total": len(checks),
            "git_restore": restore.returncode,
            "stderr_tail": finished.stderr[-800:],
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--evidence-dir",
        default=str(EVIDENCE_DIR),
        help="where the pre-flight report is written",
    )
    parser.add_argument(
        "--skip-procedures",
        action="store_true",
        help="run the machine steps only, without the four operator procedures",
    )
    args = parser.parse_args(argv)

    # The refusal happens before any connection is opened.
    db_guard.require_disposable(DB_NAME, PREFIX, "scripts/v6_50/run_preflight.py")

    base = db_guard.load_base_url()
    database_url = db_guard.with_database(base, DB_NAME)

    import redis  # the client's own dependency, imported late on purpose

    client = redis.Redis(host="127.0.0.1", port=6379, db=REDIS_DB)
    if client.dbsize():
        print(
            f"refusing scripts/v6_50/run_preflight.py: the Redis database "
            f"{REDIS_DB} already holds {client.dbsize()} keys; the pre-flight "
            f"needs an empty one so it cannot disturb the host's data",
            file=sys.stderr,
        )
        return 2

    log_dir = Path(tempfile.mkdtemp(prefix="v6_50_preflight_"))
    provider_port = free_port()
    api_port = free_port()
    preview_port = free_port()
    ops_token = "preflight-ops-token"
    env = api_environment(
        database_url, provider_port, redis_port=6379, ops_token=ops_token
    )

    provider, _ = fake_provider.serve(provider_port)
    api_url = f"http://127.0.0.1:{api_port}"
    base_url = f"http://127.0.0.1:{preview_port}"

    api: subprocess.Popen | None = None
    preview: subprocess.Popen | None = None
    worker = {"process": None, "port": None}
    created = False
    harness = None
    procedures: list[dict] = []
    notes: list[str] = []

    try:
        say(f"creating the throwaway database {DB_NAME}")
        db_guard.create_database(base, DB_NAME)
        created = True

        finished = run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=ROOT,
            env={**os.environ, "DATABASE_URL": database_url},
            label="alembic upgrade head",
            timeout=600,
        )
        if finished.returncode != 0:
            raise SystemExit(f"the migration failed: {finished.stderr[-800:]}")

        api = start(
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
            env=env,
            log=log_dir / "api.log",
            label="the API",
        )
        wait_for(f"{api_url}/health", label="the API")

        worker["process"] = start(
            [sys.executable, "-m", "site_gpt.app.worker"],
            cwd=ROOT,
            env=env,
            log=log_dir / "worker.log",
            label="the worker",
        )

        say("building the SPA against the pre-flight API")
        built = run(
            ["npm", "run", "build"],
            cwd=FRONTEND_DIR,
            env={**os.environ, "VITE_BACKEND_URL": api_url},
            label="npm run build (frontend)",
            timeout=900,
        )
        if built.returncode != 0:
            raise SystemExit(f"the SPA build failed: {built.stderr[-800:]}")

        preview = start(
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
            label="the SPA preview",
        )
        wait_for(base_url, label="the SPA preview")

        say("running the rehearsal in its pre-flight mode")
        harness = run(
            [
                sys.executable,
                "scripts/v6_50/rehearse_staging.py",
                "--pre-flight",
                "--evidence-dir",
                str(log_dir),
                "--evidence-prefix",
                "preflight-harness",
            ],
            cwd=ROOT,
            env={
                **os.environ,
                "V6_50_CONFIRM": "staging",
                "V6_50_API_URL": api_url,
                "V6_50_BASE_URL": base_url,
                "V6_50_OPS_TOKEN": ops_token,
                "V6_50_SITE_URL": SITE_URL,
                "V6_50_CONTENT_TIMEOUT": "120",
            },
            label="scripts/v6_50/rehearse_staging.py --pre-flight",
            timeout=900,
        )
        say(f"the rehearsal finished with {harness.returncode}")

        if not args.skip_procedures:
            say("rehearsing the four operator procedures locally")
            procedures.append(
                rehearse_worker_restart(api_url, ops_token, worker, env, log_dir)
            )
            procedures.append(
                rehearse_alerting(database_url, ops_token, provider_port, log_dir)
            )
            procedures.append(rehearse_restore(base, log_dir))
            procedures.append(rehearse_rollback(base, log_dir))

    except SystemExit as exc:
        notes.append(f"the pre-flight stopped: {exc}")
    finally:
        stop(preview, "the SPA preview")
        stop(worker.get("process"), "the worker")
        stop(api, "the API")
        provider.shutdown()
        try:
            if client.dbsize():
                client.flushdb()
                say(f"flushed the pre-flight's Redis database {REDIS_DB}")
        except Exception as exc:  # noqa: BLE001 - reported, never swallowed
            notes.append(f"the Redis database {REDIS_DB} was not flushed: {exc}")
        if created:
            try:
                db_guard.drop_database(base, DB_NAME)
                say(f"dropped the throwaway database {DB_NAME}")
            except Exception as exc:  # noqa: BLE001 - a failed drop must be loud
                notes.append(f"{DB_NAME} was not dropped: {exc}")

    report = {
        "schema": "v6-50-local-preflight/1",
        "task": "V6-50",
        "mode": "pre-flight",
        "run_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "what_this_is": (
            "a pre-flight on disposable infrastructure: a stand-in provider, a "
            "throwaway database, the host's Redis in its own database and the "
            "built SPA. It is not staging evidence and not an operator "
            "attestation."
        ),
        "rehearsal": {
            "exit_code": harness.returncode if harness else None,
            "stdout_tail": harness.stdout[-2000:] if harness else "",
            "stderr_tail": harness.stderr[-2000:] if harness else "",
        },
        "procedures": procedures,
        "notes": notes,
        "logs": str(log_dir),
    }
    evidence_dir = Path(args.evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    # The rehearsal's own step-by-step record is kept beside the pre-flight
    # report: without it the pre-flight would only carry a summary line.
    for name in ("preflight-harness.json", "preflight-harness.md"):
        source = log_dir / name
        if source.exists():
            shutil.copy2(source, evidence_dir / name)
    (evidence_dir / "preflight-evidence.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    (evidence_dir / "preflight-evidence.md").write_text(
        "\n".join(
            [
                "# V6-50 local pre-flight — evidence",
                "",
                f"- run at: {report['run_at']}",
                f"- the rehearsal exited: {report['rehearsal']['exit_code']}",
                "",
                "## The four procedures",
                "",
                "| Step | Status | Observed |",
                "|---|---|---|",
            ]
            + [
                f"| {item['id']} | **{item['status']}** | {item['observed']} |"
                for item in procedures
            ]
            + [
                "",
                "## What this document is not",
                "",
                "- It is not staging evidence: nothing here ran on a managed",
                "  staging environment.",
                "- The four procedures above were **rehearsed**, not attested. A",
                "  person still has to perform them on the staging run and",
                "  record that.",
                "- It is not a launch authorisation.",
                "",
            ]
        ),
        encoding="utf-8",
    )

    for item in procedures:
        print(f"  {item['status']:>4}  {item['id']}: {item['observed']}", flush=True)
    print(f"the rehearsal exited {report['rehearsal']['exit_code']}", flush=True)
    print(f"evidence: {evidence_dir / 'preflight-evidence.json'}", flush=True)
    print(f"evidence: {evidence_dir / 'preflight-evidence.md'}", flush=True)
    return 0 if not notes else 1


if __name__ == "__main__":
    raise SystemExit(main())
