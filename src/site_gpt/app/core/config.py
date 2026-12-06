from dotenv import load_dotenv
import ipaddress
import os
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

load_dotenv()

DB_URL = os.getenv("DATABASE_URL")

# V6-23: connection-pool sizing for the networked database. Every process (each
# API replica and the worker) owns its own pool, so the deployment's worst-case
# server connection count is processes × (pool + overflow): 2 API replicas and 1
# worker at the defaults is 3 × (5 + 5) = 30, which has to stay under the
# database's own `max_connections` with room for migrations and an operator
# shell. `pool_recycle` closes a connection older than this before reusing it,
# so a proxy or failover that kills idle connections does not hand one back; and
# `pool_timeout` bounds how long a request waits for a free connection before
# failing, instead of queueing behind a starved pool forever. SQLite (tests and a
# local run) ignores all four: its default pool has no server side.
DB_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "5"))
DB_MAX_OVERFLOW = int(os.getenv("DB_MAX_OVERFLOW", "5"))
DB_POOL_TIMEOUT_SECONDS = int(os.getenv("DB_POOL_TIMEOUT_SECONDS", "30"))
DB_POOL_RECYCLE_SECONDS = int(os.getenv("DB_POOL_RECYCLE_SECONDS", "1800"))

# Deployment profile (V6-10, D4). "production" turns on the fail-closed
# validator at the bottom of this module; development and test keep every
# existing default, so local runs and the suite need no production secrets.
APP_ENV = os.getenv("APP_ENV", "development").strip().lower()

# The development fallback is deliberately unusable in production: the startup
# validator refuses it when APP_ENV=production.
DEV_JWT_SECRET = "your-secret-key-change-this-in-production"
JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", DEV_JWT_SECRET)
JWT_ALGORITHM = "HS256"

# Pepper mixed into the SHA-256 of company API keys before they are stored
# (ADR-6). Required in production; changing it invalidates every issued key.
# Left empty in development so local runs and the test suite need no setup.
API_KEY_PEPPER = os.getenv("API_KEY_PEPPER", "")

# Fallback UI language for the embeddable widget when the visitor's browser
# language cannot be detected. "auto" follows `navigator.language`; a BCP-47
# code (e.g. "vi") pins that language. Never a prompt override — the chat model
# always answers in the language of the question.
DEFAULT_WIDGET_LANGUAGE = os.getenv("DEFAULT_WIDGET_LANGUAGE", "auto")

# K4: session tokens. The widget mints one per session and sends it as
# `X-Session-Token` when it reads its own history or contact. `compat` (the
# default) keeps a tokenless read working for embeds that predate the token —
# but only for a session nobody has claimed yet; `enforce` requires the token
# everywhere. Flip to `enforce` once the embed snippet has been reloaded on the
# customer sites, and only after reading the legacy-session note in
# docs/security.md.
SESSION_TOKEN_MODE = os.getenv("SESSION_TOKEN_MODE", "compat").strip().lower()

# How long one minted token value stays valid for a read, in seconds (default
# 30 days). A session that presents an expired token may still rotate it:
# possession of the old value is proof, and the alternative is losing a returning
# visitor's history.
SESSION_TOKEN_TTL_SECONDS = int(os.getenv("SESSION_TOKEN_TTL_SECONDS", "2592000"))

# Absolute ceiling for one session's token, measured from the row's `created_at`
# (which rotation never moves), in seconds (default 180 days). Without this the
# TTL would bound nothing: whoever holds a token — including someone who stole
# it — can keep rotating it for ever, and each rotation grants a fresh TTL. Past
# this point reads and rotations both fail, so a stolen token has a hard end.
SESSION_TOKEN_MAX_LIFETIME_SECONDS = int(
    os.getenv("SESSION_TOKEN_MAX_LIFETIME_SECONDS", "15552000")
)

# HMAC-SHA256 secret used to sign outbound webhook payloads
# (`X-SiteGPT-Signature: sha256=...`). Only the webhook integration needs it; an
# empty value means receivers cannot verify what we send.
INTEGRATION_WEBHOOK_SECRET = os.getenv("INTEGRATION_WEBHOOK_SECRET")

LLM_AI = os.getenv("LLM_AI", "openai")
LLM_MODEL = os.getenv("LLM_MODEL", "gpt-4o-mini")
LLM_EMBEDDING_MODEL = os.getenv("LLM_EMBEDDING_MODEL", "text-embedding-3-small")

