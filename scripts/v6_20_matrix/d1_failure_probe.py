"""D-1 evidence: which SMTP failure happens in which phase, and what it raises.

V6-20a's D-1 asks what an exception during `digest` delivery should do to the
`digest_recipients` row, and the plan records the default as `sending` when the
client cannot tell the phases apart. That default rests on an observation this
script makes: send the real mail through the real sender
(`site_gpt.app.services.mail.send_email_async`) to a local sink, fail it three
ways, and record (a) how far the SMTP conversation got and (b) the exact
exception the caller receives.

Nothing is patched and nothing under `src/` changes: the mail path is the
shipped one, reached through `MAIL_SERVER`/`MAIL_PORT` exactly as the matrix
worker reaches the sink. The sink is this file's own, not
`stubs.SmtpSink`, because it needs to refuse a `RCPT`, stall after `DATA`
and keep a per-connection verb transcript — the counts the matrix needs are
not enough to name a phase.

The three cases D-1 names:

1. **connect failure** — a loopback port with nothing listening.
2. **refused RCPT** — the sink accepts `MAIL`, answers `550` to `RCPT`.
3. **post-DATA timeout** — the sink accepts the body (`354`, then `.`) and
   never answers, so the client waits for the final `250`.

Two more cases the D-1 answer needs, because they decide whether the default
is required or merely cautious. A timeout **inside the message exchange,
before `DATA`** (the sink accepts `EHLO`/`MAIL` and never answers `RCPT`)
tests whether a pre-DATA and a post-DATA timeout raise the same class — if they
do, a caller cannot classify by type, which is exactly the case D-1's `sending`
default exists for. A **greeting timeout** (TCP connects, no `220`) shows the
one timeout fastapi-mail wraps, so the table does not mistake the connect-phase
wrapper for a message-exchange class.

Run it with the project interpreter, from the repository root:

    uv run python scripts/v6_20_matrix/d1_failure_probe.py

It prints a Markdown table and writes the same data as JSON under
`/tmp/v6_20_d1_probe-<timestamp>/results.json`. `ConnectionConfig.TIMEOUT` is
60 s and this script does not change it, so each timeout case takes about a
minute — the post-DATA one takes two, because the sender's `__aexit__` then
sends `QUIT` to the same stalled server and waits out a second timeout. Nothing
here touches a database, Redis, or a real mail server.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import socketserver
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

LOG_DIR = Path(
    os.getenv("D1_PROBE_LOG_DIR", f"/tmp/v6_20_d1_probe-{datetime.now(UTC):%Y%m%dT%H%M%SZ}")
)

RECIPIENT = "matrix@example.com"

#: How long a stalled handler thread waits before it gives up. Longer than the
#: client's 60 s TIMEOUT plus the `QUIT` that follows it.
STALL_SECONDS = 300.0


class ProbeSink:
    """An SMTP server that can accept, refuse a recipient, or go silent.

    Modes:

    * `accept` — a normal delivery; the message is counted.
    * `refuse_rcpt` — `550 5.1.1` to the first `RCPT`.
    * `stall_after_data` — `354`, read the body, count it, then never answer.
    * `stall_rcpt` — accept `EHLO`/`MAIL`, then never answer the `RCPT`: a read
      timeout inside the message exchange, before `DATA`.
    * `stall_greeting` — accept the TCP connection and never send `220`.
    """

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.port = 0
        self.messages = 0
        self.verbs: list[str] = []
        self._server: socketserver.ThreadingTCPServer | None = None

    def start(self) -> ProbeSink:
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                if outer.mode == "stall_greeting":
                    time.sleep(STALL_SECONDS)
                    return
                self._say("220 127.0.0.1 d1 probe smtp")
                data_mode = False
                while True:
                    line = self.rfile.readline()
                    if not line:
                        return
                    text = line.decode("utf-8", "replace").rstrip("\r\n")
                    if data_mode:
                        if text == ".":
                            data_mode = False
                            outer.messages += 1
                            if outer.mode == "stall_after_data":
                                # The body is accepted; the outcome is withheld,
                                # which is the only state D-1 has to classify.
                                time.sleep(STALL_SECONDS)
                                return
                            self._say("250 2.0.0 stored")
                        continue
                    verb = text.split(" ")[0].upper() if text else ""
                    outer.verbs.append(verb)
                    if verb in {"EHLO", "HELO"}:
                        self._say("250-127.0.0.1")
                        self._say("250 HELP")
                    elif verb in {"MAIL", "RSET", "NOOP"}:
                        self._say("250 2.0.0 ok")
                    elif verb == "RCPT":
                        if outer.mode == "refuse_rcpt":
                            self._say("550 5.1.1 mailbox unavailable")
                        elif outer.mode == "stall_rcpt":
                            # Accepted at the TCP level, silent at the protocol
                            # level: the client times out mid-conversation.
                            time.sleep(STALL_SECONDS)
                            return
                        else:
                            self._say("250 2.1.5 ok")
                    elif verb == "DATA":
                        data_mode = True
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


def closed_port() -> int:
    """A loopback port with nothing listening: bind, read the number, close."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])
    finally:
        probe.close()


