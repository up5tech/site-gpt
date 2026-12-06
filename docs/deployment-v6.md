# V6 deployment runbook

| | |
|---|---|
| Status | **v1 — written for the topology approved in D2 (2026-11-24), with the packaging and manifests in `deploy/`.** The repository had no Dockerfile, compose file or deployment manifest before this page; this is the first description of how the service is actually stood up. |
| Scope | Track A only: hosted core, `BILLING_ENABLED=false`, `PLATFORM_CONSOLE_ENABLED=false`. The Stripe webhook ingress and the platform console are out of scope. |
| Source decisions | [`docs/preflight-v6.md`](preflight-v6.md) → Recorded decision D2 (topology), D3 (objectives), D4 (security profile), D5 (console off), D6 (uploads), D8 (telemetry), D13 (deferrals). |
| Topology | [`docs/architecture-v6.md`](architecture-v6.md) is the target; this page is the procedure for reaching it. |
| Risk mapping | [`docs/risk-register-v6.md`](risk-register-v6.md) v1 rows R2, R8, R9 and R13. |
| Limitation | Self-assessed by the single repository owner; it is not an independent deployment review. **A local rehearsal of the rehearsal topology has been run (§13); no managed staging environment exists yet**, so the gate evidence for a deployed environment is still outstanding. |

## 1. What is stood up

The approved topology (D2) is: managed containers for the API and the worker,
managed PostgreSQL with pgvector, managed Redis, the built SPA on a CDN, object
storage as the target for uploaded bytes, and TLS terminated at the managed
ingress.

`deploy/` carries the packaging and the manifests for it:

| File | Role |
|---|---|
| `deploy/Dockerfile` | One immutable image for **both** deploy units. The API runs `site_gpt.app.main:app` under uvicorn; the worker runs `python -m site_gpt.app.worker`. Same commit, same image, different command. |
| `deploy/docker-compose.yml` | The **staging / rehearsal** environment: PostgreSQL + pgvector, Redis, an S3-compatible **object store**, API, worker and an ingress on one host. Plain HTTP. |
| `deploy/docker-compose.production.yml` | The **production** environment: the same image by digest, **no** local database, Redis or object store (the managed ones instead), and an ingress that terminates TLS. |
| `deploy/nginx/ingress.conf`, `deploy/nginx/ingress.production.conf` | The two ingress shapes (routing, forwarded headers, no buffering on the streaming routes, the 20 MB body ceiling). |
| `deploy/env/staging.env.example`, `deploy/env/production.env.example` | The two profiles, **placeholders only**. |

The API and the worker are separate deploy units from one artifact, so a
rolling replacement swaps both halves together and the worker can never run a
different build from the API it shares a database with.

## 2. Prerequisites

1. **A container host** with Docker Engine and the Compose plugin (this
   repository is verified against Docker 29.x / Compose v5.x). No Python, Node
   or `uv` is needed on the host: everything runs in images.
2. **A managed PostgreSQL with pgvector**, **a managed Redis** and **a managed
   object store** for production (D2). All three private-network only, all
   three with credentials from the secret store. The rehearsal stands local
   containers up instead — the object store as an S3-compatible service
   (`rustfs`) with the same key layout the application uses in production.
3. **A secret store** holding the values in §3. The repository never carries
   them; the committed example files carry placeholders only, and
   `tests/test_v6_40_deployment.py` fails if a credential-shaped value ever
   appears in one.
4. **A CDN** for the SPA, with `index.html` set to no-store and the hashed
   assets under `/assets/` cacheable (D2).
5. **A registry** the host can pull from, for the promoted artifact (§4).
6. **A monitor** that runs `scripts/ops_status.py` (§10) — D8 chose no
   observability vendor, so the alert path is a scheduled check and its exit
   code.

## 3. Configuration and secrets

### 3.1 The required set

`APP_ENV=production` makes the API fail closed at startup. The validator
(`core/config.py::production_config_errors`) reports **setting names only** —
never a value, a prefix or a length — so a failed boot can be pasted into an
issue. These are the settings it refuses to start without:

| Setting | Requirement | Where it comes from |
|---|---|---|
| `JWT_SECRET_KEY` | set, and not the development fallback | secret store. Rotating it invalidates every issued session token. |
| `API_KEY_PEPPER` | set | secret store. Rotating it invalidates every issued company API key. |
| `INTEGRATION_WEBHOOK_SECRET` | set | secret store. Required whenever production is on, because `/api/integrations` is mounted unconditionally and any tenant admin can enable a webhook. |
| `CORS_ORIGINS` | an explicit comma-separated list of exact `http(s)` origins, no `*` | the environment's own origins (the SPA origin in production) |
| `SQL_ECHO` | `false` | fixed |
| `RATE_LIMIT_BACKEND` | `redis` — more than one API process serves the traffic, so the limiter cannot be per-process | fixed |
| `TRUSTED_PROXY_IPS` | at least one valid IP or CIDR — the ingress's address range | the managed ingress's addresses |
| `DOCS_ENABLED` | `false` — `/docs`, `/redoc` and `/openapi.json` stay closed | fixed |
| `OPERATOR_ALLOWED_NETWORKS` | only required when `PLATFORM_CONSOLE_ENABLED=true`: a valid, non-blanket list | the operator network (not needed while the console is off) |
| `REDIS_SOCKET_TIMEOUT_SECONDS` | strictly above `INBOX_STREAM_HEARTBEAT_SECONDS` | fixed (30 s against a 15 s heartbeat) |
| `STORAGE_BACKEND` | `s3` — the uploaded bytes live in object storage (D2). The local backend is one host's disk and is refused unless `ALLOW_LOCAL_UPLOAD_STORAGE=true` says the deployment stands in for the bucket | fixed |
| `OBJECT_STORAGE_BUCKET` | the bucket the uploaded objects are written to | the managed bucket's name |
| `OBJECT_STORAGE_ACCESS_KEY` / `OBJECT_STORAGE_SECRET_KEY` | both set, or neither (the ambient credential chain). Half a pair is refused | the secret store, or the instance role |

`OPS_STATUS_TOKEN` is **not** on that list on purpose: an unset token makes
`GET /api/ops/status` answer 404, so it exposes nothing. But a production
deployment without it has no alert path at all, so the API logs one
`config.ops_status_disabled` warning at boot. Set it.

### 3.2 Injecting them without baking them into the image

The image contains **no** configuration and **no** secret. Configuration
arrives as environment variables at run time, from two places:

* the **profile file** — `deploy/env/<profile>.env`, materialized from the
  committed example and filled from the secret store. It is excluded by
  `deploy/env/.gitignore` and must never be committed;
* the **shell / process environment** — for the values the host injects
  directly (`SITE_GPT_IMAGE`, `PRIVATE_NETWORK_NAME`, and the database
  password for the rehearsal's own PostgreSQL).

Concretely:

```bash
# once, from the repository root
install -m 600 /dev/null deploy/env/staging.env
# fill it from the secret store, e.g.
vault kv get -format=json secret/site-gpt/staging \
  | jq -r '.data.data | to_entries[] | "\(.key)=\(.value)"' \
  > deploy/env/staging.env
chmod 600 deploy/env/staging.env
```

The compose file references the profile by name (`env_file: env/staging.env`),
so the secret material never appears in a manifest, an image layer or a
committed file. If the host's secret store cannot write a file, inject the
same variables as process environment instead — the application reads
environment variables only, and every setting in §3.1 is one.

> **Never** put a secret in a `VITE_` variable. Vite inlines those into the
> SPA bundle at build time; `tests/test_frontend_bundle_secrets.py` scans the
> built bundle for exactly that.

### 3.3 Where the uploaded bytes go

The uploaded bytes live in **object storage** (D2), reached through the
storage adapter (`src/site_gpt/app/services/storage.py`). The API writes an
object, the worker reads it back to extract the text, and the retention purge
deletes it — all three through the same store, addressed by the same key.

| Setting | What it is |
|---|---|
| `STORAGE_BACKEND` | `s3` in every deployment. `local` keeps the bytes on the host's disk; it is refused under the production profile unless `ALLOW_LOCAL_UPLOAD_STORAGE=true` says the deployment stands in for the bucket. |
| `OBJECT_STORAGE_ENDPOINT` | the address of the S3-compatible service. Empty means the provider's own endpoint (AWS S3); a self-hosted MinIO or rustFS needs its address. |
| `OBJECT_STORAGE_REGION` | the bucket's region. |
| `OBJECT_STORAGE_BUCKET` | the bucket name. It has to exist before the first upload. |
| `OBJECT_STORAGE_PREFIX` | the prefix every object is written under inside the bucket (`uploads`), so one bucket can hold the application's objects without colliding with anything else. |
| `OBJECT_STORAGE_ACCESS_KEY` / `OBJECT_STORAGE_SECRET_KEY` | the credentials. Both empty means the ambient credential chain (an instance role, the shared configuration), which is what a managed deployment should prefer over a static key. |

Two things follow from this, and both are checked by
`tests/test_v6_40_deployment.py`:

* **there is no upload volume.** A volume is one host's disk: it is not shared
  between the API and the worker the way a bucket is, and it is not what D2
  approved. The rehearsal's object store (`rustfs`, in
  `deploy/docker-compose.yml`) stands in for the managed bucket, with the same
  key layout and the same client.