# The embedding provider is fully independent of the chat provider. It defaults
# to the chat provider (LLM_AI) so existing single-provider setups keep working
# unchanged — set EMBEDDING_AI explicitly to mix providers, e.g. chat via Ollama
# (Qwen) but embeddings via OpenAI text-embedding-3-small, or vice versa.
EMBEDDING_AI = os.getenv("EMBEDDING_AI", LLM_AI)
# Dimension of the vectors stored in the `embeddings` table. Must match the
# chosen embedding model's output dimension (e.g. 1024 for bge-m3, 768 for
# nomic-embed-text). Changing this from the default requires an Alembic
# migration that alters the column AND re-ingesting the knowledge base.
EMBEDDING_DIMENSIONS = int(os.getenv("EMBEDDING_DIMENSIONS", "1536"))

OPENAI_API_BASE_URL = os.getenv("OPENAI_API_BASE_URL", "https://api.openai.com/v1")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
OPEN_ROUTER_API_KEY = os.getenv("OPEN_ROUTER_API_KEY")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")

OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434")
OLLAMA_USERNAME = os.getenv("OLLAMA_USERNAME")
OLLAMA_PASSWORD = os.getenv("OLLAMA_PASSWORD")

REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = os.getenv("REDIS_PORT", "6379")
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD")
REDIS_DB = os.getenv("REDIS_DB", "0")

# V6-23: bounded Redis I/O. Without these a reachable-but-silent Redis pins the
# caller for as long as the kernel keeps the socket open — an API worker on a
# request, or the worker's whole job loop — so every command gets a ceiling.
# The connect timeout bounds a host that never answers the handshake, the socket
# timeout bounds a command after connect, and the health check makes a pooled
# connection the server already dropped (an idle timeout behind a proxy or a
# managed Redis) fail on the next command instead of failing that one request.
# The socket timeout must stay above the inbox stream heartbeat
# (`INBOX_STREAM_HEARTBEAT_SECONDS`), because an SSE read legitimately waits that
# long; the production validator refuses a value at or below it.
REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS = float(
    os.getenv("REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS", "5")
)
REDIS_SOCKET_TIMEOUT_SECONDS = float(
    os.getenv("REDIS_SOCKET_TIMEOUT_SECONDS", "30")
)
REDIS_HEALTH_CHECK_INTERVAL_SECONDS = int(
    os.getenv("REDIS_HEALTH_CHECK_INTERVAL_SECONDS", "30")
)

# V3-03 scaffolding (not yet wired into behaviour): every feature defaults to
# the V2.1 behaviour. RATE_LIMIT_BACKEND switches the per-IP limiter between
# the in-process `memory` backend (default, V2.1) and the shared `redis`
# backend (V3-10); EMBED_TOKEN_MODE selects `compat` (missing embed tokens
# accepted) vs `enforce` (a valid token is required, V3-23).
RATE_LIMIT_BACKEND = os.getenv("RATE_LIMIT_BACKEND", "memory").strip().lower()
EMBED_TOKEN_MODE = os.getenv("EMBED_TOKEN_MODE", "compat").strip().lower()

# V3 topic clustering (F2, Wave 3): bounded inputs + scheduler cadence. The
# cadence is only how often the worker checks; window boundaries come from
# `normalize_period`/`digest_day`, not from this value.
TOPIC_CLUSTER_MAX_MESSAGES = int(os.getenv("TOPIC_CLUSTER_MAX_MESSAGES", "500"))
TOPIC_CLUSTER_INTERVAL_SECONDS = int(
    os.getenv("TOPIC_CLUSTER_INTERVAL_SECONDS", "86400")
)

# V3 live-agent inbox (F3, Wave 4): presence lease TTL and SSE heartbeat.
INBOX_PRESENCE_TTL_SECONDS = int(os.getenv("INBOX_PRESENCE_TTL_SECONDS", "60"))
INBOX_STREAM_HEARTBEAT_SECONDS = int(
    os.getenv("INBOX_STREAM_HEARTBEAT_SECONDS", "15")
)

# V4-02 scaffolding (registry only; wired in the waves that use them). Every
# value defaults to the V3 behaviour, so a deployment that sets none of them
# behaves exactly like tag `v3`.
#
# Per-session message cap (F4, D6): visitor messages one session may send inside
# one idle window. 0 disables it; the per-company `session_message_limit`
# setting wins when a row exists. `parse_limit` turns a typo into this default.
SESSION_MESSAGE_LIMIT = int(os.getenv("SESSION_MESSAGE_LIMIT", "0"))
# TTL of one session's counter, refreshed on every accepted message: the cap is
# an idle window, not a lifetime ban, so a returning visitor is not punished.
SESSION_CAP_TTL_SECONDS = int(os.getenv("SESSION_CAP_TTL_SECONDS", "86400"))

