# V6 architecture and threat-model record

| | |
|---|---|
| Status | **v1 — written for the topology approved in D2 (2026-11-24); the deployment manifests and the object-storage adapter landed with V6-40 (2026-12-06).** The topology it describes is now in the repository (Dockerfile, compose files, CI workflows, the storage adapter), but no **managed** environment exists yet: what runs is a local rehearsal of it. |
| Scope | Track A only: hosted core, `BILLING_ENABLED=false`, `PLATFORM_CONSOLE_ENABLED=false`. Track B and the Stripe webhook ingress are out of scope. |
| Source decisions | `docs/preflight-v6.md` → Recorded decisions D2 (topology), D3 (objectives), D4 (security profile), D5 (console off), D6 (uploads), D7 (data), D8 (telemetry), D13 (deferrals), and D1 (scope). |
| Limitation | Self-assessed by the single repository owner; it is not an independent architecture review or penetration test. Deployment state must be inspected at the ingress before launch. |
| Risk mapping | `docs/risk-register-v6.md` v1 rows R1–R12. |

## 1. Target topology

```mermaid
flowchart LR
  U[Visitor / customer site] -->|HTTPS| E[Managed ingress<br/>TLS, no response buffering<br/>for SSE routes]
  A[Tenant admin browser] -->|HTTPS| E
  E -->|private| API[API service<br/>FastAPI + uvicorn<br/>managed container]
  E -->|CDN, static| SPA[Admin SPA<br/>frontend/dist]
  API -->|private network| PG[(PostgreSQL + pgvector<br/>managed)]
  API -->|private network| RD[(Redis<br/>managed)]
  API -->|private network| OBJ[(Object storage<br/>S3-compatible bucket<br/>via the storage adapter)]
  W[Worker process<br/>python -m site_gpt.app.worker<br/>managed container, no ingress] -->|private network| PG
  W -->|queue:jobs, BRPOP| RD
  W -->|private network| OBJ
  API -.->|optional, audited| PROV[LLM / embedding providers]
  W -.->|optional, audited| PROV
  API -.->|mail| SMTP[SMTP provider]
  W -.->|mail| SMTP
```

**Components**

