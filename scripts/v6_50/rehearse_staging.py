"""V6-50 — the end-to-end staging rehearsal runner.

The plan's task is:

    V6-50 · End-to-end staging rehearsal — `L`, depends: V6-3G/V6-4G. Exercise
    anonymous marketing, registration/login, tenant creation, website/setup,
    content ingest, chat answer/citations, widget or hosted page, admin
    settings, privacy export/erasure, retention preview, worker restart/retry,
    alerting, restore and rollback. Verify billing/platform remain unavailable
    if Track A. **Done when:** a clean staging run has signed expected
    results, no critical/open-high defect, and no customer data or live card
    is used.

This script is the instrument for that run. It drives a **staging** deployment
through the list and writes one evidence document, so a rehearsal is a record
rather than a recollection. It exists before the staging environment does:
the operator runs it the day the environment exists, and the report is what
the go/no-go record (V6-52) points at.

Three rules shape the whole script.

**It never runs against production by accident.** The run refuses unless
``V6_50_CONFIRM`` is literally ``staging``. The confirmation is the operator's
statement that the environment is a staging one; the script records it as the
source of that statement rather than pretending it verified the environment.

**It writes no customer data and touches no card.** The account it creates
carries a reserved-domain address (``.test``/``.example``) and a company name
prefixed ``Rehearsal``. It never sends a card field, and it never calls a
Stripe route while billing is off. When the billing surface answers *enabled*,
the run reports a failure and stops before any checkout call — a Track A
rehearsal that finds billing switched on has found a launch blocker, not a
rehearsal to complete.

**A step that could not run is blocked, not passed.** Every step has a status:
``pass``, ``fail``, ``warn``, ``blocked`` or ``attested``. A step whose
prerequisite failed is ``blocked``; a step the machine cannot observe (a worker
restart, a restore, a rollback) is ``attested`` — the operator's own record is
attached and it is labelled as attestation, never as a machine-verified pass.
The overall verdict is ``pass`` only when no step failed and none was blocked.

The script needs no provider, no Stripe and no database of its own: it is an
HTTP client against a deployment that already runs. Standard library only.

Usage::

    V6_50_CONFIRM=staging \\
    V6_50_API_URL=https://staging.example.com \\
    V6_50_BASE_URL=https://staging.example.com \\
    V6_50_OPS_TOKEN="$(cat ops-token)" \\
    V6_50_OPERATOR_EVIDENCE=operator-evidence.json \\
      uv run python scripts/v6_50/rehearse_staging.py

Exit codes: 0 every step passed (or was attested with a passing record), 1 a
step failed or a step was blocked, 2 the run was refused before it started.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = "scripts/v6_50/rehearse_staging.py"
EVIDENCE_DIR = ROOT / "scripts" / "v6_50" / "evidence"

#: The literal the operator must set to confirm the target is a staging one.
CONFIRM_VALUE = "staging"

#: The rehearsal's own status vocabulary.
PASS = "pass"
FAIL = "fail"
WARN = "warn"
BLOCKED = "blocked"
ATTESTED = "attested"
#: Not exercised in this run at all. Only a pre-flight produces it, and it is
#: never a substitute for an operator's attestation.
DEFERRED = "deferred"

#: The steps an operator must observe by hand and record in the evidence file.
OPERATOR_STEP_IDS = (
    "worker-restart-retry",
    "alerting-injection",
    "restore",
    "rollback",
)

#: The reserved top-level domains a rehearsal address may use. A real domain
#: is refused, so the run cannot deliver a message to a customer.
RESERVED_DOMAIN_SUFFIXES = (".test", ".example")

#: What the public config endpoint may expose. Anything else in the payload is
#: a leak, not a rehearsal result. These are the **response** keys of
#: `PublicConfig` — the operator's setting behind them is
#: `public_status_message` and `support_contact_email`.
PUBLIC_CONFIG_KEYS = frozenset({"status_message", "support_email"})

#: A representative sample of the platform-console routes. Track A keeps the
#: console off, so every one of them answers 404.
PLATFORM_PROBE_PATHS = (
    "/api/platform/session",
    "/api/platform/overview",
    "/api/platform/companies",
    "/api/platform/plans",
    "/api/platform/settings",
    "/api/platform/audit",
)


class RehearsalRefusal(Exception):
    """The run was refused before it started. Exit code 2."""


@dataclass
class Response:
    """One HTTP answer, kept whole so a step can report what it saw."""

    status: int
    headers: dict[str, str]
    body: str

    @property
    def json(self) -> Any:
        """The body parsed as JSON, or ``None`` when it is not JSON."""
        try:
            return json.loads(self.body)
        except (TypeError, ValueError):
            return None

    def header(self, name: str) -> str:
        for key, value in self.headers.items():
            if key.lower() == name.lower():
                return value
        return ""


@dataclass
class StepResult:
    """One step's outcome, as the report records it."""

    id: str
    title: str
    expected: str
    status: str
    observed: str
    detail: str = ""


@dataclass
class Config:
    """Everything the run needs, resolved from the environment once."""

    api_url: str
    base_url: str | None
    ops_token: str | None
    track: str
    email_domain: str
    site_url: str | None
    password: str
    company_name: str
    operator_evidence_path: str | None
    question: str = "What does this website say about its main service?"
    #: A pre-flight runs the machine steps on disposable infrastructure. It is
    #: not a staging rehearsal and it produces no operator attestation.
    preflight: bool = False
    #: How long the chat step waits for the crawl to land content.
    content_timeout: float = 90.0


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def require_staging_confirmation(value: str | None) -> str:
    """Refuse unless the operator confirmed the target is a staging one."""
    if value != CONFIRM_VALUE:
        raise RehearsalRefusal(
            f"refusing to run: V6_50_CONFIRM must be {CONFIRM_VALUE!r} (got "
            f"{value!r}). This script creates a tenant and enqueues work on the "
            "target; it must never be pointed at production by accident."
        )
    return value