* **the bucket is a deployment dependency, not an application detail.** Create
  it through the provider's console or API before the first upload. The
  rehearsal does it with a one-shot service that runs the application's own
  client (`python -m site_gpt.app.cli.init_bucket`), which is idempotent.

The keys are flat, uuid-named object names (`<uuid4 hex><ext>`) — the same
shape `attachments.file_url` has always had — so no migration was needed and
every existing row keeps pointing at its bytes. A key that would escape the
store (an absolute path, a `..` segment) is refused, never repaired.

## 4. Build and artifact

**One immutable image per release.** The API and the worker are deployed from
it; the SPA is a separate artifact (a static build) because it is served from a
CDN.

```bash
# from the repository root, at the release commit
export RELEASE_SHA="$(git rev-parse --short=12 HEAD)"
docker build -f deploy/Dockerfile -t "registry.example.com/site-gpt:${RELEASE_SHA}" .
docker push "registry.example.com/site-gpt:${RELEASE_SHA}"
export SITE_GPT_IMAGE="$(docker inspect --format='{{index .RepoDigests 0}}' "registry.example.com/site-gpt:${RELEASE_SHA}")"
```

`SITE_GPT_IMAGE` is the **digest-pinned** reference (`…@sha256:…`). The
production compose file takes it from the environment and never builds, so the
artifact promoted from staging is byte for byte the artifact that runs.

What the build guarantees, and what to check before promoting:

* the Python version is the one in `.python-version` (3.13.13);
* the dependencies come from the committed `uv.lock` with `uv sync --locked`,
  which fails the build when the lock and `pyproject.toml` disagree;
* the image runs as an unprivileged user (uid 10001), never root;
* the working directory holds `src/`, `alembic/` and `alembic.ini`, because
  the application reads `./src/site_gpt/app/scripts/widget.js` and Alembic
  resolves `./alembic` relative to it;
* the upload directory `/app/uploads` exists and belongs to that user. It is
  the **local backend's** fallback root, not a volume mount: the uploaded
  bytes go to object storage (§3.3).

> **One repository file is needed before the first build, and it lives at the
> repository root.** The build context is the repository root, so without a
> root `.dockerignore` the whole working tree — the local `.env` with its
> development credentials, the virtualenv and `node_modules` — is handed to
> the Docker daemon on every build. A `.dockerignore` next to the Dockerfile
> inside `deploy/` does **not** fix this: it was measured on Docker 29.x /
> BuildKit and the context still carried `.env`. The file has to be at the
> context root, and it should contain:
>
> ```
> # Keep the build context to what the image is built from. The local .env,
> # the virtualenv and node_modules must never be handed to the daemon.
> .env
> .env.*
> .venv
> .git
> .github
> .trail
> uploads
> backups
> frontend/node_modules
> frontend/dist
> docs
> plans
> scripts
> tests
> *.md
> ```
>
> The image then copies only `pyproject.toml`, `uv.lock`, `README.md`,
> `alembic.ini`, `src/` and `alembic/` — the only paths the Dockerfile
> needs. Until that file exists, build on a host whose `.env` holds nothing
> you would not hand to the daemon.

Promotion to production is a promotion of the **digest**, not a rebuild:

```bash
# on the production host
export SITE_GPT_IMAGE="registry.example.com/site-gpt@sha256:<the promoted digest>"
export PRIVATE_NETWORK_NAME="<the provider's private network>"
```

## 5. Deploy order

The order is fixed and it is the same for staging and production:

**migrate (expand-only) → worker → API → SPA**

1. **Migrate** — out of band, before the new code serves traffic (§6).
2. **Worker** — the worker consumes `queue:jobs` and writes rows the API
   reads, so it moves first and the new artifact is already draining the queue
   when the API is replaced.