# Daily sitemap diff scan (F4, D7): how often the worker looks for opted-in
# websites. Only a company with `sitemap_scan_enabled=true` is queued.
SITEMAP_SCAN_INTERVAL_SECONDS = int(
    os.getenv("SITEMAP_SCAN_INTERVAL_SECONDS", "86400")
)

# Per-conversation AI insights (F2, D3). The caps are the whole cost control:
# at most this many settled conversations per company per run, this many per
# temperature-0 LLM call, this many transcript characters per conversation, and
# this long after the last message before a conversation counts as settled.
INSIGHT_INTERVAL_SECONDS = int(os.getenv("INSIGHT_INTERVAL_SECONDS", "86400"))
INSIGHT_MAX_CONVERSATIONS = int(os.getenv("INSIGHT_MAX_CONVERSATIONS", "50"))
INSIGHT_BATCH_SIZE = int(os.getenv("INSIGHT_BATCH_SIZE", "10"))
INSIGHT_TRANSCRIPT_CHARS = int(os.getenv("INSIGHT_TRANSCRIPT_CHARS", "4000"))
INSIGHT_SETTLE_MINUTES = int(os.getenv("INSIGHT_SETTLE_MINUTES", "60"))

# New training sources (F3, D2). A YouTube playlist/channel expands to at most
# this many videos, a Notion page render to at most this many blocks, and a
# Notion database to at most this many pages, so one import can never crawl a
# whole workspace.
YOUTUBE_MAX_VIDEOS = int(os.getenv("YOUTUBE_MAX_VIDEOS", "25"))
NOTION_MAX_BLOCKS = int(os.getenv("NOTION_MAX_BLOCKS", "1000"))
NOTION_MAX_PAGES = int(os.getenv("NOTION_MAX_PAGES", "25"))
# Counting a database costs one `POST /query` per 100 pages, so a huge one must
# not be paged to the end inside a single import: `total` is exact only while it
# took at most this many query pages to find out, and a lower bound (flagged as
# `total_exact: false`) otherwise. 0 never counts past what the import cap needs.
NOTION_MAX_COUNT_PAGES = int(os.getenv("NOTION_MAX_COUNT_PAGES", "10"))

# V5 Stripe billing. No SDK import or provider call is made from configuration;
# when disabled (the default), self-hosted deployments need no Stripe settings.
BILLING_ENABLED = os.getenv("BILLING_ENABLED", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "").strip()
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()
# The plan-code → Stripe Price ID mapping, private server configuration: either
# a JSON object (`{"starter:month": "price_..."}`) or comma-separated
# `code:interval=price_...` entries. Absent mapping means that plan cannot be
# bought — Checkout fails closed rather than guessing a price (V5 invariant 8).
STRIPE_PRICE_IDS = os.getenv("STRIPE_PRICE_IDS", "").strip()
# Keep the Stripe API contract explicit and independent of SDK defaults.
STRIPE_API_VERSION = os.getenv("STRIPE_API_VERSION", "2026-11-18.endive").strip()