- **Managed ingress**: terminates TLS, forwards `Host`, `X-Forwarded-For`, `X-Forwarded-Proto`, keeps buffering off for `/api/chat/stream`, `/api/chat/messages/stream` and `/api/inbox/events`, and enforces the upload body limit consistently with `MAX_UPLOAD_BYTES` (20 MB default).
- **API container**: `site_gpt.app.main:app` under uvicorn. Public surface: `/health` (unchanged contract), the additive `/health/live` and `/health/ready` probes, `/widget.js`, `/chat/{website_id}`, `/api/widget-config`, the chat/embed and auth routes, and the tenant admin API; the operator snapshot `GET /api/ops/status` answers 404 unless `OPS_STATUS_TOKEN` is set and then requires that header (V6-21). Multiple instances are assumed, so `RATE_LIMIT_BACKEND=redis` is mandatory and no request state lives in process memory. On shutdown (uvicorn's lifespan after the requests drain) the process closes the shared Redis client and disposes the database pool, so a rolling deploy hands its server-side slots back instead of leaving them to each side's timeout (V6-23).
- **Worker container**: `python -m site_gpt.app.worker`, no inbound path, consumes `queue:jobs` and runs the scheduler loops (`digest`, `retention`, `topic_clusters`, `sitemap_scan`, `insights`). It publishes a heartbeat every `WORKER_HEARTBEAT_INTERVAL_SECONDS` (TTL of three intervals) under both the legacy `ops:worker:heartbeat` and its own `ops:worker:heartbeat:<host>:<pid>` (V6-23), stamps `ops:queue:last_pop` on every consume and counts failed jobs in `ops:worker:job_failures`; those keys plus `LLEN queue:jobs` are what the alerts read (V6-21), and each worker's key ages out on its own, so a stopped worker is named while its peers stay fresh. A worker that never started, or whose key already expired, leaves nothing to name, so the deployment sets `OPS_EXPECTED_WORKERS`: the fresh-key count is compared with it and a lower count raises `worker.count_low` (critical) with the expected, live and missing counts. 0 (the default) leaves the check off, because the app cannot see its own replica count and a guessed expectation would either page a single-worker deployment or hide a dead worker; the number has to change with the worker count. A stop signal (SIGTERM on a deploy, SIGINT) sets one event: the consumer stops popping, finishes the job it already popped, cancels the scheduler loops, closes Redis and the database pool and writes `worker.stopped` (V6-23). The heartbeat key is deliberately left to expire, so a planned stop and a crash look the same to the alert. Its delivery guarantees are the subject of V6-20 and are set by [Recorded decision D9](preflight-v6.md#recorded-decision-d9).
- **PostgreSQL with pgvector**: private network only. Schema is applied out of band with `uv run alembic upgrade head`; the chain is linear with head `0b22b30bf930`. Every process opens its own bounded pool — `DB_POOL_SIZE` idle connections plus at most `DB_MAX_OVERFLOW` under a burst, with `DB_POOL_TIMEOUT_SECONDS` to wait for one and `DB_POOL_RECYCLE_SECONDS` to drop a connection a proxy or failover killed, plus a pre-ping — so the deployment's worst case is processes × (pool + overflow): two API replicas and one worker at the defaults is 30 connections and must stay under the database's `max_connections` with room for migrations and an operator shell (V6-23). The pool is disposed at shutdown, so a rolling deploy does not leave backends for the server to time out.
- **Redis**: private network only; queue, rate limiter, quota counters, inbox pub/sub and presence leases. `queue:jobs` is a plain list with no copy anywhere else, so the deployment must keep it: `maxmemory-policy noeviction` (any `allkeys`/`volatile` policy may evict queued work when the instance reaches `maxmemory`) and persistence across a restart (`appendonly yes`, or a non-empty `save` schedule). The app cannot choose those settings, so it reads them: one `CONFIG GET <name>` each for `maxmemory-policy`, `appendonly` and `save` — one name per call, because Redis before 7 rejects a multi-name read and the check would then be permanently `ok: false` instead of classifying — backs `redis.durability` in `/api/ops/status`, and a readable-but-unsafe set raises `redis.durability_unsafe` (V6-23). Managed Redis commonly refuses `CONFIG`, which is reported as `ok: false` — unknown, never safe — and has to be verified against the provider's console. Every command is bounded by `REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS`/`REDIS_SOCKET_TIMEOUT_SECONDS`, with `REDIS_HEALTH_CHECK_INTERVAL_SECONDS` replacing a pooled connection the server dropped, so a hung Redis fails a request (or a job-loop iteration) instead of pinning the process; the socket timeout must outlive `INBOX_STREAM_HEARTBEAT_SECONDS`, which the production validator enforces because an idle SSE read waits that long on purpose.
- **Admin SPA**: `frontend/dist` on a CDN, with `VITE_BACKEND_URL` baked at build time to the API origin. `index.html` is not cached across releases.
- **Object storage**: the target for uploaded bytes, and the adapter for it now exists. `services/storage.py` is the one place that knows where a file lives: `api/upload.py` writes through it, `worker.py` reads an attachment's bytes back through it to extract the text, `services/retention.py` deletes through it, and `api/extra_document.py` deletes through it when an attachment is removed. The backend is chosen once, at boot, by `STORAGE_BACKEND`: `s3` (an S3-compatible endpoint — AWS S3, MinIO, rustFS) or `local` (the host's own `uploads/` directory, the development default and the rehearsal's stand-in). `APP_ENV=production` refuses the local backend unless `ALLOW_LOCAL_UPLOAD_STORAGE=true` says the deployment stands in for the bucket, because one host's disk is not shared between replicas and is not what D2 approved. The keys are the flat, uuid-named object names `attachments.file_url` has always held, so no migration was needed and no row changed shape; a key that would escape the store is refused, never repaired. V6-13 still restricts uploads to tenant admins and the D6 format list, and the residual "no scanner" (R9) is unchanged.

**Telemetry scope (V6-21).** The signals are per process, not aggregate. The 5xx rate has two views since V6-23: every replica's access middleware writes bucketed counters into Redis (`ops:api:requests:<bucket>`, `ops:api:errors:<bucket>`), the snapshot sums the buckets covering the window and the alert reads that sum with `source: "fleet"`; the in-process window stays as this instance's detail and is the labelled `source: "instance"` fallback while Redis is down. `/api/ops/status` is still answered by whichever instance the caller reaches, so the `worker.*` signals and the instance detail belong to that process. The worker keys are one document and one pop timestamp, overwritten by every heartbeat and every consume, so they prove that *a* worker is alive and that the queue is being drained — not how many workers exist or which one is stuck; only the queue depth is shared, because `queue:jobs` is one list. `scripts/ops_status.py` therefore proves the instance it reached serves, reaches the database, and sees a fresh heartbeat and a draining queue; it does not prove fleet-wide error rate or per-replica/per-worker health. The fleet rate is Redis-side counters now rather than a vendor collector, and `scripts/ops_status.py` covers every replica listed in `OPS_STATUS_URLS` (exiting the worst result) rather than one arbitrary instance; the per-worker heartbeat keys name a stopped worker, and `OPS_EXPECTED_WORKERS` covers the one that never started or whose key already expired (its counts are the roster's, so a deployment that changes its worker count must change the number), and what the ingress itself returned remains V6-23/V6-40 work, and one blind spot no counter can close from inside remains: a 5xx the ingress returns because it has no healthy upstream never reaches an API process, so neither the in-memory window nor a Redis aggregate can see it and V6-23 must pick the ingress/CDN source for that signal. **Unset token:** with `OPS_STATUS_TOKEN` empty the route is absent (404) in every environment, and that is the chosen fail-closed answer — it exposes nothing, so the production validator does not refuse to boot over it; instead a production boot logs one `config.ops_status_disabled` warning, which is the only signal that the deployment has no alert path. Set the token on the host and run `scripts/ops_status.py` from a cron or external monitor; the deployment is otherwise blind to worker and queue state. The options for that fleet view, the recommendation and the evidence still owed to staging are recorded in [`plans/PLAN_V6.md`](../plans/PLAN_V6.md) under V6-23.

## 2. Network boundaries

| Surface | Reachability | Notes |
|---|---|---|
| API origin | Public | Serves the widget, hosted chat page and tenant API; required from customer sites. |
| Admin SPA origin | Public (authenticated UI) | No API data is served statically; auth is the JWT bearer flow. |
| `/api/platform` | Public route, 404 | `PLATFORM_CONSOLE_ENABLED=false` per D5, and `APP_ENV=production` refuses to boot with it on (V6-11), so no operator exposure this launch. |
| PostgreSQL / Redis / object storage | Private network only | No public listener; credentials in the deployment secret store. |
| Worker | No ingress | Reached only through Redis and the database. |
| Stripe webhook | Not present | Track B only; billing off. |

## 3. Data flows worth reviewing

- **Chat**: browser → API → pgvector search over `embeddings` joined to `documents`/`extra_documents` → provider call → stored `chat_messages`. Transcripts are the highest-sensitivity product data; they must not reach logs (D8) or support tooling (D11 residual R10).
- **Ingest**: admin/upload or sitemap → `documents` + `attachments` → `queue:jobs` → worker parses and embeds → rows. A crash between `BRPOP` and commit can lose a job today (R5).
- **Uploads**: admin browser → API (the D6 format allowlist and the 20 MB ceiling, checked before a byte is written) → object storage through the storage adapter → the `attachments` row → `queue:jobs` → the worker reads the object back and embeds the extracted text. The bytes never pass through a shared volume and no route serves them; a key is a uuid-named object name, so access is mediated by the row and the company it belongs to.
- **Inbox/SSE**: Redis pub/sub and presence leases; agent console uses a `fetch()` stream because `EventSource` cannot send `Authorization`.
- **Privacy**: export and erasure are company-scoped API routes; erasure runs in one transaction through `services.conversations.erase_session`; backups retain deleted data until the 30-day backup expiry (D7).
- **Providers**: LLM/embedding/SMTP receive only the data their calls require; no raw keys in logs (D8), keys from the secret store (D4).

## 4. Deploy, migration and rollback

- **Artifact**: one immutable build per release, promoted from staging; API and worker are separate deploy units from the same commit.
- **Deploy order**: migrate (expand-only), then worker, then API, then SPA; readiness is `/health/ready` (503 only without the database; Redis is reported as `degraded` on a 200 because the API still serves), liveness is `/health/live` (no dependency check, so a degraded process is not restarted in a crash loop), and `/health` keeps its original contract for existing checks.
- **Migrations**: must be backward compatible for one release (expand now, contract later), because API and worker can run different versions during a rolling deploy.
- **Rollback**: redeploy the previous artifact and fix the schema forward. `alembic downgrade` is **not** the rollback path because M11/M12 downgrades discard billing and operator state. A restore from backup is the catastrophic path and loses everything after the 24h RPO point.
- **Untested today**: there is no managed staging environment, so nothing here has been exercised as deployed. What does exist is a local rehearsal: `scripts/gate_v6_2g/gate.py` runs the V6-2G checklist on disposable infrastructure (recorded 2026-11-26: 11 passed, 3 blocked — items 6, 8 and 12 still need a real stop/restart and a named ingress) and item 11's mutation half on its own throwaway Redis. The deployment manifests in `deploy/` have been run as a stack on one host — PostgreSQL, Redis, an S3-compatible object store, the API, the worker and an ingress — which is how the missing `proxy_pass` was found, and the object-store path in it is the same code the managed bucket will run. That exercises code paths, not this topology; V6-40/V6-42/V6-44 must produce the deployment evidence, and this document is the target, not proof.

## 5. Threat-model classification

| Risk | Classification | Why | Closing task / expiry |
|---|---|---|---|
| R1 secure boot | fix-before-launch | Known JWT fallback and `*` CORS are exploitable defaults | V6-10 |
| R2 operator security | mitigated by keeping the console off | No MFA/SSO or operator network; console 404, refused at production boot, host/proxy-independent, disable/recovery exercise recorded | V6-11 (partial: console-off scope only); review 2027-02-28 |
| R3 unapproved paid launch | mitigated | Track A chosen; billing and console off | V6-6G stays closed |
| R4 operational ownership | fix-before-launch | Owners/objectives now named; restore and incident rehearsals missing | V6-42/V6-43 |
| R5 background job loss | fix-before-launch | Destructive `BRPOP`, no ack/visibility timeout; the Redis settings that can delete `queue:jobs` (eviction policy, persistence) are read and alerted, and unreadable ones are reported as unknown (V6-23) | V6-20 — [Recorded decision D9](preflight-v6.md#recorded-decision-d9) |
| R6 health/telemetry | fix-before-launch | Structured JSON logs with request/job ids and central redaction are in (V6-22); the liveness/readiness split, worker heartbeat, queue depth/age and the D8 alert set are implemented (V6-21) and the fault injection those alerts are judged by has run only on disposable replicas the local V6-2G gate started (stopped worker, 101-deep backlog, closed database and Redis ports, forced 5xx), never on a deployed staging environment; the API error window is fleet-wide (Redis buckets) and the heartbeat is per worker, but no alert has seen a fault on real infrastructure and the ingress-returned 5xx is still unwatched (see §1 Telemetry scope) | V6-21 (staging half in V6-40; fleet aggregation in V6-23/V6-40) |
| R7 regression coverage | fix-before-launch | No CI or browser runner | V6-30/V6-32 — [Recorded decision D10](preflight-v6.md#recorded-decision-d10) |
| R8 data protection ops | fix-before-launch | Backups/restore and private networking unverified | V6-42 |
| R9 uploads unscanned | accept-with-owner-and-expiry | Admin-only, format/size limited, no scanner | 2027-02-28 |
| R10 tenant audit | mitigate | Only platform audit exists; support access unaudited | 2027-02-28 |
| R11 session revocation | mitigate | Deactivation/deletion immediate; no single-session revoke | 2027-02-28 |
| R12 embed boundary | accept-with-owner-and-expiry | K18 accepted; compat token modes | 2027-02-28 |

## 6. Prerequisites before this topology can serve the launch cohort

1. **Object-storage adapter** for uploads — **landed (V6-40)**: `services/storage.py` with an S3-compatible backend, the local backend as the development default, and the upload volume removed from both deployment files. What is still open is the *managed* side: a real bucket, its credentials in the secret store and a bucket-level backup — and the staging evidence for the whole task.
2. **Production-config validator** that fails closed on the D4 required set — V6-10.
3. **Upload restriction** to admins with format and size limits — V6-13.
4. **Job delivery contract** (ack/visibility timeout, retry, dead-letter) — V6-20 after [Recorded decision D9](preflight-v6.md#recorded-decision-d9).
5. **Telemetry and alerts** per D8 — V6-21/V6-22.
6. **CI + browser acceptance** per [Recorded decision D10](preflight-v6.md#recorded-decision-d10) — V6-30/V6-32.
7. **Deploy/rollback runbook, backup and restore rehearsal, incident runbook** — V6-40/V6-42/V6-43.
8. **Approved public copy** (no price, SLA or certification claim) — V6-41.