def configure(port: int) -> None:
    """Point the shipped mail path at the probe, before it is imported.

    `mail.load_dotenv()` runs at import and does not override values already in
    the environment, so these win over `.env`. `MAIL_USERNAME`/`MAIL_PASSWORD`
    are set to empty rather than deleted for the same reason: an absent key
    would be refilled from `.env`, which turns SMTP AUTH on.
    """
    os.environ.update(
        {
            "MAIL_SERVER": "127.0.0.1",
            "MAIL_PORT": str(port),
            "MAIL_TLS": "false",
            "MAIL_SSL": "false",
            "MAIL_USERNAME": "",
            "MAIL_PASSWORD": "",
            "MAIL_FROM": RECIPIENT,
        }
    )


def chain(exc: BaseException) -> list[str]:
    """The exception and everything it wraps or was raised while handling."""
    names: list[str] = []
    seen: set[int] = set()
    node: BaseException | None = exc
    while node is not None and id(node) not in seen:
        seen.add(id(node))
        names.append(type(node).__name__)
        node = node.__cause__ or node.__context__
    return names


def phase(verbs: list[str], messages: int, mode: str) -> str:
    """Name the furthest point of the SMTP conversation that was reached."""
    if not verbs:
        return "no SMTP conversation (TCP connect or greeting)"
    if messages:
        return "after DATA (body accepted by the server)"
    if "DATA" in verbs:
        return "after DATA was offered, before the body completed"
    if "RCPT" in verbs:
        return "after RCPT, before DATA"
    if "MAIL" in verbs:
        return "after MAIL, before RCPT"
    return "after EHLO/HELO, before MAIL"


CASE_ORDER = [
    "connect_failure",
    "refused_rcpt",
    "timeout_before_data",
    "timeout_after_data",
    "timeout_at_greeting",
]


async def run_case(name: str, mode: str | None) -> dict:
    if mode is None:
        port = closed_port()
        configure(port)
        sink = None
    else:
        sink = ProbeSink(mode).start()
        port = sink.port
        configure(port)

    from site_gpt.app.services import mail as mail_service

    started = time.monotonic()
    error: BaseException | None = None
    try:
        await mail_service.send_email_async(
            RECIPIENT, "D-1 failure probe", "<p>probe</p>"
        )
    except BaseException as exc:  # noqa: BLE001 - the class is the evidence
        error = exc
    elapsed = round(time.monotonic() - started, 2)

    verbs = list(sink.verbs) if sink else []
    messages = sink.messages if sink else 0
    record = {
        "case": name,
        "sink_mode": mode or "nothing listening",
        "port": port,
        "reached": phase(verbs, messages, mode or "closed"),
        "verbs": verbs,
        "messages": messages,
        "seconds": elapsed,
        "raised": type(error).__name__ if error else None,
        "raised_module": type(error).__module__ if error else None,
        "chains": chain(error) if error else [],
        "message": (str(error).splitlines()[0][:200] if error else None),
        "is_aiosmtplib_exception": bool(error)
        and any(base.__module__.startswith("aiosmtplib") for base in type(error).__mro__),
    }
    if sink:
        sink.stop()
    return record