3. **API** — replaced last among the server-side units, so the API that
   answers traffic is the one whose schema is already expanded.
4. **SPA** — published last, because the SPA calls the API: a new SPA against
   an old API would show a mismatch, an old SPA against a new API is the
   combination the expand/contract rule protects.

```bash
# staging rehearsal — the first deploy brings the whole stack up
docker compose -f deploy/docker-compose.yml up -d --build

# a later release on the same environment replaces the two units in order
docker compose -f deploy/docker-compose.yml up -d --no-deps --force-recreate worker
docker compose -f deploy/docker-compose.yml up -d --no-deps --force-recreate api

# production — the same two replacements against the digest-pinned artifact
docker compose -f deploy/docker-compose.production.yml up -d --no-deps --force-recreate worker
docker compose -f deploy/docker-compose.production.yml up -d --no-deps --force-recreate api
```

Readiness and liveness are separate on purpose:

```bash
curl -fsS http://localhost:8080/health/ready   # 200 ready | 200 degraded | 503 not_ready
curl -fsS http://localhost:8080/health/live    # 200 while the process can answer
```

`/health/ready` answers **503 only when the database is unreachable**. Redis
down is reported as `degraded` on a **200**, because the API still serves (the
limiter fails open and chat keeps working) and taking the replica out of
service for an outage it can serve through would turn a degradation into an
outage. `/health/live` touches no dependency at all, so a degraded process is
never restarted in a crash loop. The orchestrator's liveness probe is
`/health/live` and its readiness probe is `/health/ready`.

`/health` keeps its original contract — same payload, same status — so the
existing external checks do not change.

## 6. Migrations

Migrations are applied **out of band** — never as part of the API container's
startup, and always before the new artifact serves traffic:

```bash
# staging rehearsal
docker compose -f deploy/docker-compose.yml run --rm api alembic upgrade head

# production (same digest-pinned image)
docker compose -f deploy/docker-compose.production.yml run --rm api alembic upgrade head
```

On a host with the repository checked out, the equivalent is
`uv run alembic upgrade head`.

**Expand now, contract later.** A migration that the current release can run
against must only *add* — a new nullable column, a new table, a new index —
and must stay backward compatible for one release, because the API and the
worker can run different versions during a rolling replacement. The removal
of anything the previous release still writes is a separate migration in the
*next* release, after the previous artifact is gone.

Two rules the repository already enforces: never edit an applied migration,
and build indexes on busy tables `CONCURRENTLY` (they cannot run inside a
transaction, so an interrupted build leaves an invalid index that has to be
dropped and re-run).

## 7. Rollback

**Rollback is redeploying the previous artifact and fixing the schema forward.
`alembic downgrade` is not the rollback path.** The M11/M12 downgrades discard
billing and operator state — subscriptions, billing events, operator grants
and the audit trail — so running one to "undo" a migration destroys data that
no backup needs to be restored to recover.

```bash
# 1. put the previous digest back
export SITE_GPT_IMAGE="registry.example.com/site-gpt@sha256:<the previous digest>"
docker compose -f deploy/docker-compose.production.yml up -d --no-deps --force-recreate worker
docker compose -f deploy/docker-compose.production.yml up -d --no-deps --force-recreate api
# 2. roll the SPA back to the previous build
# 3. fix the schema forward: write a new migration that undoes the change
#    in a backward-compatible way, and deploy it with the next release
```

Limits, stated plainly:

* the rollback only works while the previous artifact still runs against the
  current schema — that is what the expand/contract rule buys;
* anything the new release wrote that the old release cannot read stays in the
  database until a forward fix removes or adapts it;
* **a restore from backup is the catastrophic path, not a rollback.** It
  loses everything written after the recovery point, and the recovery point
  is at most **24 hours** old (RPO 24 h). The restore procedure and its
  measurement belong to V6-42;
* the target recovery time is **8 hours** (RTO 8 h) from the decision to
  restore, not from the failure.

The incident, credential-compromise and data-incident procedures are V6-43's
page, not this one.

## 8. Scaling

### 8.1 The database pool multiplies with the replicas

Every process — each API replica and the worker — opens its own pool:
`DB_POOL_SIZE` idle connections plus at most `DB_MAX_OVERFLOW` under a
burst, with `DB_POOL_TIMEOUT_SECONDS` bounding the wait for a free connection
and `DB_POOL_RECYCLE_SECONDS` replacing a connection a proxy or a failover
killed.