def validate_billing_config() -> None:
    """Fail fast on incomplete enabled billing config without exposing secrets."""
    if not BILLING_ENABLED:
        return

    missing = [
        name
        for name, value in (
            ("STRIPE_SECRET_KEY", STRIPE_SECRET_KEY),
            ("STRIPE_WEBHOOK_SECRET", STRIPE_WEBHOOK_SECRET),
            ("STRIPE_API_VERSION", STRIPE_API_VERSION),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(
            "BILLING_ENABLED=true requires: " + ", ".join(missing)
        )


FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:5173")
CORS_ORIGINS = os.getenv("CORS_ORIGINS", "*")

# V6-22 (D8): level of the structured JSON logs the API and worker emit. The
# access event is logged at DEBUG for a successful request, so `INFO` keeps only
# 4xx/5xx plus application events; DEBUG also adds tracebacks to errors.
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper()

# V6-21 (D3/D8): operational telemetry. There is no metrics vendor, so the
# worker publishes a heartbeat and counters into Redis and the API evaluates
# these thresholds on demand (`GET /api/ops/status`, `scripts/ops_status.py`).
# A value *above* a threshold alerts; the configured number is still acceptable.
WORKER_HEARTBEAT_INTERVAL_SECONDS = int(
    os.getenv("WORKER_HEARTBEAT_INTERVAL_SECONDS", "15")
)
WORKER_HEARTBEAT_STALE_SECONDS = int(
    os.getenv("WORKER_HEARTBEAT_STALE_SECONDS", "90")
)
# V6-23: how long one `BRPOP` blocks before the consumer re-checks its stop
# signal. `BRPOP 0` would hold the loop until a job arrives, so a graceful stop
# (SIGTERM on a deploy) could not be noticed between jobs; this is the worst-case
# shutdown delay for an idle worker, not a poll interval for jobs — a pushed job
# still wakes the pop immediately.
WORKER_QUEUE_POP_TIMEOUT_SECONDS = int(
    os.getenv("WORKER_QUEUE_POP_TIMEOUT_SECONDS", "5")
)
QUEUE_DEPTH_ALERT = int(os.getenv("QUEUE_DEPTH_ALERT", "100"))
QUEUE_AGE_ALERT_SECONDS = int(os.getenv("QUEUE_AGE_ALERT_SECONDS", "900"))
JOB_FAILURE_ALERT_COUNT = int(os.getenv("JOB_FAILURE_ALERT_COUNT", "3"))
JOB_FAILURE_WINDOW_SECONDS = int(os.getenv("JOB_FAILURE_WINDOW_SECONDS", "3600"))
API_ERROR_RATE_WINDOW_SECONDS = int(
    os.getenv("API_ERROR_RATE_WINDOW_SECONDS", "300")
)
API_ERROR_RATE_ALERT = float(os.getenv("API_ERROR_RATE_ALERT", "0.02"))
API_ERROR_RATE_MIN_REQUESTS = int(
    os.getenv("API_ERROR_RATE_MIN_REQUESTS", "20")
)

# Shared secret for `GET /api/ops/status`. Empty (the default) disables the
# route with a 404: the snapshot is operator data, not a tenant feature, and
# Track A has no platform console to read it from. Set it only on the host; the
# token is compared in constant time and never echoed.
OPS_STATUS_TOKEN = os.getenv("OPS_STATUS_TOKEN", "").strip()

# V6-23: how many worker processes the deployment expects to run. 0 (the
# default) disables the check: an app cannot see its own replica count, so a
# guessed number would either page a single-worker deployment or hide a dead
# worker behind a lower expectation. When set, `evaluate` compares it with the
# fresh per-worker heartbeat keys and raises `worker.count_low`. This is the only
# signal that can see a worker which never started or whose key already expired —
# both leave nothing for the per-worker alerts to name. It is configuration, not
# discovery: a deployment that changes its worker count has to change this with
# it, which is the trade recorded under V6-23 (a live registry would move that
# failure mode into the alert path itself).
OPS_EXPECTED_WORKERS = max(0, int(os.getenv("OPS_EXPECTED_WORKERS", "0")))

# Serve /docs, /redoc and /openapi.json. Development keeps them on; production
# requires this off (D4), and `main.py` passes the flag to FastAPI.
DOCS_ENABLED = os.getenv("DOCS_ENABLED", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

# Comma-separated IPs/CIDRs of reverse proxies or load balancers whose
# X-Forwarded-For header may be trusted (e.g. a cloud LB with a public address).
# Loopback/private peers are trusted automatically; use this only for proxies
# that connect from a public IP, otherwise every visitor shares one rate-limit
# bucket (keyed by the LB's address). Entries that are not valid IPs/CIDRs are
# ignored.
TRUSTED_PROXY_IPS = tuple(
    entry.strip()
    for entry in os.getenv("TRUSTED_PROXY_IPS", "").split(",")
    if entry.strip()
)

# Comma-separated IPs/CIDRs allowed to reach the platform-owner console (V6-11;
# D5 reopened by the owner on 2026-11-27 with this allowlist as the approved
# control). Empty means "not restricted", which is a development-only posture:
# `production_config_errors` refuses to enable the console without a non-blanket
# list. Loopback and private peers are deliberately NOT implicit here — an
# allowance has to be written down, otherwise one NAT rule would put the console
# on the public internet.
OPERATOR_ALLOWED_NETWORKS = tuple(
    entry.strip()
    for entry in os.getenv("OPERATOR_ALLOWED_NETWORKS", "").split(",")
    if entry.strip()
)

# Verbose SQL logging. Off by default in production; set SQL_ECHO=true to debug.
SQL_ECHO = os.getenv("SQL_ECHO", "false").lower() in ("1", "true", "yes", "on")

# How often (in hours) the worker should auto re-crawl a website to keep its
# knowledge base fresh. Set to 0 to disable the periodic scheduler.
CRAWL_REFRESH_HOURS = int(os.getenv("CRAWL_REFRESH_HOURS", "24"))

# Weekly digest (F6). DIGEST_ENABLED is the global switch for the worker's
# digest loop, DIGEST_CHECK_SECONDS is how often it looks for companies whose
# hour has come, and DIGEST_HOUR is the default UTC hour for a company without
# its own `digest_hour` setting. The per-company switches (`digest_enabled`,
# `digest_hour`, `digest_day`, `digest_recipients`) live in `settings`.
DIGEST_ENABLED = os.getenv("DIGEST_ENABLED", "false").lower() in (
    "1",
    "true",
    "yes",
    "on",
)
DIGEST_CHECK_SECONDS = int(os.getenv("DIGEST_CHECK_SECONDS", "3600"))

# How often the worker looks for integration deliveries that are due for a
# retry. Retries are cheap (a select and maybe one HTTP call), so this is
# minutes rather than hours; the backoff itself lives in `services/integrations`.
DELIVERY_CHECK_SECONDS = int(os.getenv("DELIVERY_CHECK_SECONDS", "60"))

# How long a settled (`delivered`/`dead`) integration delivery row is kept, in
# days (default 30). Those rows carry the event payload — a lead's name and email
# — so they are deleted once this window passes; a dead row's payload is cleared
# immediately because it can never be retried. 0 keeps the rows (the dead-payload
# clear still runs). See `services/integrations.purge_deliveries`.
DELIVERY_RETENTION_DAYS = int(os.getenv("DELIVERY_RETENTION_DAYS", "30"))

# How often the delivery retention pass runs, in seconds (default 1 hour). It is
# deliberately slower than `DELIVERY_CHECK_SECONDS`: a row only becomes due for
# deletion days after it settled, so scanning on every retry tick buys nothing.
DELIVERY_RETENTION_CHECK_SECONDS = int(
    os.getenv("DELIVERY_RETENTION_CHECK_SECONDS", "3600")
)

# How long tenant-admin audit rows are kept, in days (D7: one year). Unlike the
# visitor-data policy this is not per company: the trail exists so an admin can
# answer "who changed this and when" for a year, and a per-tenant switch would
# let an admin erase the record of their own actions. 0 keeps the rows for ever.
# See `services/audit.purge_expired`.
AUDIT_RETENTION_DAYS = int(os.getenv("AUDIT_RETENTION_DAYS", "365"))

# How often the worker queues the retention purge for companies that set a
# `retention_days` policy. Daily: the purge removes rows older than the policy,
# so a faster tick would only re-scan the same rows.
RETENTION_CHECK_SECONDS = int(os.getenv("RETENTION_CHECK_SECONDS", "86400"))
DIGEST_HOUR = int(os.getenv("DIGEST_HOUR", "9"))

# Maximum cosine distance for a retrieved chunk to be used as context. Chunks
# further away are discarded, and when nothing survives the question is
# answered with a canned "no information" reply without calling the LLM.
# Lower = stricter; raise it if relevant answers start saying "no information".
# A negative value disables the threshold (V1 behaviour: always use top-k).
# Measured with the configured embedding model: an answerable question lands at
# ~0.48-0.55 from its chunk, an unrelated one at ~0.67-0.75. 0.6 sits between
# them; 0.5 (the earlier default) rejected most legitimate questions.
RAG_MAX_DISTANCE = float(os.getenv("RAG_MAX_DISTANCE", "0.6"))

# Largest file the API accepts from an upload or downloads from a remote source,
# in megabytes. Enforced while streaming, so an oversized request is rejected
# without being buffered into memory or written to disk in full.
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "20"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024

# --- uploaded bytes: the store they live in (V6-40, D2) ---------------------
# `local` keeps the bytes on this host, in `uploads/` — the development default
# and the rehearsal's stand-in for the bucket. `s3` sends them to an
# S3-compatible endpoint (AWS S3, MinIO, rustFS, ...), which is the approved
# target for the managed deployment. The choice is made at boot, not per
# request, so the API and the worker always address the same store.
STORAGE_BACKEND = os.getenv("STORAGE_BACKEND", "local").strip().lower()
# The endpoint of the S3-compatible service. Empty means the provider's own
# endpoint (real AWS S3); a self-hosted MinIO or rustFS needs its address.
OBJECT_STORAGE_ENDPOINT = os.getenv("OBJECT_STORAGE_ENDPOINT", "").strip()
OBJECT_STORAGE_REGION = os.getenv("OBJECT_STORAGE_REGION", "us-east-1").strip()
OBJECT_STORAGE_BUCKET = os.getenv("OBJECT_STORAGE_BUCKET", "").strip()
# Credentials for the bucket. Both empty means the ambient credential chain
# (an instance role, the shared configuration) — which is what the managed
# deployment should prefer over a static key. Only one of the two set is a
# mistake the production validator refuses by name.
OBJECT_STORAGE_ACCESS_KEY = os.getenv("OBJECT_STORAGE_ACCESS_KEY", "").strip()
OBJECT_STORAGE_SECRET_KEY = os.getenv("OBJECT_STORAGE_SECRET_KEY", "").strip()
# Every object is written under this prefix inside the bucket, so one bucket
# can hold the application's objects without colliding with anything else.
OBJECT_STORAGE_PREFIX = os.getenv("OBJECT_STORAGE_PREFIX", "uploads").strip("/")
# The rehearsal keeps the bytes on the rehearsal host's disk (the named volume
# stands in for the bucket), so it needs to be allowed to run the local
# backend under the production profile. Production does not set it: there, the
# local backend is one host's disk, which is exactly what D2 does not approve.
ALLOW_LOCAL_UPLOAD_STORAGE = os.getenv(
    "ALLOW_LOCAL_UPLOAD_STORAGE", "false"
).strip().lower() in ("1", "true", "yes", "on")

# Most pages one sitemap sync may create. A sitemap can list tens of thousands of
# URLs; without a cap a single click creates all of them and the next ingest
# crawls every one. Repeated syncs keep adding where the last one stopped.
# 0 disables the cap.
SITEMAP_SYNC_MAX_URLS = int(os.getenv("SITEMAP_SYNC_MAX_URLS", "500"))

# Daily ceiling on chat messages per website, counted in Redis and reset at UTC
# midnight. Per-IP rate limiting alone cannot bound what one viral embed spends
# on the owner's LLM account; 0 disables the cap.
DAILY_MESSAGE_LIMIT = int(os.getenv("DAILY_MESSAGE_LIMIT", "1000"))

# Optional: surface a "Connect Google Drive" picker in the frontend and/or
# enable a service-account backend flow. The default import path uses an access
# token sent by the client, so these are not required for basic usage.
GOOGLE_DRIVE_ENABLED = os.getenv("GOOGLE_DRIVE_ENABLED", "false").lower() in (
    "1",
    "true",
    "yes",
    "on",
)
GOOGLE_DRIVE_CLIENT_ID = os.getenv("GOOGLE_DRIVE_CLIENT_ID")

# The platform-owner console (V5 Wave 4). Off by default: the surface is the
# operator control plane, not a tenant feature, and D10 requires approved strong
# auth or a private-network restriction before it is reachable in production.
# While it stays false every /api/platform route answers 404.
PLATFORM_CONSOLE_ENABLED = os.getenv("PLATFORM_CONSOLE_ENABLED", "false").lower() in (
    "1",
    "true",
    "yes",
    "on",
)


def is_production(env: str | None = None) -> bool:
    """Whether the given (default: configured) profile is production."""
    return (APP_ENV if env is None else env.strip().lower()) in {
        "production",
        "prod",
    }


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _explicit_origins(raw: str) -> bool:
    """True for a non-empty list of exact http(s) origins with no wildcard."""
    entries = [entry.strip() for entry in raw.split(",") if entry.strip()]
    if not entries or "*" in entries:
        return False
    for entry in entries:
        parts = urlsplit(entry)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            return False
        if parts.path not in {"", "/"} or parts.query or parts.fragment:
            return False
    return True


def operator_network_allows(
    client_ip: str | None, networks: Any = None
) -> bool:
    """Whether `client_ip` may reach the operator console (V6-11).

    Empty configuration means "not restricted", which production refuses to
    combine with the console switch. An address that cannot be parsed, or a
    request whose peer is unknown, is refused rather than guessed: the boundary
    fails closed, and a malformed entry in the list is ignored (it can never
    widen access).
    """
    entries = _proxy_entries(
        OPERATOR_ALLOWED_NETWORKS if networks is None else networks
    )
    if not entries:
        return True
    try:
        address = ipaddress.ip_address(str(client_ip or "").strip())
    except ValueError:
        return False
    for entry in entries:
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            continue
        if address in network:
            return True
    return False


def valid_operator_networks(value: Any) -> bool:
    """True for a non-empty list of valid, non-blanket IPs/CIDRs.

    `0.0.0.0/0` and `::/0` are exactly what the allowlist exists to exclude, so
    they count as no control at all rather than as a valid entry.
    """
    entries = _proxy_entries(value)
    if not entries:
        return False
    for entry in entries:
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            return False
        if network.prefixlen == 0:
            return False
    return True


def _proxy_entries(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (tuple, list, set)):
        return [str(entry).strip() for entry in value if str(entry).strip()]
    return [entry.strip() for entry in str(value).split(",") if entry.strip()]


def _valid_proxy_entries(value: Any) -> bool:
    entries = _proxy_entries(value)
    if not entries:
        return False
    for entry in entries:
        try:
            ipaddress.ip_network(entry, strict=False)
        except ValueError:
            return False
    return True


def _production_values() -> dict[str, Any]:
    return {
        "JWT_SECRET_KEY": JWT_SECRET_KEY,
        "CORS_ORIGINS": CORS_ORIGINS,
        "SQL_ECHO": SQL_ECHO,
        "RATE_LIMIT_BACKEND": RATE_LIMIT_BACKEND,
        "API_KEY_PEPPER": API_KEY_PEPPER,
        "INTEGRATION_WEBHOOK_SECRET": INTEGRATION_WEBHOOK_SECRET,
        "TRUSTED_PROXY_IPS": TRUSTED_PROXY_IPS,
        "DOCS_ENABLED": DOCS_ENABLED,
        "PLATFORM_CONSOLE_ENABLED": PLATFORM_CONSOLE_ENABLED,
        "OPERATOR_ALLOWED_NETWORKS": OPERATOR_ALLOWED_NETWORKS,
        "REDIS_SOCKET_TIMEOUT_SECONDS": REDIS_SOCKET_TIMEOUT_SECONDS,
        "INBOX_STREAM_HEARTBEAT_SECONDS": INBOX_STREAM_HEARTBEAT_SECONDS,
        "STORAGE_BACKEND": STORAGE_BACKEND,
        "OBJECT_STORAGE_BUCKET": OBJECT_STORAGE_BUCKET,
        "OBJECT_STORAGE_ENDPOINT": OBJECT_STORAGE_ENDPOINT,
        "OBJECT_STORAGE_ACCESS_KEY": OBJECT_STORAGE_ACCESS_KEY,
        "OBJECT_STORAGE_SECRET_KEY": OBJECT_STORAGE_SECRET_KEY,
        "ALLOW_LOCAL_UPLOAD_STORAGE": ALLOW_LOCAL_UPLOAD_STORAGE,
    }


def storage_config_errors(
    values: Mapping[str, Any] | None = None,
) -> list[str]:
    """The names of the settings the chosen upload store needs (V6-40, D2).

    Names only, like every other rule here: a refused boot must be pasteable
    into an issue without leaking an endpoint, a bucket name or a key.

    A mapping that does not mention `STORAGE_BACKEND` is treated as "not
    described" and is skipped, so a caller that checks a partial profile is
    never told about a store it never named.

    Two things are refused:

    * the **local** backend under the production profile. One host's disk is
      not the approved topology — it is not shared between replicas and it is
      not backed up. `ALLOW_LOCAL_UPLOAD_STORAGE=true` is the rehearsal's
      explicit opt-out (its named volume stands in for the bucket); nothing
      else sets it.
    * an **S3** backend without a bucket, or with only one half of a
      credential pair. Both are the failure modes that look configured and
      fail at the first upload instead of at boot.
    """
    source = _production_values() if values is None else values
    if "STORAGE_BACKEND" not in source:
        return []

    backend = str(source.get("STORAGE_BACKEND") or "").strip().lower()
    problems: list[str] = []

    if backend in {"", "local", "file", "filesystem", "disk"}:
        if not _truthy(source.get("ALLOW_LOCAL_UPLOAD_STORAGE")):
            problems.append("STORAGE_BACKEND")
        return problems

    if backend not in {"s3", "object", "object-storage", "minio"}:
        problems.append("STORAGE_BACKEND")
        return problems

    if not str(source.get("OBJECT_STORAGE_BUCKET") or "").strip():
        problems.append("OBJECT_STORAGE_BUCKET")

    access_key = str(source.get("OBJECT_STORAGE_ACCESS_KEY") or "").strip()
    secret_key = str(source.get("OBJECT_STORAGE_SECRET_KEY") or "").strip()
    if bool(access_key) != bool(secret_key):
        # Half a credential pair is a misconfiguration, not an ambient chain:
        # the pair is either complete or absent.
        problems.append("OBJECT_STORAGE_ACCESS_KEY")
        problems.append("OBJECT_STORAGE_SECRET_KEY")

    return problems


def production_config_errors(
    values: Mapping[str, Any] | None = None,
) -> list[str]:
    """Return the *names* of settings that are unsafe in production (D4).

    Names only: no value, prefix or length ever appears in the result, so a
    failed boot can be pasted into an issue without leaking a secret.
    """
    source = _production_values() if values is None else values
    problems: list[str] = []

    jwt = str(source.get("JWT_SECRET_KEY") or "")
    if not jwt or jwt == DEV_JWT_SECRET:
        problems.append("JWT_SECRET_KEY")

    if not _explicit_origins(str(source.get("CORS_ORIGINS") or "")):
        problems.append("CORS_ORIGINS")

    if "SQL_ECHO" not in source or _truthy(source.get("SQL_ECHO")):
        problems.append("SQL_ECHO")

    if str(source.get("RATE_LIMIT_BACKEND") or "").strip().lower() != "redis":
        problems.append("RATE_LIMIT_BACKEND")

    if not str(source.get("API_KEY_PEPPER") or "").strip():
        problems.append("API_KEY_PEPPER")

    if not str(source.get("INTEGRATION_WEBHOOK_SECRET") or "").strip():
        problems.append("INTEGRATION_WEBHOOK_SECRET")

    if not _valid_proxy_entries(source.get("TRUSTED_PROXY_IPS")):
        problems.append("TRUSTED_PROXY_IPS")

    if "DOCS_ENABLED" not in source or _truthy(source.get("DOCS_ENABLED")):
        problems.append("DOCS_ENABLED")

    # V6-11 / D5 (reopened by the owner on 2026-11-27): the console may be on in
    # production only behind the approved control — an operator network allowlist
    # enforced on every /api/platform request (`core.auth.require_platform_owner`).
    # A missing, malformed or blanket list is not a control, so the boot is
    # refused by name instead of trusting the deployment to leave the switch off.
    if _truthy(source.get("PLATFORM_CONSOLE_ENABLED")) and not (
        valid_operator_networks(source.get("OPERATOR_ALLOWED_NETWORKS"))
    ):
        problems.append("OPERATOR_ALLOWED_NETWORKS")

    # V6-23: the socket timeout exists to fail a hung Redis promptly, but the
    # inbox stream legitimately waits `INBOX_STREAM_HEARTBEAT_SECONDS` for its
    # next frame. A socket timeout at or below that heartbeat cuts the read
    # before the stream's own timer fires, so every open console would reconnect
    # in a loop instead of idling. Skipped when a caller passes a partial mapping.
    try:
        socket_timeout = float(source["REDIS_SOCKET_TIMEOUT_SECONDS"])
        stream_heartbeat = float(source["INBOX_STREAM_HEARTBEAT_SECONDS"])
    except (KeyError, TypeError, ValueError):
        pass
    else:
        if socket_timeout <= stream_heartbeat:
            problems.append("REDIS_SOCKET_TIMEOUT_SECONDS")

    # V6-40 (D2): in production the uploaded bytes live in object storage. The
    # local backend is one host's disk — not shared between replicas, not
    # backed up — so it is refused by name unless the deployment says
    # explicitly that it stands in for the bucket.
    problems.extend(storage_config_errors(source))

    return problems


def ops_status_disabled_in_production(
    env: str | None = None, token: str | None = None
) -> bool:
    """Whether a production boot runs without the operator snapshot route.

    Deliberately not a `production_config_errors` entry: an unset token removes
    the route entirely (404), so it exposes nothing — the gap is monitoring, not
    security, and refusing to boot would take a working API offline over a
    dashboard. `main.py` logs one warning instead, which is what makes the
    missing alert path visible to whoever deployed it.
    """
    if not is_production(env):
        return False
    value = OPS_STATUS_TOKEN if token is None else token
    return not str(value or "").strip()


def compat_token_modes_in_production(
    env: str | None = None,
    session_mode: str | None = None,
    embed_mode: str | None = None,
) -> list[str]:
    """Which token modes a production boot still serves in `compat` (V6-15).

    D13 keeps `SESSION_TOKEN_MODE` and `EMBED_TOKEN_MODE` at `compat` for the
    launch cohort: a session read that presents no token is still accepted
    (K4), and an embed without `X-Embed-Token` is still served (K18). That is an
    accepted residual, not an oversight, so a production boot says so once
    instead of leaving an operator to infer it from the defaults. Returns the
    *names* only — the values are booleans in effect and nothing here is a
    secret.

    Deliberately not a `production_config_errors` entry: flipping to `enforce`
    is a compatibility migration (every live embed has to reload the snippet
    first), so a boot refusal would take a working deployment offline over a
    posture it has not migrated yet.
    """
    if not is_production(env):
        return []
    session = (
        SESSION_TOKEN_MODE if session_mode is None else session_mode
    ).strip().lower()
    embed = (EMBED_TOKEN_MODE if embed_mode is None else embed_mode).strip().lower()
    modes: list[str] = []
    if session == "compat":
        modes.append("SESSION_TOKEN_MODE")
    if embed == "compat":
        modes.append("EMBED_TOKEN_MODE")
    return modes


def ensure_production_config(
    env: str | None = None,
    values: Mapping[str, Any] | None = None,
) -> None:
    """Fail closed at startup when APP_ENV=production and settings are unsafe."""
    if not is_production(env):
        return
    problems = production_config_errors(values)
    if problems:
        raise RuntimeError(
            "Unsafe production configuration (APP_ENV=production): "
            + ", ".join(problems)
        )
