"""Local stand-ins for the seven-scenario matrix (V6-20).

Three servers, each counting what it serves so a scenario can say "the mail
went out once" or "the provider was called twice" without reading a traceback:

* `PageServer` — static pages plus a `sitemap.xml`, so `ingest` and
  `sitemap_scan` have a real site to fetch. It can be told to answer 500 for one
  path, which is the transient-failure knob for the HTTP types.
* `ProviderStub` — an OpenAI-compatible `/v1/embeddings` and
  `/v1/chat/completions`, reached by the worker through `OPENAI_API_BASE_URL`
  (no monkeypatching in the application). Its modes are `ok`, `fail` (always
  500) and `fail_once` (500 on the first call only).
* `SmtpSink` — enough of SMTP for `fastapi-mail`/`aiosmtplib` to deliver, and a
  counter of accepted messages.

Nothing here is imported by the application; the worker only ever sees a base
URL, a port and a socket.
"""

from __future__ import annotations

import hashlib
import json
import socketserver
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _serve(server) -> threading.Thread:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


class _Quiet(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:  # noqa: D401 - silence the default log
        return


# -- pages and sitemap ------------------------------------------------------


PAGE_HTML = """<!doctype html>
<html><head><title>{title}</title></head>
<body><main><h1>{title}</h1>
<p>{body}</p>
<p><a href="/article">Article</a> <a href="/about">About</a></p>
</main></body></html>
"""


@dataclass
class PageServer:
    """A site with two pages and a sitemap, countable and breakable."""

    port: int = 0
    hits: list[str] = field(default_factory=list)
    failing: set[str] = field(default_factory=set)
    _server: ThreadingHTTPServer | None = None

    def start(self) -> PageServer:
        outer = self

        class Handler(_Quiet):
            def do_GET(self) -> None:  # noqa: N802 - http.server's spelling
                path = self.path.split("?")[0]
                outer.hits.append(path)
                if path in outer.failing:
                    self._send(500, "text/plain", b"stub failure")
                    return
                if path == "/sitemap.xml":
                    body = (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                        f"<url><loc>{outer.url('/')}</loc></url>"
                        f"<url><loc>{outer.url('/article')}</loc></url>"
                        "</urlset>"
                    ).encode()
                    self._send(200, "application/xml", body)
                    return
                if path == "/robots.txt":
                    self._send(200, "text/plain", b"User-agent: *\nAllow: /\n")
                    return
                titles = {
                    "/": "Matrix home",
                    "/article": "Matrix article",
                    "/about": "About the matrix",
                }
                if path not in titles:
                    self._send(404, "text/plain", b"not found")
                    return
                body = PAGE_HTML.format(
                    title=titles[path],
                    body=(
                        "This page exists so the crawl has real text to store. "
                        "It describes a knowledge base seed for the matrix run."
                    ),
                ).encode()
                self._send(200, "text/html; charset=utf-8", body)

            def _send(self, code: int, kind: str, body: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.port = int(self._server.server_address[1])
        _serve(self._server)
        return self

    def url(self, path: str = "/") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def fetch_count(self) -> int:
        return sum(1 for hit in self.hits if hit.startswith("/") and hit != "/robots.txt")

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


# -- provider stub ----------------------------------------------------------


def _vector(text: str, dimensions: int = 1536) -> list[float]:
    """A deterministic unit vector, so two runs embed the same text alike."""
    raw = hashlib.sha256(text.encode("utf-8")).digest()
    values = []
    for index in range(dimensions):
        byte = raw[index % len(raw)]
        values.append((byte / 255.0) * 2.0 - 1.0)
    norm = sum(value * value for value in values) ** 0.5 or 1.0
    return [value / norm for value in values]


@dataclass
class ProviderStub:
    """An OpenAI-compatible endpoint whose calls are counted and switchable."""

    port: int = 0
    chat_mode: str = "ok"  # ok | fail | fail_once | fail_n:<calls> | fail_first:<calls>
    embed_mode: str = "ok"
    chat_calls: int = 0
    embed_calls: int = 0
    #: Calls across both routes, for the modes that fail a number of *provider*
    #: calls rather than a number of calls on one route.
    total_calls: int = 0
    _server: ThreadingHTTPServer | None = None

    def start(self) -> ProviderStub:
        outer = self

        class Handler(_Quiet):
            def do_POST(self) -> None:  # noqa: N802 - http.server's spelling
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b"{}"
                try:
                    payload = json.loads(body or b"{}")
                except ValueError:
                    payload = {}
                path = self.path.split("?")[0]
                if path.endswith("/embeddings"):
                    outer.embed_calls += 1
                    outer.total_calls += 1
                    if outer._should_fail(
                        outer.embed_mode, outer.embed_calls, outer.total_calls
                    ):
                        self._send(500, {"error": {"message": "stub failure"}})
                        return
                    inputs = payload.get("input")
                    texts = inputs if isinstance(inputs, list) else [str(inputs or "")]
                    self._send(
                        200,
                        {
                            "object": "list",
                            "model": payload.get("model") or "stub-embedding",
                            "data": [
                                {
                                    "object": "embedding",
                                    "index": index,
                                    "embedding": _vector(str(text)),
                                }
                                for index, text in enumerate(texts)
                            ],
                            "usage": {"prompt_tokens": 1, "total_tokens": 1},
                        },
                    )
                    return
                if path.endswith("/chat/completions"):
                    outer.chat_calls += 1
                    outer.total_calls += 1
                    if outer._should_fail(
                        outer.chat_mode, outer.chat_calls, outer.total_calls
                    ):
                        self._send(500, {"error": {"message": "stub failure"}})
                        return
                    # Insights requires exactly one result per conversation and
                    # fails the whole batch otherwise, so count the delimited
                    # blocks the classifier prompt carries ("Conversation N:")
                    # and answer with one entry each. Any other caller (topics)
                    # gets the single object it reads label/summary from.
                    count = 0
                    for message in payload.get("messages") or []:
                        text = str((message or {}).get("content") or "")
                        count = max(count, text.count("Conversation "))
                    entry = {
                        "label": "matrix topic",
                        "summary": "recorded by the matrix stub",
                        "sentiment": "neutral",
                        "resolution": "resolved",
                    }
                    content = json.dumps([entry for _ in range(count)] if count else entry)
                    self._send(
                        200,
                        {
                            "id": "chatcmpl-stub",
                            "object": "chat.completion",
                            "created": 0,
                            "model": payload.get("model") or "stub-chat",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": content},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 1,
                                "completion_tokens": 1,
                                "total_tokens": 2,
                            },
                        },
                    )
                    return
                self._send(404, {"error": {"message": f"no stub route {path}"}})

            def _send(self, code: int, payload: dict) -> None:
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.port = int(self._server.server_address[1])
        _serve(self._server)
        return self

    @staticmethod
    def _should_fail(mode: str, calls: int, total: int | None = None) -> bool:
        if mode == "fail":
            return True
        if mode == "fail_once":
            return calls == 1
        if mode.startswith("fail_n:"):
            return calls <= int(mode.split(":", 1)[1])
        if mode.startswith("fail_first:"):
            # `fail_first:3` fails the first three calls across *both* routes.
            # Two modes exist because only one of them is the transient scenario
            # 5 is about: the provider client retries a 500 twice on its own, so
            # a `fail_once` is answered by the SDK and never reaches the handler
            # (the 2026-12-01 run recorded that as an absorbed failure). Failing
            # more calls than the client retries makes the handler's own choice
            # the thing measured — and counting across routes is what lets the
            # *retry* succeed whichever provider a type calls first.
            return (total if total is not None else calls) <= int(
                mode.split(":", 1)[1]
            )
        return False

    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def reset(self) -> None:
        self.chat_mode = "ok"
        self.embed_mode = "ok"
        self.total_calls = 0
        self.chat_calls = 0
        self.embed_calls = 0

    def calls(self) -> int:
        return self.chat_calls + self.embed_calls

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


# -- SMTP sink --------------------------------------------------------------


@dataclass
class SmtpSink:
    """A local SMTP server that accepts a message and counts it."""

    port: int = 0
    messages: int = 0
    recipients: list[str] = field(default_factory=list)
    _server: socketserver.ThreadingTCPServer | None = None

    def start(self) -> SmtpSink:
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                self._say("220 127.0.0.1 matrix smtp")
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
                            self._say("250 2.0.0 stored")
                        continue
                    verb = text.split(" ")[0].upper() if text else ""
                    if verb in {"EHLO", "HELO"}:
                        self._say("250-127.0.0.1")
                        self._say("250 HELP")
                    elif verb in {"MAIL", "RSET", "NOOP"}:
                        self._say("250 2.0.0 ok")
                    elif verb == "RCPT":
                        address = text.split(":", 1)[-1].strip(" <>")
                        if address:
                            outer.recipients.append(address)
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
        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", self.port), Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        thread.start()
        return self

    def reset(self) -> None:
        self.messages = 0
        self.recipients = []

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