The deployment's worst case is therefore **processes × (pool + overflow)**:

```bash
# 2 API replicas + 1 worker at the defaults
echo $(( 3 * (5 + 5) ))   # 30 connections
```

That number has to stay under the database's `max_connections` **with room
left for migrations and an operator shell** — plan for the migration
connection and at least a couple of shell connections on top. At the defaults,
`max_connections = 100` leaves comfortable headroom for 2 replicas and a
worker; a fourth replica adds 10 more connections, and raising
`DB_POOL_SIZE` raises every process at once.

`pool_pre_ping` is on, and the pool is disposed at shutdown, so a rolling
replacement hands its backends back instead of leaving them to the server's
timeout.

### 8.2 Redis

The application cannot choose the Redis server's settings, so it reads them
back: `CONFIG GET maxmemory-policy`, `CONFIG GET appendonly` and
`CONFIG GET save`. A readable-but-unsafe instance raises
`redis.durability_unsafe`. The deployment must therefore provide:

* `maxmemory-policy noeviction` — any `allkeys`/`volatile` policy may evict
  queued work when the instance reaches `maxmemory`, and `queue:jobs` has no
  copy anywhere else;
* persistence — `appendonly yes`, or a non-empty `save` schedule, so a Redis
  restart does not empty the queue;
* a socket timeout that outlives the SSE heartbeat:
  `REDIS_SOCKET_TIMEOUT_SECONDS` (30 s) must stay above
  `INBOX_STREAM_HEARTBEAT_SECONDS` (15 s), and the production validator refuses
  a value at or below it.

Managed Redis commonly refuses `CONFIG`, which the API reports as `ok: false`
— unknown, never safe. When that happens, verify the three settings in the
provider's console instead.

## 9. Ingress and proxy

The ingress is the only public entry point to the API. The API's port is not
published to the host (`expose`, not `ports`), so the only peer that can
reach it is the ingress.

* **TLS** is terminated at the managed ingress. `deploy/nginx/ingress.production.conf`
  is the self-hosted shape of that, with the certificates mounted read-only
  from the host's secret store — never in the image.
* **Forwarded headers**: the ingress sends `Host`, `X-Forwarded-For`,
  `X-Forwarded-Proto` and `X-Forwarded-Host`
  (`deploy/nginx/proxy-headers.inc`). The API reads the forwarded address
  itself and honours it only from a peer it trusts — a loopback or private
  peer for the rate limiter, and only an explicitly listed peer for the
  operator allowlist. Do **not** widen uvicorn's own `--forwarded-allow-ips`
  to `*`: the operator allowlist reads the socket peer, and a rewritten
  `request.client` would turn that boundary into a header the caller controls.