def require_reserved_email_domain(domain: str) -> str:
    """Refuse an address on a real domain: a rehearsal must not reach a inbox."""
    lowered = domain.strip().lower()
    if not lowered or not any(
        lowered.endswith(suffix) for suffix in RESERVED_DOMAIN_SUFFIXES
    ):
        raise RehearsalRefusal(
            f"refusing to run: the rehearsal email domain {domain!r} is not a "
            "reserved domain (.test or .example). The run must not be able to "
            "reach a real inbox or a customer's mail domain."
        )
    return lowered


def load_operator_evidence(path: str | None) -> dict[str, Any]:
    """Read the operator's own record of the steps a machine cannot observe."""
    if not path:
        return {}
    file = Path(path)
    if not file.is_absolute():
        file = ROOT / file
    if not file.exists():
        raise RehearsalRefusal(f"the operator evidence file {file} does not exist")
    try:
        payload = json.loads(file.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise RehearsalRefusal(f"the operator evidence file {file} is not JSON: {exc}")
    if not isinstance(payload, dict):
        raise RehearsalRefusal(
            f"the operator evidence file {file} must hold a JSON object"
        )
    return payload


class Client:
    """A small JSON-over-HTTP client with no dependency and no global state."""

    def __init__(self, base_url: str, *, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Response:
        """Make one request. An HTTP error status is a response, not an exception."""
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        data = None
        request = urllib.request.Request(url, method=method.upper())
        request.add_header("Accept", "application/json")
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            request.data = data
            request.add_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(
                request, timeout=timeout or self.timeout
            ) as response:
                return Response(
                    response.status,
                    dict(response.headers),
                    response.read().decode("utf-8", "replace"),
                )
        except urllib.error.HTTPError as exc:
            return Response(
                exc.code,
                dict(exc.headers or {}),
                exc.read().decode("utf-8", "replace"),
            )


@dataclass
class Rehearsal:
    """The run: its configuration, its client and the state the steps share."""

    config: Config
    client: Client
    results: list[StepResult] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    #: How a client is built for a second origin (the SPA). A test replaces
    #: it so no step can reach the network by accident.
    client_factory: Callable[[str], Any] = Client

    # -- helpers used by the steps -----------------------------------------

    def client_for(self, base_url: str) -> Any:
        """A client for another origin — the SPA, which is not the API."""
        return self.client_factory(base_url)

    def auth(self) -> dict[str, str]:
        """The bearer header, once a step has signed in."""
        token = self.state.get("token")
        return {"Authorization": f"Bearer {token}"} if token else {}

    def blocked(self, step_id: str, title: str, expected: str, why: str) -> StepResult:
        """Record a step that could not run, with the reason it could not."""
        return StepResult(
            id=step_id,
            title=title,
            expected=expected,
            status=BLOCKED,
            observed="not run",
            detail=why,
        )

    def record(self, result: StepResult) -> StepResult:
        self.results.append(result)
        return result

    def finish(self) -> StepResult:
        """The closing step: the verdict, computed from the recorded statuses."""
        failed = [r for r in self.results if r.status == FAIL]
        blocked = [r for r in self.results if r.status == BLOCKED]
        warned = [r for r in self.results if r.status == WARN]
        if failed:
            status = FAIL
            observed = f"{len(failed)} failed, {len(blocked)} blocked, {len(warned)} warned"
        elif blocked:
            status = BLOCKED
            observed = f"0 failed, {len(blocked)} blocked, {len(warned)} warned"
        else:
            status = PASS
            observed = f"0 failed, 0 blocked, {len(warned)} warned"
        detail = ""
        if failed:
            detail = "failed: " + ", ".join(r.id for r in failed)
        elif blocked:
            detail = "blocked: " + ", ".join(r.id for r in blocked)
        return StepResult(
            id="verdict",
            title="Rehearsal verdict",
            expected="no failed step and no blocked step",
            status=status,
            observed=observed,
            detail=detail,
        )


# ---------------------------------------------------------------------------
# The machine steps
# ---------------------------------------------------------------------------

#: A step returns (status, observed, detail).
StepFn = Callable[[Rehearsal], tuple[str, str, str]]


def _truncate(text: str, limit: int = 300) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "..."


def step_environment_identity(r: Rehearsal) -> tuple[str, str, str]:
    """The API answers the product's own public endpoint, anonymously."""
    response = r.client.request("GET", "/api/public/config")
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    payload = response.json
    if not isinstance(payload, dict):
        return FAIL, "the payload is not a JSON object", _truncate(response.body)
    unexpected = sorted(set(payload) - PUBLIC_CONFIG_KEYS)
    if unexpected:
        return (
            FAIL,
            f"the payload carries {unexpected}",
            "the public config endpoint must expose only the display keys",
        )
    return PASS, f"200, keys={sorted(payload)}", ""


def step_health_live(r: Rehearsal) -> tuple[str, str, str]:
    """Liveness answers without touching a dependency."""
    response = r.client.request("GET", "/health/live")
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    payload = response.json or {}
    if payload.get("status") != "alive":
        return FAIL, f"status={payload.get('status')!r}", _truncate(response.body)
    return PASS, '200 {"status": "alive"}', ""


def step_health_ready(r: Rehearsal) -> tuple[str, str, str]:
    """Readiness requires the database and reports Redis without failing on it."""
    response = r.client.request("GET", "/health/ready")
    if response.status != 200:
        return (
            FAIL,
            f"HTTP {response.status}",
            "readiness answered non-200; the database may be unreachable",
        )
    payload = response.json or {}
    if not payload.get("db"):
        return FAIL, "the database is not ready", _truncate(response.body)
    redis_state = payload.get("redis")
    if redis_state is False:
        return (
            WARN,
            "the database is ready, Redis is not",
            "the API degrades rather than stops when Redis is down; the alert "
            "path is the operator's job",
        )
    return PASS, f"200, db=true, redis={redis_state}", ""


def step_health_contract(r: Rehearsal) -> tuple[str, str, str]:
    """`/health` keeps the contract the existing gates depend on."""
    response = r.client.request("GET", "/health")
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    payload = response.json or {}
    missing = [key for key in ("status", "db", "redis", "rate_limiter") if key not in payload]
    if missing:
        return FAIL, f"missing {missing}", _truncate(response.body)
    return PASS, f"200, status={payload.get('status')!r}", ""


def step_public_config(r: Rehearsal) -> tuple[str, str, str]:
    """The anonymous public config exposes only the display keys."""
    response = r.client.request("GET", "/api/public/config")
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    payload = response.json
    if not isinstance(payload, dict):
        return FAIL, "the payload is not a JSON object", _truncate(response.body)
    unexpected = sorted(set(payload) - PUBLIC_CONFIG_KEYS)
    if unexpected:
        return FAIL, f"the payload carries {unexpected}", ""
    return PASS, f"200, keys={sorted(payload)}", ""


def step_public_shell(r: Rehearsal) -> tuple[str, str, str]:
    """The marketing shell answers anonymously.

    The request asks for HTML. A client that asks for JSON gets a 404 from a
    static server's history fallback — the fallback only rewrites for a client
    that wants HTML — so the acceptance header is part of the step, not a
    detail.
    """
    if not r.config.base_url:
        return BLOCKED, "no SPA origin was given", "set V6_50_BASE_URL"
    client = r.client_for(r.config.base_url)
    response = client.request(
        "GET", "/", headers={"Accept": "text/html,application/xhtml+xml"}
    )
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    if "<html" not in response.body.lower():
        return FAIL, "the answer is not HTML", _truncate(response.body)
    return PASS, "200, an HTML document", ""


def step_register(r: Rehearsal) -> tuple[str, str, str]:
    """A visitor registers a company of their own."""
    suffix = secrets.token_hex(4)
    company_name = r.config.company_name
    email = f"rehearsal-{suffix}@{r.config.email_domain}"
    r.state["company_name"] = company_name
    r.state["email"] = email
    response = r.client.request(
        "POST",
        "/api/register",
        body={
            "company_name": company_name,
            "first_name": "Rehearsal",
            "last_name": "Runner",
            "email": email,
            "password": r.config.password,
        },
    )
    if response.status == 429:
        return (
            WARN,
            "HTTP 429",
            "the environment's rate limit answered; the journey was not "
            "exercised. Re-run later from the same address.",
        )
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    return PASS, "200, the company exists", f"account: {email}"


def step_login(r: Rehearsal) -> tuple[str, str, str]:
    """The new account signs in."""
    email = r.state.get("email")
    if not email:
        return BLOCKED, "no account", "the registration step did not run"
    response = r.client.request(
        "POST",
        "/api/token",
        body={"email": email, "password": r.config.password},
    )
    if response.status == 429:
        return WARN, "HTTP 429", "the environment's rate limit answered"
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    payload = response.json or {}
    token = payload.get("access_token")
    if not token:
        return FAIL, "the answer carries no access_token", _truncate(response.body)
    # The token stays in memory and never reaches the evidence file.
    r.state["token"] = token
    return PASS, "200, a bearer token was issued", ""


def step_tenant_current(r: Rehearsal) -> tuple[str, str, str]:
    """The console sees the tenant it just created."""
    if not r.state.get("token"):
        return BLOCKED, "not signed in", "the sign-in step did not run"
    response = r.client.request("GET", "/api/companies/current", headers=r.auth())
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    payload = response.json or {}
    name = payload.get("name")
    if name != r.state.get("company_name"):
        return FAIL, f"the company reads {name!r}", _truncate(response.body)
    return PASS, f"200, the tenant is {name!r}", ""


def step_website_create(r: Rehearsal) -> tuple[str, str, str]:
    """A website is set up for the tenant."""
    if not r.state.get("token"):
        return BLOCKED, "not signed in", "the sign-in step did not run"
    url = r.config.site_url or "https://rehearsal.example.test"
    response = r.client.request(
        "POST",
        "/api/websites/",
        headers=r.auth(),
        body={
            "name": f"Rehearsal Site {secrets.token_hex(3)}",
            "url": url,
            "description": "V6-50 staging rehearsal site",
            "site_map_url": "",
            "status": "active",
        },
    )
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    payload = response.json or {}
    website_id = payload.get("id")
    if not website_id:
        return FAIL, "the answer carries no id", _truncate(response.body)
    r.state["website_id"] = website_id
    return PASS, "200, the website exists", f"website: {website_id} ({url})"


def step_website_page_add(r: Rehearsal) -> tuple[str, str, str]:
    """The website gets a page to crawl.

    A website without a registered page has nothing to crawl: the ingest walks
    the website's *pages*, so the site setup has to register one before the
    crawl can produce a document.
    """
    website_id = r.state.get("website_id")
    if not website_id:
        return BLOCKED, "no website", "the website step did not run"
    url = r.config.site_url or "https://rehearsal.example.test"
    response = r.client.request(
        "POST",
        f"/api/websites/{website_id}/pages",
        headers=r.auth(),
        body={"url": url, "name": "Rehearsal page", "description": ""},
    )
    if response.status == 400:
        return (
            FAIL,
            "HTTP 400",
            "the page was refused; a page with that URL already exists, or the "
            "body was not accepted",
        )
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    return PASS, "200, the page is registered", f"page: {url}"


def step_settings_roundtrip(r: Rehearsal) -> tuple[str, str, str]:
    """An admin setting is written and read back."""
    if not r.state.get("token"):
        return BLOCKED, "not signed in", "the sign-in step did not run"
    assistant_name = f"Rehearsal Assistant {secrets.token_hex(2)}"
    written = r.client.request(
        "PUT",
        "/api/settings/",
        headers=r.auth(),
        body=[{"key": "assistant_name", "value": assistant_name}],
    )
    if written.status != 200:
        return FAIL, f"HTTP {written.status}", _truncate(written.body)
    read = r.client.request("GET", "/api/settings/", headers=r.auth())
    if read.status != 200:
        return FAIL, f"HTTP {read.status}", _truncate(read.body)
    payload = read.json
    values = payload.get("settings", payload) if isinstance(payload, dict) else payload
    found = any(
        isinstance(item, dict)
        and item.get("key") == "assistant_name"
        and item.get("value") == assistant_name
        for item in (values or [])
    )
    if not found:
        return FAIL, "the setting did not read back", _truncate(read.body)
    r.state["assistant_name"] = assistant_name
    return PASS, "200, the setting read back", ""


def step_ingest_accepted(r: Rehearsal) -> tuple[str, str, str]:
    """A crawl is accepted and enqueued."""
    website_id = r.state.get("website_id")
    if not website_id:
        return BLOCKED, "no website", "the website step did not run"
    response = r.client.request(
        "POST", f"/api/ingest?website_id={website_id}", headers=r.auth()
    )
    if response.status == 409:
        return (
            WARN,
            "HTTP 409",
            "an ingest was already running for this website; the claim held, "
            "so the request was refused rather than duplicated",
        )
    if response.status == 429:
        return WARN, "HTTP 429", "the environment's rate limit answered"
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    payload = response.json or {}
    if payload.get("status") != "ok":
        return FAIL, f"status={payload.get('status')!r}", _truncate(response.body)
    return PASS, "200, the crawl was enqueued", ""


def step_chat_answer(r: Rehearsal) -> tuple[str, str, str]:
    """A visitor asks a question and gets an answer with its citations.

    The question is only worth asking once the crawl has landed: without
    content there is nothing to retrieve, and an answer without a citation
    would prove nothing. So the step waits for the website to have at least
    one page, up to ``V6_50_CONTENT_TIMEOUT`` seconds, and says how long it
    waited.
    """
    website_id = r.state.get("website_id")
    if not website_id:
        return BLOCKED, "no website", "the website step did not run"
    documents, waited = _wait_for_content(r, website_id)
    session_id = r.state.get("session_id")
    if not session_id:
        return BLOCKED, "no session", "the session-token step did not run"
    headers = {}
    if r.state.get("session_token"):
        headers["X-Session-Token"] = r.state["session_token"]
    response = r.client.request(
        "POST",
        "/api/chat",
        headers=headers,
        body={
            "website_id": website_id,
            "question": r.config.question,
            "session_id": session_id,
        },
    )
    if response.status == 429:
        return WARN, "HTTP 429", "the environment's rate limit answered"
    if response.status != 200:
        return (
            FAIL,
            f"HTTP {response.status}",
            "the chat path did not answer; on staging this is a defect unless "
            "the provider is deliberately absent",
        )
    payload = response.json or {}
    answer = payload.get("answer")
    sources = payload.get("sources")
    if not isinstance(answer, str) or not answer.strip():
        return FAIL, "the answer is empty", _truncate(response.body)
    if not isinstance(sources, list):
        return FAIL, "the answer carries no sources list", _truncate(response.body)
    landing = (
        f"{documents} document(s) after {waited:.0f}s" if documents else "no document landed"
    )
    if not sources:
        return (
            WARN,
            f"the answer came back without a citation ({landing})",
            "the retrieval path was not exercised; the operator record must "
            "cover it",
        )
    return PASS, f"200, an answer with {len(sources)} citation(s) ({landing})", ""


def _wait_for_content(r: Rehearsal, website_id: str) -> tuple[int, float]:
    """Wait for the crawl to land a document; return (documents, seconds).

    The ingest is a background job: the API accepts it and the worker crawls.
    A rehearsal that asked its question before the crawl landed would measure
    nothing, so this waits for the **document** the crawl produces — and
    reports how long it waited, because a crawl that takes longer than the
    wait is itself a finding.
    """
    started = time.monotonic()
    deadline = started + r.config.content_timeout
    documents = 0
    while time.monotonic() < deadline:
        response = r.client.request(
            "GET", f"/api/documents/?website_id={website_id}", headers=r.auth()
        )
        if response.status == 200:
            payload = response.json or {}
            documents = int(payload.get("total") or 0)
            if documents:
                return documents, time.monotonic() - started
        time.sleep(2.0)
    return documents, time.monotonic() - started


def step_widget_asset(r: Rehearsal) -> tuple[str, str, str]:
    """The widget's own script is served."""
    response = r.client.request("GET", "/widget.js")
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    content_type = response.header("Content-Type")
    if "javascript" not in content_type.lower():
        return FAIL, f"content-type={content_type!r}", ""
    if "ChatWidgetConfig" not in response.body:
        return FAIL, "the script carries no ChatWidgetConfig", ""
    return PASS, f"200, {len(response.body)} bytes of JavaScript", ""


def step_widget_config(r: Rehearsal) -> tuple[str, str, str]:
    """The widget's public config answers for the rehearsal's website."""
    website_id = r.state.get("website_id")
    if not website_id:
        return BLOCKED, "no website", "the website step did not run"
    response = r.client.request("GET", f"/api/widget-config?website_id={website_id}")
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    payload = response.json
    if not isinstance(payload, dict):
        return FAIL, "the payload is not a JSON object", _truncate(response.body)
    assistant_name = r.state.get("assistant_name")
    if assistant_name and payload.get("assistant_name") != assistant_name:
        return (
            FAIL,
            f"assistant_name={payload.get('assistant_name')!r}",
            "the widget did not read the setting the admin step wrote",
        )
    return PASS, f"200, keys={sorted(payload)}", ""


def step_session_token(r: Rehearsal) -> tuple[str, str, str]:
    """A widget session mints its session token.

    The token is minted **before** the first message of the session, the way
    the widget does it: a session that already holds data cannot be claimed
    afterwards, and the route refuses that with 403.
    """
    website_id = r.state.get("website_id")
    if not website_id:
        return BLOCKED, "no website", "the website step did not run"
    session_id = r.state.get("session_id") or f"v6-50-{secrets.token_hex(6)}"
    r.state["session_id"] = session_id
    response = r.client.request(
        "POST",
        "/api/session-token",
        body={"website_id": website_id, "session_id": session_id},
    )
    if response.status != 200:
        return (
            FAIL,
            f"HTTP {response.status}",
            "the widget's session token could not be minted; the detail says "
            "why",
        )
    payload = response.json or {}
    token = payload.get("token")
    if not token:
        return FAIL, "the answer carries no token", _truncate(response.body)
    # The token stays in memory and never reaches the evidence file.
    r.state["session_token"] = token
    return PASS, "200, a session token was minted", ""


def step_privacy_export(r: Rehearsal) -> tuple[str, str, str]:
    """The tenant can export everything the rehearsal created."""
    website_id = r.state.get("website_id")
    if not website_id:
        return BLOCKED, "no website", "the website step did not run"
    response = r.client.request(
        "GET", f"/api/privacy/export?website_id={website_id}", headers=r.auth()
    )
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    payload = response.json
    if not isinstance(payload, dict):
        return FAIL, "the payload is not a JSON object", _truncate(response.body)
    if "generated_at" not in payload:
        return FAIL, "the export carries no generated_at", _truncate(response.body)
    return PASS, f"200, keys={sorted(payload)}", ""


def step_retention_preview(r: Rehearsal) -> tuple[str, str, str]:
    """A retention preview reports what a policy would delete and deletes nothing."""
    if not r.state.get("token"):
        return BLOCKED, "not signed in", "the sign-in step did not run"
    response = r.client.request(
        "POST",
        "/api/privacy/retention",
        headers=r.auth(),
        body={"retention_days": 30, "dry_run": True},
    )
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    payload = response.json or {}
    if payload.get("dry_run") is not True:
        return FAIL, "the preview did not report dry_run", _truncate(response.body)
    return PASS, f"200, {payload.get('total', 0)} row(s) would be deleted", ""


def step_privacy_erasure(r: Rehearsal) -> tuple[str, str, str]:
    """A conversation is erased."""
    website_id = r.state.get("website_id")
    session_id = r.state.get("session_id")
    if not website_id or not session_id:
        return BLOCKED, "no website session", "an earlier step did not run"
    response = r.client.request(
        "DELETE",
        f"/api/privacy/conversations/{session_id}?website_id={website_id}",
        headers=r.auth(),
    )
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    payload = response.json or {}
    return PASS, f"200, deleted={payload.get('deleted')}", ""


def step_ops_status(r: Rehearsal) -> tuple[str, str, str]:
    """The operator route stays closed without its token and answers with it.

    The route's own contract: it answers **404** only when the deployment has
    no `OPS_STATUS_TOKEN` configured at all; with a token configured, a missing
    or wrong header is **401** and the correct one is **200**. The 404 case is
    a configuration fact that cannot be observed from outside while a token is
    configured, so it is recorded rather than asserted.
    """
    anonymous = r.client.request("GET", "/api/ops/status")
    if anonymous.status not in {401, 404}:
        return (
            FAIL,
            f"without a token the route answered HTTP {anonymous.status}",
            "the operator view must not be readable without OPS_STATUS_TOKEN",
        )
    if not r.config.ops_token:
        return (
            BLOCKED,
            f"the route answers HTTP {anonymous.status} without a token",
            "set V6_50_OPS_TOKEN to read the operator snapshot",
        )
    wrong = r.client.request(
        "GET", "/api/ops/status", headers={"X-Ops-Token": "not-the-token"}
    )
    if wrong.status != 401:
        return (
            FAIL,
            f"with a wrong token the route answered HTTP {wrong.status}",
            "a wrong operator token must be refused",
        )
    response = r.client.request(
        "GET", "/api/ops/status", headers={"X-Ops-Token": r.config.ops_token}
    )
    if response.status != 200:
        return FAIL, f"HTTP {response.status}", _truncate(response.body)
    payload = response.json
    if not isinstance(payload, dict):
        return FAIL, "the payload is not a JSON object", _truncate(response.body)
    if "alerts" not in payload:
        return FAIL, "the payload carries no alerts", _truncate(response.body)
    if response.header("Cache-Control") != "no-store":
        return (
            FAIL,
            f"cache-control={response.header('Cache-Control')!r}",
            "the operator snapshot must never be cached by a proxy or a browser",
        )
    alerts = payload.get("alerts") or []
    codes = [alert.get("code") for alert in alerts if isinstance(alert, dict)]
    return PASS, f"200, alerts={codes}", ""


def step_billing_off(r: Rehearsal) -> tuple[str, str, str]:
    """Track A keeps billing off — and the rehearsal never starts a checkout."""
    if not r.state.get("token"):
        return BLOCKED, "not signed in", "the sign-in step did not run"
    status = r.client.request("GET", "/api/billing/status", headers=r.auth())
    if status.status != 200:
        return FAIL, f"HTTP {status.status}", _truncate(status.body)
    payload = status.json or {}
    if payload.get("enabled"):
        return (
            FAIL,
            "the billing surface reports enabled",
            "this is a Track A rehearsal: billing must be switched off. The "
            "run stopped here and made no billing call that could reach Stripe.",
        )
    subscription = r.client.request(
        "GET", "/api/billing/subscription", headers=r.auth()
    )
    if subscription.status != 404:
        return (
            FAIL,
            f"the subscription route answered HTTP {subscription.status}",
            "every billing route but the status one must be 404 while billing "
            "is off",
        )
    checkout = r.client.request(
        "POST",
        "/api/billing/checkout",
        headers=r.auth(),
        body={"plan_code": "rehearsal"},
    )
    if checkout.status != 404:
        return (
            FAIL,
            f"the checkout route answered HTTP {checkout.status}",
            "the checkout route must be 404 while billing is off",
        )
    return PASS, "200, billing is off and every other route is 404", ""


def step_platform_off(r: Rehearsal) -> tuple[str, str, str]:
    """Track A keeps the platform console closed."""
    answers = {}
    for path in PLATFORM_PROBE_PATHS:
        response = r.client.request("GET", path)
        answers[path] = response.status
        if response.status != 404:
            return (
                FAIL,
                f"{path} answered HTTP {response.status}",
                "the platform console must answer 404 while it is off",
            )
    return PASS, f"all {len(PLATFORM_PROBE_PATHS)} routes answered 404", ""


@dataclass
class Step:
    """One entry of the checklist the rehearsal drives."""

    id: str
    title: str
    expected: str
    kind: str
    run: StepFn | None = None


#: The checklist, in the order the rehearsal runs it. The order matters: the
#: chat step produces the session the privacy steps erase.
STEPS: tuple[Step, ...] = (
    Step(
        "environment-identity",
        "The API answers the product's own public endpoint",
        "GET /api/public/config answers 200 with only the display keys",
        "machine",
        step_environment_identity,
    ),
    Step(
        "health-live",
        "Liveness",
        "GET /health/live answers 200 {\"status\": \"alive\"} without a dependency",
        "machine",
        step_health_live,
    ),
    Step(
        "health-ready",
        "Readiness",
        "GET /health/ready answers 200 and the database is ready",
        "machine",
        step_health_ready,
    ),
    Step(
        "health-contract",
        "The original health contract",
        "GET /health answers 200 with status, db, redis and rate_limiter",
        "machine",
        step_health_contract,
    ),
    Step(
        "public-config",
        "The anonymous public configuration",
        "GET /api/public/config carries no key outside the display allowlist",
        "machine",
        step_public_config,
    ),
    Step(
        "public-shell",
        "The anonymous marketing shell",
        "GET / answers 200 with an HTML document",
        "machine",
        step_public_shell,
    ),
    Step(
        "register",
        "Registration",
        "POST /api/register creates the tenant and answers 200",
        "machine",
        step_register,
    ),
    Step(
        "login",
        "Sign-in",
        "POST /api/token issues a bearer token",
        "machine",
        step_login,
    ),
    Step(
        "tenant-current",
        "The tenant the console sees",
        "GET /api/companies/current reads the rehearsal's own company",
        "machine",
        step_tenant_current,
    ),
    Step(
        "website-create",
        "Website setup",
        "POST /api/websites/ creates the website and answers its id",
        "machine",
        step_website_create,
    ),
    Step(
        "website-page-add",
        "The page the crawl will fetch",
        "POST /api/websites/{website_id}/pages registers the page to crawl",
        "machine",
        step_website_page_add,
    ),
    Step(
        "settings-roundtrip",
        "Admin settings",
        "PUT /api/settings/ writes and GET /api/settings/ reads back",
        "machine",
        step_settings_roundtrip,
    ),
    Step(
        "ingest-accepted",
        "Content ingest",
        "POST /api/ingest accepts the crawl and enqueues it",
        "machine",
        step_ingest_accepted,
    ),
    Step(
        "session-token",
        "The widget session token",
        "POST /api/session-token mints a token for the rehearsal's session, "
        "before its first message",
        "machine",
        step_session_token,
    ),
    Step(
        "chat-answer",
        "Chat answer and citations",
        "POST /api/chat answers with a non-empty answer and a sources list",
        "machine",
        step_chat_answer,
    ),
    Step(
        "widget-asset",
        "The widget's script",
        "GET /widget.js answers 200 as JavaScript carrying ChatWidgetConfig",
        "machine",
        step_widget_asset,
    ),
    Step(
        "widget-config",
        "The widget's public configuration",
        "GET /api/widget-config answers 200 with the tenant's assistant name",
        "machine",
        step_widget_config,
    ),
    Step(
        "privacy-export",
        "Privacy export",
        "GET /api/privacy/export answers 200 with the website's records",
        "machine",
        step_privacy_export,
    ),
    Step(
        "retention-preview",
        "Retention preview",
        "POST /api/privacy/retention with dry_run reports and deletes nothing",
        "machine",
        step_retention_preview,
    ),
    Step(
        "privacy-erasure",
        "Privacy erasure",
        "DELETE /api/privacy/conversations/{session_id} erases the session",
        "machine",
        step_privacy_erasure,
    ),
    Step(
        "ops-status",
        "The operator view",
        "GET /api/ops/status is 401 without its token, 401 with a wrong one and "
        "200 with the right one",
        "machine",
        step_ops_status,
    ),
    Step(
        "billing-off",
        "Billing stays unavailable",
        "the billing status reports disabled and every other route is 404",
        "machine",
        step_billing_off,
    ),
    Step(
        "platform-off",
        "The platform console stays unavailable",
        "every /api/platform route answers 404",
        "machine",
        step_platform_off,
    ),
    Step(
        "worker-restart-retry",
        "Worker restart and retry",
        "a restarted worker claims the queued work, retries a failed job and "
        "its heartbeat returns",
        "operator",
    ),
    Step(
        "alerting-injection",
        "Alerting under a fault",
        "an injected dependency failure raises the intended alert in the "
        "operator snapshot and clears when the dependency returns",
        "operator",
    ),
    Step(
        "restore",
        "Restore into isolated staging",
        "a restore recovers the approved recovery point, the integrity checks "
        "match and the restored application answers",
        "operator",
    ),
    Step(
        "rollback",
        "Rollback to the previous artifact",
        "the previous artifact serves the expanded schema, reads the data the "
        "current release wrote and loses no row",
        "operator",
    ),
)


def operator_step_result(
    step: Step, evidence: dict[str, Any], *, preflight: bool = False
) -> StepResult:
    """Fold the operator's own record of a step into the report.

    A missing record is **blocked**, never a pass: the rehearsal asked for a
    worker restart, an alert, a restore or a rollback, and nobody has said it
    happened. A record that says it failed is a failure.

    In a **pre-flight** the four steps are not exercised at all, so they are
    *deferred* — a pre-flight never produces an attestation, and a deferred
    step is not a pass.
    """
    if preflight:
        return StepResult(
            id=step.id,
            title=step.title,
            expected=step.expected,
            status=DEFERRED,
            observed="not exercised",
            detail=(
                "a pre-flight runs the machine steps only; this step needs the "
                "operator's own record on the staging run"
            ),
        )
    operator = str(evidence.get("operator") or "").strip()
    entries = evidence.get("steps")
    entry: Any = None
    if isinstance(entries, dict):
        entry = entries.get(step.id)
    elif isinstance(entries, list):
        for item in entries:
            if isinstance(item, dict) and item.get("id") == step.id:
                entry = item
                break
    if not isinstance(entry, dict):
        return StepResult(
            id=step.id,
            title=step.title,
            expected=step.expected,
            status=BLOCKED,
            observed="not attested",
            detail=(
                "the operator record has no entry for this step; fill it in "
                "the evidence file and run again"
            ),
        )
    if not operator:
        return StepResult(
            id=step.id,
            title=step.title,
            expected=step.expected,
            status=BLOCKED,
            observed="not attested",
            detail="the operator evidence file names no operator",
        )
    recorded = str(entry.get("status") or "").strip().lower()
    observed = str(entry.get("observed") or "").strip()
    if recorded not in {"pass", "fail"}:
        return StepResult(
            id=step.id,
            title=step.title,
            expected=step.expected,
            status=BLOCKED,
            observed=f"status={recorded!r}",
            detail="the operator record must say pass or fail",
        )
    if not observed:
        return StepResult(
            id=step.id,
            title=step.title,
            expected=step.expected,
            status=BLOCKED,
            observed=recorded,
            detail="the operator record states no observation",
        )
    if recorded == "fail":
        return StepResult(
            id=step.id,
            title=step.title,
            expected=step.expected,
            status=FAIL,
            observed=observed,
            detail=f"attested by {operator}",
        )
    reference = str(entry.get("evidence") or "").strip()
    detail = f"attested by {operator}"
    if reference:
        detail += f"; evidence: {reference}"
    return StepResult(
        id=step.id,
        title=step.title,
        expected=step.expected,
        status=ATTESTED,
        observed=observed,
        detail=detail,
    )


def build_report(r: Rehearsal, evidence: dict[str, Any]) -> dict[str, Any]:
    """The evidence document the go/no-go record points at."""
    results = list(r.results)
    verdict = results[-1] if results else None
    # The verdict is the summary of the run, not a step of it: it is kept in
    # the document, but the counts describe the checklist.
    checklist = [result for result in results if result.id != "verdict"]
    counts = {PASS: 0, FAIL: 0, WARN: 0, BLOCKED: 0, ATTESTED: 0, DEFERRED: 0}
    for result in checklist:
        counts[result.status] = counts.get(result.status, 0) + 1
    return {
        "schema": "v6-50-staging-rehearsal/1",
        "task": "V6-50",
        "run_at": now_iso(),
        "mode": "pre-flight" if r.config.preflight else "staging",
        "environment": {
            "api_url": r.config.api_url,
            "base_url": r.config.base_url,
            "track": r.config.track,
            "confirmation": "V6_50_CONFIRM=staging",
            "confirmed_by": "the operator, in the environment",
        },
        "rehearsal_identity": {
            "company_name": r.state.get("company_name"),
            "email_domain": r.config.email_domain,
            "website_id": r.state.get("website_id"),
            "assistant_name": r.state.get("assistant_name"),
        },
        "operator_evidence": {
            "operator": evidence.get("operator"),
            "run_at": evidence.get("run_at"),
            "environment": evidence.get("environment"),
        },
        "steps": [
            {
                "id": result.id,
                "title": result.title,
                "expected": result.expected,
                "status": result.status,
                "observed": result.observed,
                "detail": result.detail,
            }
            for result in results
        ],
        "summary": {
            "total": len(checklist),
            **counts,
            "verdict": verdict.status if verdict else BLOCKED,
        },
        "notes": list(r.notes),
    }


def render_markdown(report: dict[str, Any]) -> str:
    """The same evidence, readable by a person signing the record."""
    lines = [
        "# V6-50 staging rehearsal — evidence",
        "",
        "| | |",
        "|---|---|",
        f"| Task | {report['task']} |",
        f"| Mode | **{report.get('mode', 'staging')}** |",
        f"| Run at | {report['run_at']} |",
        f"| API | {report['environment']['api_url']} |",
        f"| SPA | {report['environment']['base_url'] or 'not given'} |",
        f"| Track | {report['environment']['track']} |",
        f"| Company | {report['rehearsal_identity'].get('company_name')} |",
        f"| Operator | {report['operator_evidence'].get('operator') or '—'} |",
        "",
        "| Step | Expected | Status | Observed |",
        "|---|---|---|---|",
    ]
    for step in report["steps"]:
        lines.append(
            f"| {step['id']} | {step['expected']} | **{step['status']}** | "
            f"{step['observed']} |"
        )
    summary = report["summary"]
    lines += [
        "",
        "## Summary",
        "",
        f"- verdict: **{summary['verdict']}**",
        f"- pass {summary.get('pass', 0)}, attested {summary.get('attested', 0)}, "
        f"warn {summary.get('warn', 0)}, blocked {summary.get('blocked', 0)}, "
        f"deferred {summary.get('deferred', 0)}, fail {summary.get('fail', 0)} "
        f"of {summary['total']} steps",
        "",
    ]
    if report.get("mode") == "pre-flight":
        lines += [
            "## This is a pre-flight, not staging evidence",
            "",
            "- It ran on disposable infrastructure with a stand-in provider. It",
            "  proves the checklist's expected results and the runner's report;",
            "  it proves nothing about a managed staging deployment.",
            "- A step marked *deferred* was not exercised here. The four",
            "  operator steps need a human's record on the staging run, and a",
            "  pre-flight never substitutes for it.",
            "- This document cannot close V6-50: the Done-when asks for a clean",
            "  **staging** run with signed expected results.",
            "",
        ]
    if report.get("notes"):
        lines += ["## Notes", ""]
        lines += [f"- {note}" for note in report["notes"]]
        lines += [""]
    lines += [
        "## What this document does not say",
        "",
        "- It is not a launch authorisation. V6-52 records the decision, and",
        "  V6-53 creates the tag.",
        "- A step marked *attested* is the operator's own record, not a",
        "  machine-verified observation.",
        "- The report carries no credential: the bearer token, the account",
        "  password and the operator token stay in the environment.",
        "",
    ]
    return "\n".join(lines)


def write_evidence(report: dict[str, Any], directory: Path, prefix: str) -> tuple[Path, Path]:
    """Write the evidence files and return their paths."""
    directory.mkdir(parents=True, exist_ok=True)
    json_path = directory / f"{prefix}.json"
    md_path = directory / f"{prefix}.md"
    json_path.write_text(
        json.dumps(report, indent=2, sort_keys=False) + "\n", encoding="utf-8"
    )
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, md_path


def build_config(preflight: bool = False) -> Config:
    """Resolve the configuration, refusing anything unsafe before any call."""
    confirm = require_staging_confirmation(os.getenv("V6_50_CONFIRM"))
    domain = require_reserved_email_domain(
        os.getenv("V6_50_EMAIL_DOMAIN", "rehearsal.example.test")
    )
    api_url = (os.getenv("V6_50_API_URL") or "").strip()
    if not api_url:
        raise RehearsalRefusal(
            "refusing to run: V6_50_API_URL is required — the origin of the "
            "staging API to rehearse"
        )
    if not api_url.startswith(("http://", "https://")):
        raise RehearsalRefusal(
            f"refusing to run: V6_50_API_URL must be an http(s) origin (got {api_url!r})"
        )
    track = (os.getenv("V6_50_TRACK") or "A").strip().upper()
    if track not in {"A", "B"}:
        raise RehearsalRefusal(
            f"refusing to run: V6_50_TRACK must be A or B (got {track!r})"
        )
    base_url = (os.getenv("V6_50_BASE_URL") or "").strip() or None
    password = os.getenv("V6_50_PASSWORD") or secrets.token_urlsafe(18)
    company_name = (
        os.getenv("V6_50_COMPANY_NAME")
        # The company name is unique in the product, so a second run in the
        # same second must not collide with the first.
        or f"Rehearsal {now_iso().replace(':', '-')} {secrets.token_hex(2)}"
    )
    evidence_path = (os.getenv("V6_50_OPERATOR_EVIDENCE") or "").strip() or None
    return Config(
        api_url=api_url.rstrip("/"),
        base_url=base_url.rstrip("/") if base_url else None,
        ops_token=(os.getenv("V6_50_OPS_TOKEN") or "").strip() or None,
        track=track,
        email_domain=domain,
        site_url=(os.getenv("V6_50_SITE_URL") or "").strip() or None,
        password=password,
        company_name=company_name,
        operator_evidence_path=evidence_path,
        preflight=preflight,
        content_timeout=float(os.getenv("V6_50_CONTENT_TIMEOUT", "90")),
    )


def run_rehearsal(config: Config, evidence: dict[str, Any]) -> Rehearsal:
    """Drive every checklist step and collect the results."""
    rehearsal = Rehearsal(config=config, client=Client(config.api_url))
    for step in STEPS:
        if step.kind == "operator":
            rehearsal.record(
                operator_step_result(step, evidence, preflight=config.preflight)
            )
            continue
        if step.run is None:
            continue
        try:
            status, observed, detail = step.run(rehearsal)
        except urllib.error.URLError as exc:
            status, observed, detail = (
                FAIL,
                f"the request failed: {type(exc).__name__}",
                str(exc),
            )
        except Exception as exc:  # noqa: BLE001 - a failed step is the report
            status, observed, detail = (
                FAIL,
                f"the step raised {type(exc).__name__}",
                str(exc),
            )
        rehearsal.record(
            StepResult(
                id=step.id,
                title=step.title,
                expected=step.expected,
                status=status,
                observed=observed,
                detail=detail,
            )
        )
    rehearsal.record(rehearsal.finish())
    return rehearsal


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--evidence-dir",
        default=str(EVIDENCE_DIR),
        help="where the evidence files are written (default: the script's own folder)",
    )
    parser.add_argument(
        "--evidence-prefix",
        default="staging-evidence",
        help="the file name prefix of the evidence (default: staging-evidence)",
    )
    parser.add_argument(
        "--pre-flight",
        action="store_true",
        help=(
            "run the machine steps only and mark the four operator steps as "
            "deferred; the report says it is not staging evidence"
        ),
    )
    parser.add_argument(
        "--print-report",
        action="store_true",
        help="print the evidence document to stdout",
    )
    args = parser.parse_args(argv)

    try:
        config = build_config(preflight=args.pre_flight)
        evidence = load_operator_evidence(config.operator_evidence_path)
    except RehearsalRefusal as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 2

    rehearsal = run_rehearsal(config, evidence)
    report = build_report(rehearsal, evidence)
    json_path, md_path = write_evidence(report, Path(args.evidence_dir), args.evidence_prefix)

    if args.print_report:
        print(json.dumps(report, indent=2))

    summary = report["summary"]
    print(
        f"V6-50 rehearsal ({report.get('mode', 'staging')}): {summary['verdict']} "
        f"(pass {summary.get('pass', 0)}, attested {summary.get('attested', 0)}, "
        f"warn {summary.get('warn', 0)}, blocked {summary.get('blocked', 0)}, "
        f"deferred {summary.get('deferred', 0)}, fail {summary.get('fail', 0)} "
        f"of {summary['total']})",
        flush=True,
    )
    for step in report["steps"]:
        if step["status"] in {FAIL, BLOCKED, WARN, DEFERRED}:
            print(f"  {step['status']:>7}  {step['id']}: {step['observed']}", flush=True)
    print(f"evidence: {json_path}", flush=True)
    print(f"evidence: {md_path}", flush=True)

    return 0 if summary["verdict"] == PASS else 1


if __name__ == "__main__":
    raise SystemExit(main())
