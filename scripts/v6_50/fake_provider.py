"""A stand-in OpenAI-compatible provider for the V6-50 pre-flight.

The rehearsal's chat step needs a provider that answers, and the crawl's
chunks need vectors, or the retrieval path is never exercised. This server
answers the two endpoints the application uses and nothing else:

* ``POST /v1/embeddings`` — the vectors the ingest and the query share;
* ``POST /v1/chat/completions`` — the answer, with the retrieved context
  quoted back so the evidence shows the content really came from the crawl.

**The vectors are deliberately close to each other.** Every text gets the same
base direction plus a tiny per-text perturbation, so a query and the chunk it
retrieves are within a cosine distance far below ``RAG_MAX_DISTANCE`` — the
retrieval path is exercised end to end. This is a *stand-in*, not a model: it
knows nothing, ranks nothing and proves nothing about answer quality. It
proves the plumbing.

Standard library only, and it binds to loopback.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

#: The dimension the application's vector column uses.
DIMENSIONS = 1536

#: How far a text's vector may stray from the base direction. Small enough
#: that any two texts stay within the retrieval threshold, large enough that
#: two different texts do not get the identical vector.
PERTURBATION = 0.004


def _base_direction() -> list[float]:
    """One fixed direction, normalised."""
    generator = random.Random(20261206)
    values = [generator.uniform(-1.0, 1.0) for _ in range(DIMENSIONS)]
    norm = math.sqrt(sum(value * value for value in values))
    return [value / norm for value in values]


BASE = _base_direction()


def vector_for(text: str) -> list[float]:
    """The vector for one text: the base direction plus a small nudge."""
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    generator = random.Random(int.from_bytes(digest[:8], "big"))
    values = [
        BASE[index] + PERTURBATION * generator.uniform(-1.0, 1.0)
        for index in range(DIMENSIONS)
    ]
    norm = math.sqrt(sum(value * value for value in values))
    return [value / norm for value in values]


def _context_from(messages: list[dict]) -> str:
    """The retrieved context the application put in the human message."""
    for message in messages:
        content = message.get("content")
        if not isinstance(content, str):
            continue
        if content.startswith("Context:"):
            return content
    return ""


class Handler(BaseHTTPRequestHandler):
    """The two endpoints, and a clear answer for everything else."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *_args) -> None:  # noqa: D102 - quiet by default
        return

    def _reply(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802 - the BaseHTTPRequestHandler's name
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            self._reply(400, {"error": {"message": "the body is not JSON"}})
            return
        if self.path.rstrip("/").endswith("/embeddings"):
            self._embeddings(payload)
        elif self.path.rstrip("/").endswith("/chat/completions"):
            self._chat(payload)
        else:
            self._reply(404, {"error": {"message": f"no endpoint at {self.path}"}})

    def _embeddings(self, payload: dict) -> None:
        texts = payload.get("input")
        if isinstance(texts, str):
            texts = [texts]
        if not isinstance(texts, list):
            self._reply(400, {"error": {"message": "input is required"}})
            return
        data = [
            {"object": "embedding", "index": index, "embedding": vector_for(str(text))}
            for index, text in enumerate(texts)
        ]
        self._reply(
            200,
            {
                "object": "list",
                "data": data,
                "model": payload.get("model") or "preflight-embedding",
                "usage": {"prompt_tokens": 0, "total_tokens": 0},
            },
        )

    def _chat(self, payload: dict) -> None:
        messages = payload.get("messages")
        if not isinstance(messages, list):
            self._reply(400, {"error": {"message": "messages is required"}})
            return
        context = _context_from(messages)
        quote = " ".join(context.split())[:400]
        answer = (
            "This answer comes from the V6-50 pre-flight's stand-in provider. "
            "The retrieved context it was given was: " + (quote or "(none)")
        )
        self._reply(
            200,
            {
                "id": "chatcmpl-preflight",
                "object": "chat.completion",
                "created": 0,
                "model": payload.get("model") or "preflight-chat",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": answer},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            },
        )


def serve(port: int) -> tuple[ThreadingHTTPServer, threading.Thread]:
    """Start the server on loopback and return it with its thread."""
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8181)
    args = parser.parse_args()
    server, _ = serve(args.port)
    print(f"stand-in provider on http://127.0.0.1:{args.port}/v1", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