* **`TRUSTED_PROXY_IPS`** must list the ingress's addresses, or every visitor
  shares one rate-limit bucket (the limiter keys on the ingress's address).
* **No response buffering** on the three streaming routes — `/api/chat/stream`,
  `/api/chat/messages/stream` and `/api/inbox/events`. With buffering on, the
  frames arrive in a batch when the buffer fills instead of as they are
  produced, and the agent console looks frozen.
* **The upload ceiling** is 20 MB at both ends: `client_max_body_size 20m` at
  the ingress and `MAX_UPLOAD_MB=20` in the application, which rejects an
  oversize body while streaming it. Keep the two in step — the ingress must
  never accept a body the application will refuse.
* **`GET /api/ops/status`** is token-gated in the application: **404** while
  `OPS_STATUS_TOKEN` is unset, **401** with a missing or wrong `X-Ops-Token`
  header (compared in constant time, never echoed). The ingress does not
  relax that and does not cache the answer (`Cache-Control: no-store`).

## 10. Health, monitoring and alerting

| Signal | What it answers |
|---|---|
| `GET /health` | The original contract, unchanged: payload and status as before. |
| `GET /health/live` | 200 while the process can answer. No dependency is touched. |
| `GET /health/ready` | 200 `ready` / 200 `degraded` (Redis down) / 503 `not_ready` (database unreachable). |
| `GET /api/ops/status` | The operator snapshot: worker heartbeats, queue depth and age, the durable job-queue state, this fleet's 5xx rate, the Redis durability check and the evaluated alerts. 404 without a token, 401 with a wrong one. |

The alert set lives in `core/telemetry.py` and every threshold is environment
configuration. The codes are stable:

| Code | Severity | Raised when |
|---|---|---|
| `api.database_unreachable` | critical | the API cannot reach the database |
| `api.redis_unreachable` | critical | the API cannot reach Redis |
| `api.error_rate` | critical / warning | the 5xx rate is above `API_ERROR_RATE_ALERT` (critical at twice the threshold), with at least `API_ERROR_RATE_MIN_REQUESTS` requests in the window. The rate is the fleet's Redis bucket sum, labelled `source: "fleet"`, with the instance's own window as the labelled fallback while Redis is down. |
| `worker.heartbeat_missing` | critical | no worker heartbeat key is present |
| `worker.heartbeat_stale` | critical | the heartbeat is older than `WORKER_HEARTBEAT_STALE_SECONDS` |
| `worker.count_low` | critical | fewer fresh worker heartbeats than `OPS_EXPECTED_WORKERS` |
| `queue.depth_high` | warning | `queue:jobs` is deeper than `QUEUE_DEPTH_ALERT` |
| `queue.age_high` | critical | the queue is not being drained (`QUEUE_AGE_ALERT_SECONDS`) |
| `worker.job_failures` | warning | `JOB_FAILURE_ALERT_COUNT` failures inside `JOB_FAILURE_WINDOW_SECONDS` |
| `queue.dead_rows` | warning | a job row reached its terminal `dead` state |
| `queue.lease_expired` | critical | a job row is `processing` past its lease |
| `redis.durability_unsafe` | critical | the instance is readable but its eviction policy or persistence is unsafe |
| `digest.send_unknown` / `digest.dead_recipients` | warning | a digest recipient was sent without a recorded outcome, or a recipient exhausted its attempts |

The external check is `scripts/ops_status.py` — no vendor, and its exit code
*is* the alert (0 clean, 1 a critical alert, 2 the check itself could not run):

```bash
OPS_STATUS_TOKEN="$(read-secret ops-status-token)" \
OPS_STATUS_URLS="https://api-1.example.com,https://api-2.example.com" \
  uv run python scripts/ops_status.py
```

`OPS_STATUS_URLS` is a comma-separated list with **one origin per API
replica**; every origin is checked and the worst result is the exit code, so a
run that happened to reach one healthy replica of two cannot pass. A
single-replica deployment sets `OPS_STATUS_URL` (or nothing, which falls back
to `http://localhost:8000`).

`OPS_EXPECTED_WORKERS` is the deployment's own count of worker processes. It
is **configuration, not discovery**: an application cannot see its own replica
count, so the number has to change with the worker count. It is the only
signal that sees a worker which never started, or whose heartbeat key already
expired — both leave nothing for the per-worker alerts to name. `0` disables
the check, which is the right answer only for a deployment with no worker.

What this monitoring does **not** cover: a 5xx the ingress returns because it
has no healthy upstream never reaches an API process, so neither the in-process
window nor the Redis aggregate can see it. The ingress's own error log is the
source for that, and the staging pass has to name the ingress product that
supplies it.

## 11. Configuration separation

The two environments are separate documents, not one file with flags. What
differs:

| | Staging / rehearsal | Production |
|---|---|---|
| Compose file | `deploy/docker-compose.yml` | `deploy/docker-compose.production.yml` |
| Profile file | `deploy/env/staging.env` (from the committed example) | `deploy/env/production.env` (from the committed example) |
| Database | a local PostgreSQL + pgvector container | the **managed** instance, private network only |
| Redis | a local Redis container | the **managed** instance, private network only |
| Artifact | built locally (`--build`) | the digest-pinned artifact promoted from staging |
| Ingress | plain HTTP on localhost | TLS terminated at the ingress |
| SPA | served by the ingress from `frontend/dist` | a static build on a CDN |
| Secrets | the staging values | different values, from the production store |
| Origins | the staging origins | the real HTTPS origins |
| Trusted proxies | the local network ranges | the managed ingress's addresses |

Both profiles run `APP_ENV=production`. A staging environment that boots with
the development defaults would prove nothing about production, so the
fail-closed validator runs there too: a staging boot with an unsafe setting
fails with setting **names** only.

## 12. Standing up a staging environment from this runbook

Every step below is in this repository; nothing is undocumented manual state.

```bash
# 1. the profile, filled from the secret store (placeholders in the example)
cp deploy/env/staging.env.example deploy/env/staging.env
$EDITOR deploy/env/staging.env        # every REPLACE_ME replaced; never committed

# 2. the SPA, built with the API origin baked in (VITE_ values are public)
cd frontend
VITE_BACKEND_URL="http://localhost:8080" npm run build
cd ..

# 3. the images and the stack
#    (read §4 first: the repository needs a root .dockerignore before the
#    first build, or the local .env is handed to the Docker daemon)
docker compose -f deploy/docker-compose.yml up -d --build

# 4. the schema, out of band, before the API serves traffic
docker compose -f deploy/docker-compose.yml run --rm api alembic upgrade head

# 5. the checks
curl -fsS http://localhost:8080/health/live
curl -fsS http://localhost:8080/health/ready
curl -fsS http://localhost:8080/health
docker compose -f deploy/docker-compose.yml ps

# 6. the operator snapshot (the alert path)
OPS_STATUS_TOKEN="$(grep '^OPS_STATUS_TOKEN=' deploy/env/staging.env | cut -d= -f2)" \
OPS_STATUS_URLS="http://localhost:8080" \
  uv run python scripts/ops_status.py

# 7. the end-to-end rehearsal (V6-50) against the environment that exists
V6_50_CONFIRM=staging \
V6_50_API_URL="http://localhost:8080" \
V6_50_BASE_URL="http://localhost:8080" \
V6_50_OPS_TOKEN="$(grep '^OPS_STATUS_TOKEN=' deploy/env/staging.env | cut -d= -f2)" \
  uv run python scripts/v6_50/rehearse_staging.py
```

Step 7 is the rehearsal itself: it drives the environment through the
journey V6-50 names and writes the evidence the go/no-go record points at. Its
checklist, its expected results and its sign-off block are in
[`docs/staging-rehearsal-v6.md`](staging-rehearsal-v6.md); four of its
twenty-seven steps — a worker restart, an injected fault, a restore and a
rollback — are the operator's to perform and record, and they are *blocked*
rather than passed until that record exists.

Before the environment exists, the same checklist can be rehearsed on a
disposable local stack — `uv run python scripts/v6_50/run_preflight.py` — which
is how its expected results were checked before the first staging run. That
pre-flight is **not** staging evidence: it runs on throwaway infrastructure
with a stand-in provider, and its four operator steps are deferred, never
attested.

Step 4 can also be run before step 3's API is up; `docker compose run` starts
the database and Redis it depends on.

To tear it down, keeping the data:

```bash
docker compose -f deploy/docker-compose.yml down
```

## 13. What has actually been exercised

On 2026-12-05 the rehearsal environment in `deploy/docker-compose.yml` was
built and run on one Docker host from this repository, with the **placeholder**
values of the example profile:

| Step | Command | Observed |
|---|---|---|
| the image | `docker build -f deploy/Dockerfile -t site-gpt:v6-40 .` | the build succeeded; inside the container `site_gpt.app.main` imports, `./src/site_gpt/app/scripts/widget.js` resolves (the widget is served from a path relative to the working directory) and `alembic heads` reports `8f4c2d7a91e6` |
| the stack | `docker compose -f deploy/docker-compose.yml up -d` | PostgreSQL + pgvector, Redis, the API (healthy through the image's own health check), the worker and the ingress all started |
| the schema | `docker compose -f deploy/docker-compose.yml run --rm api alembic upgrade head` | the chain applied to head `8f4c2d7a91e6` on the fresh database |
| the probes | `curl http://localhost:8080/health`, `/health/live`, `/health/ready` | 200 on all three; `/health` kept its original payload, `/health/live` answered `{"status":"alive"}` without touching a dependency, `/health/ready` answered `ready` with `db` and `redis` true |
| the operator route | `curl -H 'X-Ops-Token: …' http://localhost:8080/api/ops/status` | 401 without a token and with a wrong one, 200 with the configured one; the snapshot showed the worker's heartbeat and the per-worker roster |
| the external check | `OPS_STATUS_URLS=… uv run python scripts/ops_status.py` | exit 0, no critical alert |
| the SPA and the widget | `curl http://localhost:8080/` and `/widget.js` | 200 through the ingress |

A second rehearsal, on **2026-12-06**, added the object store and ran the
upload path through it:

| Step | Command | Observed |
|---|---|---|
| the stack | `docker compose -f deploy/docker-compose.yml up -d --build` | PostgreSQL + pgvector, Redis, the S3-compatible object store (healthy), the one-shot bucket initializer (`bucket site-gpt created`), the API (healthy under the production profile), the worker and the ingress all started — with **no upload volume** |
| the boot line | the API's structured log | `storage.configured` with `backend: s3`, the bucket, the prefix and the endpoint — and no credential |
| the upload | register → token → `POST /api/uploads/` with a `.txt` file | 200; the object appeared in the bucket as `uploads/<uuid>.txt` with the exact bytes, and the API container's own `/app/uploads` directory stayed **empty** |
| the worker's read | the worker container materializing that key | the worker read the object back out of the bucket and extracted its text — the two deploy units share the store, not a disk |
| the production manifest | `docker compose -f deploy/docker-compose.production.yml config` | valid, and it mounts **no** upload volume |

The rehearsal earned its keep: it found that the API locations had no
`proxy_pass`, so nginx served them as static files and answered **404 for
every API route**. That is fixed, and `tests/test_v6_40_deployment.py` now
pins it.

This rehearsal used placeholder secrets, a local PostgreSQL, a local Redis and
a local object store. It is **not** a staging environment and it is not
evidence for any of the following:

* TLS termination and the managed ingress;
* the managed PostgreSQL, Redis and object store, and the durability settings
  read back from them (§8.2);
* the digest-promoted artifact, and a deployment with more than one API
  replica;
* the streaming routes with real traffic — the ingress configuration is
  applied and verified, but no tenant produced a stream;
* the failure injections of the V6-21/V6-23 staging checklist;
* the backup and restore rehearsal (V6-42).

## 14. Known gaps

These are **not** closed by this runbook. Each one is recorded where it
belongs, and each is a launch-blocking item for somebody else.

| Gap | What it means in this deployment | Recorded in |
|---|---|---|
| **The managed object store is not provisioned yet.** The object-storage adapter exists and both deployment files route the uploaded bytes through it (§3.3), but the real bucket, its credentials and its bucket-level backup belong to the provider's console. | The rehearsal stands up an S3-compatible service in place of the managed bucket. A production deployment needs a real bucket, created before the first upload, with the credentials in the secret store and a backup that covers it (`docs/backup-restore-v6.md`). | D2's record in [`docs/preflight-v6.md`](preflight-v6.md); [`docs/architecture-v6.md`](architecture-v6.md) §1 (components) and §6 item 1. |
| **Uploads are admin-only, format-limited and unscanned.** D6 restricted uploads to tenant administrators and the parser-supported formats (PDF, DOCX, PPTX, TXT/Markdown, HTML) under the 20 MB ceiling; there is no scanner and no quarantine. | The ingress's 20 MB ceiling and the application's extension allowlist are the only controls. A malicious file could still reach a parser. | risk row **R9** (accept-with-owner-and-expiry, expiry 2027-02-28) in [`docs/risk-register-v6.md`](risk-register-v6.md). |
| **The platform console is off.** D5 keeps `PLATFORM_CONSOLE_ENABLED=false`; every `/api/platform` route answers 404 and a production boot refuses to start with the switch on and no valid `OPERATOR_ALLOWED_NETWORKS` list. | There is no operator console to deploy, and the operator path is `scripts/platform_owner.py` plus the database. | risk row **R2** in [`docs/risk-register-v6.md`](risk-register-v6.md). |
| **Tenant MFA/SSO is deferred.** D13 defers a second factor, SSO and origin-bound widget authentication to 2027-02-28; `SESSION_TOKEN_MODE` and `EMBED_TOKEN_MODE` stay `compat` and the API says so once at boot. | The deployment must not claim a second factor anywhere in its copy. | risk row **R13** in [`docs/risk-register-v6.md`](risk-register-v6.md). |
| **Backups and restore are not covered here.** D3 sets RPO 24 h, RTO 8 h and 30-day encrypted backups; the backup and restore procedure, its measurement and the upload-volume reconciliation are V6-42's. | The restore path is a *catastrophic* path, not a rollback (§7). Nothing in this page provisions a backup. | risk row **R8** in [`docs/risk-register-v6.md`](risk-register-v6.md). |

## 15. What this page does not cover

* **The incident and credential-compromise runbooks** (V6-43) and the
  **staged rollout and rollback proof** (V6-44).
* **The backup and restore rehearsal** (V6-42), including the pgvector
  version, the Alembic state and the upload-to-row consistency checks.
* **The customer-facing copy** (V6-41).
* **CI and the browser acceptance run** (V6-30/V6-32): the artifact here is
  built and deployed by hand, and the gate evidence for a release is not
  automated yet.