def report(records: list[dict]) -> None:
    by_case = {record["case"]: record for record in records}
    print("\n# D-1 failure-class probe — recorded run\n")
    print(f"- run started: {records[0]['started']}")
    print(f"- commit: `{records[0]['commit']}`")
    print(f"- python: {records[0]['python']}")
    print(
        "- sender: `site_gpt.app.services.mail.send_email_async` "
        "(fastapi-mail `FastMail.send_message` → aiosmtplib "
        f"{records[0]['aiosmtplib']}), unpatched"
    )
    print(f"- sink: this file's `ProbeSink` on 127.0.0.1, `MAIL_TLS=false`")
    print("")
    print("| Case | Reached | Raised | Message | Seconds |")
    print("|---|---|---|---|---|")
    for name in CASE_ORDER:
        record = by_case.get(name)
        if not record:
            continue
        raised = record["raised"] or "no exception"
        chains = record["chains"]
        if len(chains) > 1:
            raised += " (`" + " ← ".join(chains) + "`)"
        print(
            f"| {name} | {record['reached']} | `{raised}` | "
            f"{record['message'] or '—'} | {record['seconds']} |"
        )
    print("")
    for name in CASE_ORDER:
        record = by_case.get(name)
        if not record:
            continue
        print(f"<details><summary>{name} — evidence</summary>\n")
        print(f"- sink mode: {record['sink_mode']} on 127.0.0.1:{record['port']}")
        print(f"- verbs the server saw: {record['verbs'] or 'none'}")
        print(f"- bodies the server accepted: {record['messages']}")
        print(f"- exception chain: {' ← '.join(record['chains']) or 'none'}")
        print(
            f"- raised inside aiosmtplib: {record['is_aiosmtplib_exception']}"
        )
        print(f"- elapsed: {record['seconds']} s")
        print("\n</details>\n")

    post = by_case.get("timeout_after_data") or {}
    pre = by_case.get("timeout_before_data") or {}
    greet = by_case.get("timeout_at_greeting") or {}
    connect = by_case.get("connect_failure") or {}
    rcpt = by_case.get("refused_rcpt") or {}
    print("## What this shows against D-1's `sending` default\n")
    print(
        f"- **Post-DATA timeout** raised `{post.get('raised')}` "
        f"(`{post.get('raised_module')}`) after the server counted "
        f"{post.get('messages')} accepted body: the mail may already have gone out."
    )
    print(
        f"- **Pre-DATA timeout**, stalled at `RCPT` inside the message exchange, "
        f"raised `{pre.get('raised')}` (`{pre.get('raised_module')}`) with "
        f"{pre.get('messages')} body accepted."
    )
    print(
        f"- **Connect failure** raised `{connect.get('raised')}` "
        f"(`{connect.get('raised_module')}`; aiosmtplib class: "
        f"{connect.get('is_aiosmtplib_exception')}) — fastapi-mail wraps every "
        "connect/login error, so the aiosmtplib cause is only in the chain."
    )
    print(
        f"- **Refused RCPT** raised `{rcpt.get('raised')}` "
        f"(`{rcpt.get('raised_module')}`; aiosmtplib class: "
        f"{rcpt.get('is_aiosmtplib_exception')})."
    )
    print(
        f"- **Greeting timeout** (TCP connected, no `220`) raised "
        f"`{greet.get('raised')}` (`{greet.get('raised_module')}`) — again the "
        "connect-phase wrapper, not the message-exchange class."
    )
    if post.get("raised") == pre.get("raised") and post.get("raised"):
        print(
            "- A timeout **inside the message exchange raises the same class before "
            "and after `DATA`** (`"
            + str(post.get("raised"))
            + "`), so the sender cannot locate the phase from the exception type; "
            "D-1's default of `sending` is the only classification that cannot "
            "duplicate a send on the ambiguous case."
        )
    elif post.get("raised") and pre.get("raised"):
        print(
            "- The two in-exchange timeouts raise **different** classes, so the "
            "class alone does separate a pre-DATA timeout from a post-DATA one."
        )
    print("")

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fields = (
        "case",
        "sink_mode",
        "port",
        "reached",
        "verbs",
        "messages",
        "seconds",
        "raised",
        "raised_module",
        "chains",
        "message",
        "is_aiosmtplib_exception",
    )
    payload = {"started": records[0]["started"], "commit": records[0]["commit"]}
    payload["results"] = [
        {key: record[key] for key in fields if key in record} for record in records
    ]
    (LOG_DIR / "results.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"raw results: {LOG_DIR / 'results.json'}")


def git_commit() -> str:
    import subprocess

    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except Exception:  # noqa: BLE001 - a missing git is not a probe failure
        return "unknown"


async def main() -> int:
    import aiosmtplib

    started = datetime.now(UTC).isoformat()
    records = []
    for name, mode in [
        ("connect_failure", None),
        ("refused_rcpt", "refuse_rcpt"),
        ("timeout_before_data", "stall_rcpt"),
        ("timeout_after_data", "stall_after_data"),
        ("timeout_at_greeting", "stall_greeting"),
    ]:
        record = await run_case(name, mode)
        record["started"] = started
        record["commit"] = git_commit()
        record["python"] = sys.version.split()[0]
        record["aiosmtplib"] = aiosmtplib.__version__
        records.append(record)
        print(
            f"  [{name}] reached {record['reached']}; raised "
            f"{record['raised'] or 'nothing'} in {record['seconds']} s",
            flush=True,
        )
    report(records)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
