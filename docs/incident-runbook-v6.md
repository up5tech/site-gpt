# V6 incident, rollback and recovery runbook (Track A)

| | |
|---|---|
| Status | **Written 2026-12-05 from the shipped code. The tabletop has NOT been held** — see [§11](#11-tabletop-record). V6-43's Done-when requires a tabletop/rehearsal with named participants and findings closed or tracked, so this task stays unticked until that happens. |
| Scope | **Track A only**: hosted core, `BILLING_ENABLED=false`, `PLATFORM_CONSOLE_ENABLED=false` (D1). The Stripe webhook/billing incident is written for a future Track B and is **not** part of this launch — see [§10](#10-track-b-only-stripe-and-billing). |
| Owner | **Jacky** — repository owner, recorded as the single approver for all roles (product, infrastructure, security, privacy, engineering, support) in [`docs/preflight-v6.md`](preflight-v6.md) → Recorded decisions. |
| Support contact | `tdhungit@gmail.com`, Mon–Fri 09:00–17:00 ICT, acknowledgement within 1 business day, **no resolution commitment** (D11). |
| Related | [`docs/deployment-v6.md`](deployment-v6.md) (deploy/rollback), [`docs/backup-restore-v6.md`](backup-restore-v6.md) (restore), [`docs/privacy-and-support-v6.md`](privacy-and-support-v6.md) (data incidents), [`docs/security.md`](security.md) (controls), [`docs/worker-delivery.md`](worker-delivery.md) (job delivery). |

---

## 0. How to use this runbook

Each scenario below has the same shape:

**Symptoms → Diagnosis → Action → Verification → Escalation.**

Two rules hold throughout:

1. **A customer-visible impact is a support matter even when the fix is technical.**
   If a visitor or a tenant can see the symptom, contact `tdhungit@gmail.com` with
   what is broken and when it started — the acknowledgement promise is one business
   day, and the absence of a resolution commitment is not a reason to stay silent.
2. **Never resolve an incident by pointing a destructive script at a database you
   care about.** Every script in this repository that drops a database refuses any
   name outside its own disposable prefix, before it connects
   (`scripts/db_guard.py::require_disposable`). If a script refuses, that refusal is
   the control working: pick the disposable name it names, not the real one.

**Operator tools used below** (all read-only unless stated):

| Tool | What it does | Notes |
|---|---|---|
| `scripts/ops_status.py` | Fetches `GET /api/ops/status` and exits non-zero on an alert | Needs `OPS_STATUS_TOKEN`; `OPS_STATUS_URLS` checks every replica and exits on the worst result |
| `GET /health` | Original contract: `{"status","db","redis","rate_limiter"}` | Always answers 200; `status` flips to `degraded` |
| `GET /health/live` | `200 {"status":"alive"}` without touching any dependency | Use this for the orchestrator's liveness probe |
| `GET /health/ready` | 503 only when the **database** is unreachable; Redis degradation is a 200 | Use this for readiness |
| `scripts/jobs.py dead\|replay\|recipients\|replay-recipient` | Job-queue and digest-recipient inspection and replay | Every replay needs `--actor`; a recipient replay also needs `--reason` |
| `scripts/platform_owner.py grant\|revoke\|list` | Operator grants, out of band | No HTTP route grants or revokes an operator |
| `scripts/exercise_platform_disable.py` | Emergency disable/recovery exercise | 15/15 checks on its own throwaway database |

## 1. API outage

**Symptoms.** `GET /health/live` fails or times out; the ingress returns 502/503; the
public site and the widget fail.

**Diagnosis.**

```bash
curl -sS -o /dev/null -w '%{http_code}\n' https://<api-origin>/health/live
curl -sS https://<api-origin>/health          # db / redis / rate_limiter
OPS_STATUS_TOKEN=... python3 scripts/ops_status.py
```

Read the JSON: `db:false` points at [§2](#2-database-outage), `redis:false` at
[§3](#3-redis-outage), both healthy with a non-200 liveness points at the process or
the ingress.

**Action.**

1. Check the container/process state and its logs — every line is one JSON event, so
   filter on `"level":"ERROR"`. The request id (`request_id`) correlates a 5xx with
   the handler's own events.
2. If the process is up but unhealthy, restart it. A rolling deploy's stop is
   graceful: the process finishes the job it popped and closes Redis and the pool.
3. If it will not start, look for the boot refusal: with `APP_ENV=production` the
   validator names the unsafe settings and exits. It reports **setting names only**,
   never values.
4. If the image is the problem, roll back to the previous artifact — [§9](#9-rollback).

**Verification.** `/health/live` answers 200; `/health` shows `db:true` and
`redis:true`; `scripts/ops_status.py` exits 0; a login and a chat request succeed.

**Escalation.** If the outage is customer-visible, email `tdhungit@gmail.com` with
the start time and the symptoms.

## 2. Database outage

**Symptoms.** `/health/ready` answers **503** with `{"status":"not_ready","db":false}`;
`/health` shows `db:false` and `status:"degraded"`; every write fails.

**Diagnosis.**

```bash
curl -sS -o /dev/null -w '%{http_code}\n' https://<api-origin>/health/ready
curl -sS https://<api-origin>/health
```

`/health/ready` returns 503 **only** for the database — a Redis problem is a 200 with
`"redis":false`, because the API still serves with the limiter failing open. That
distinction is the first thing to establish.

**Action.**

1. Check the managed PostgreSQL's own status and the application's connectivity to it.
2. The pool is bounded and self-recovering: `DB_POOL_TIMEOUT_SECONDS` bounds the wait
   for a connection and `DB_POOL_RECYCLE_SECONDS` drops a connection a failover
   killed. A failover therefore recovers on its own within those windows; there is
   nothing to restart unless the pool ceiling is exhausted.
3. If the database is unreachable and the deployment's `max_connections` is too low
   for processes × (pool + overflow), reduce the pool before adding capacity.
4. **Do not** run a migration while the database is unhealthy.

**Verification.** `/health/ready` returns 200 again; `scripts/ops_status.py` shows no
`api.database_unreachable`; a write succeeds.

**Escalation.** Email the support address if the outage is customer-visible. A
database outage is the most likely cause of data loss — see [§5](#5-data-incident).

## 3. Redis outage

**Symptoms.** `/health` shows `redis:false` and `status:"degraded"`; `/health/ready`
still returns **200**; the rate limiter fails open; background jobs stop being
consumed; the inbox's live stream and presence stop.

**Diagnosis.**

```bash
curl -sS https://<api-origin>/health
OPS_STATUS_TOKEN=... python3 scripts/ops_status.py
```

The alerts to look for are `api.redis_unreachable` and `redis.durability_unsafe` (the
latter means the instance's `maxmemory-policy` or persistence is not what the
deployment requires — see the note below).

**Action.**

1. Every Redis command is bounded by `REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS` and
   `REDIS_SOCKET_TIMEOUT_SECONDS`, so a hung Redis fails a request instead of
   pinning the process. The socket timeout must be **longer** than
   `INBOX_STREAM_HEARTBEAT_SECONDS`, which the production validator enforces.
2. The queue is a Redis list (`queue:jobs`) that is **not** copied anywhere else.
   `maxmemory-policy` must be `noeviction` — an `allkeys`/`volatile` policy may evict
   queued work — and the instance must persist across a restart. The app reads those
   three settings and raises `redis.durability_unsafe` when they are unsafe. A
   managed Redis commonly refuses `CONFIG`, which is reported as **unknown, never
   safe**, and has to be verified in the provider's console.
3. When Redis returns, the worker resumes consuming. Jobs that were queued during
   the outage are picked up from the list.

**Verification.** `/health` shows `redis:true`; `ops_status.py` exits 0; the queue
depth falls (`ops:queue:last_pop` advances); `worker.heartbeat_missing` clears.

**Escalation.** If queued work was lost (an eviction, a flush), the affected tenants
need re-ingesting — see the replay path in [§4](#4-worker-backlog-or-a-stuck-worker).

## 4. Worker backlog or a stuck worker

**Symptoms.** `queue.depth_high` or `queue.age_high`; `worker.heartbeat_missing`,
`worker.heartbeat_stale` or `worker.count_low`; conversations stop being answered.

**Diagnosis.**

```bash
OPS_STATUS_TOKEN=... python3 scripts/ops_status.py
uv run python scripts/jobs.py dead --limit 20
```

The status snapshot counts the job queue by live state, shows the newest stopped rows
with their attempt and stop time, the oldest queued and stopped ages, and the rows
`processing` past their lease.

**Action.**

1. **A stopped worker** is named by its own heartbeat key
   (`ops:worker:heartbeat:<host>:<pid>`, TTL of three intervals). `worker.count_low`
   compares the fresh-key count with `OPS_EXPECTED_WORKERS` — a deployment that
   changes its worker count must change that number.
2. **An expired lease** (`queue.lease_expired`) means a worker died holding a job.
   The reaper returns the row to `queued`; the handler is idempotent per job type
   (see [`docs/worker-delivery.md`](worker-delivery.md)).
3. **A dead row** stopped without settling. Inspect and replay it:

   ```bash
   uv run python scripts/jobs.py dead --limit 20
   uv run python scripts/jobs.py replay --job-id <row-id> --actor "<operator>"
   ```

   A replay **keeps** the attempt count and raises the attempt ceiling by one; it
   never resets it to zero. It writes one `platform_audit_logs` row. `--actor` is
   required.
4. **A digest recipient** stuck in `sending` is an operator task, never an automatic
   resend (a `sending` row may mean the mail server already accepted the message):

   ```bash
   uv run python scripts/jobs.py recipients --state sending --older-than 1h
   uv run python scripts/jobs.py recipients --state dead --limit 50
   uv run python scripts/jobs.py replay-recipient --row-id <id> \
       --actor "<operator>" --reason "<why>"
   ```

   `--actor` **and** `--reason` are required for every recipient replay, and the
   reason is written to the audit log.

**Verification.** `ops_status.py` exits 0; the queue depth falls; `jobs.py dead`
lists nothing that should be running.

**Escalation.** If a tenant's digest was lost or stranded, the support address is the
contact — the replay mails a customer, so it is an operator action, not a tenant one.

## 5. Data incident

**Symptoms.** Personal data reached the wrong place; a tenant reports exposure or
erasure they did not request; an upload or a transcript is wrong.

**Diagnosis.** Establish the scope first:

```bash
# what the audit trail says, company-scoped (admin only)
curl -sS -H "Authorization: Bearer <admin-jwt>" \
     "https://<api-origin>/api/audit?limit=100"

# what is held for one company
curl -sS -H "Authorization: Bearer <admin-jwt>" \
     "https://<api-origin>/api/privacy/export"
```

**Action.**

1. **Contain.** Revoke the access that caused it — a session, an API key, an operator
   grant. [§9.3](#93-credential-compromise) has the exact commands.
2. **Erase.** A tenant administrator can erase a conversation or a contact from the
   console, or export and then erase programmatically. Both are company-scoped: a
   foreign `website_id` is a 404, not a 403, so an erasure cannot reach another
   tenant's data.
3. **Backups are not erased by the erasure.** Deleted data stays inside a backup until
   the 30-day backup expiry. That fact belongs in the customer answer — see
   [`docs/privacy-and-support-v6.md`](privacy-and-support-v6.md) §1.
4. **Record.** Every audited tenant action (user create/role/status/delete, password
   change, API-key issue/revoke, settings and model changes, export, erasure, an
   applied retention purge) writes a `tenant_audit_logs` row with a redacted detail.
   The tenant trail covers the admin routes; **support-side access outside those
   routes is not audited** — a recorded residual (R10).

**Verification.** The export no longer lists the erased data; the audit row for the
erasure exists; the access that caused it no longer works.

**Escalation.** The privacy owner (Jacky) owns the data incident. Customer contact
goes to `tdhungit@gmail.com` with the acknowledged facts only — never the transcript
of what happened.

## 6. Provider outage or a cost anomaly

**Symptoms.** Chat answers fail or slow down while the API is healthy; a provider
invoice spikes; the embedding dimension and the column disagree.

**Diagnosis.**

```bash
# the provider's own error is logged as a category, never as a payload
grep '"event":"rag.ask_stream"' <log-dir>/*.log | tail -20
OPS_STATUS_TOKEN=... python3 scripts/ops_status.py
```

A provider failure is absorbed by the job that hit it: `ingest`, `topic_clusters`
and `insights` record the failure and settle the row rather than crashing the
worker, so a provider outage shows up as **jobs settling with failures**, not as a
down API. Check the job queue for the failure count (`worker.job_failures`) and the
dead rows (`uv run python scripts/jobs.py dead --limit 20`).

**Action.**

1. **A provider outage** is usually the provider's problem, not the deployment's.
   Confirm the failure is uniform across tenants before changing anything.
2. **A cost anomaly** — a sharp rise in spend for a chat or embedding provider —
   is acted on by *reducing usage*, not by chasing the spike:
   - lower the tenant's `daily_message_limit` / `session_message_limit` (the
     stricter of the tenant's setting and the plan ceiling wins, so lowering the
     tenant's setting always lowers the effective limit);
   - turn the per-company digest off for the tenants driving it
     (`digest_enabled`);
   - turn `conversation_insights_enabled` off for a tenant — it is the most
     expensive optional background job, and it is **off by default**;
   - disable `topic_clustering_enabled` for a tenant — also **off by default**.
   Every one of these is a per-company setting changed in Settings; none of them
   requires a deployment.
3. **Do not change `EMBEDDING_DIMENSIONS`** to work around a provider mismatch.
   The embedding model's output dimension must match the column, and changing it
   requires an Alembic migration **and a re-ingest** of every tenant's content.
   A provider that changed its output dimension is a reason to change the
   provider, not the dimension.

**Verification.** The failure count stops rising; the queue depth falls again; the
tenant's message limit is in force; the spend curve flattens.

**Escalation.** A provider outage that lasts a business day is a support matter:
email `tdhungit@gmail.com` with the affected tenants and the start time.

## 7. Bad migration

**Symptoms.** The API or worker fails to start or errors immediately after a
deploy; `alembic_version` is not the expected revision; a column or table is
missing.

**Diagnosis.**

```bash
uv run alembic current
uv run alembic heads
curl -sS https://<api-origin>/health/live
```

A start-up failure with `APP_ENV=production` names the unsafe settings; a schema
failure shows up as a query error in the log's `"error_type"`.

**Action.**

1. **Roll the application back to the previous artifact** and fix the schema
   **forward**. `alembic downgrade` is **not** the rollback path — the M11/M12
   downgrades discard billing and operator state (see [§9.1](#91-application-rollback)).
2. Write the corrective migration as an **expand**, not a contract: add the new
   shape, backfill, and let the code read both. A migration that breaks the
   previous artifact cannot be rolled back by redeploying, because the old code
   would then read a schema it does not understand.
3. If the migration itself did not apply, an empty database → head and a
   previous-head → head upgrade are both covered by
   `scripts/v6_31/ci_migrations.py`; run it before shipping the next migration.
4. If the data is wrong rather than the schema, use a **restore** — [§9.2](#92-catastrophic-recovery-restore-from-backup) —
   not a hand-written `UPDATE` against production.

**Verification.** `alembic current` equals the single head; the API boots;
`/health/ready` is 200; the affected tenant's data is intact.

**Escalation.** A migration that reaches production broken is a release-blocking
defect: record it against the release, and hold the next deploy until the
expand/contract rule is re-checked.

## 8. Upload issue

**Symptoms.** An upload is refused, stalls, or its content does not appear in the
answers; the `uploads/` volume fills up.

**Diagnosis.**

```bash
# what the API answered (the detail names the reason)
grep '"event":"upload' <log-dir>/*.log | tail -20
df -h <uploads-volume>       # the volume, not the container's writable layer
```

**Action.**

1. **A refused upload** is usually the policy, not a fault: under D6 uploads are
   **admin-only** (a `user` or `manager` gets 403 before any fetch or write) and
   accept only the parser-supported formats — PDF, DOCX, PPTX, TXT, Markdown and
   HTML — with a **20 MB** ceiling (`MAX_UPLOAD_BYTES`). A `.csv`, a `.json`, an
   archive and an extensionless file are refused by design, and nothing is written
   when they are.
2. **A remote import** (`/url`, `/youtube`, `/notion`, `/google-drive`) fetches the
   bytes first and checks the format on the **fetched** name, so a link to an
   unsupported type is refused the same way.
3. **A store that fills up** is a capacity problem, not a bug: the uploaded bytes
   live in the object store (V6-40), the bucket has its own quota and its own
   cost, and an expired upload loses its row, its object, its extracted text
   and its embeddings together under the company's `retention_days` policy.
4. **There is no malware scanner.** A file can reach a parser and its extracted
   text (a recorded residual owned to 2027-02-28). If a suspicious file is reported,
   delete the attachment row and its object, and tell the tenant not to re-upload it
   until the scanner question is settled.
5. **The uploaded bytes live in object storage** (`services/storage.py`), so a
   deployment loses them only if the bucket does. The bucket's own copy is
   part of the restore procedure
   ([`docs/backup-restore-v6.md`](backup-restore-v6.md)), and an unreachable
   bucket makes **uploads fail** (the API answers 5xx) while everything else
   keeps working — the store is only on the upload, ingest and purge paths.

**Verification.** A supported file under 20 MB uploads successfully as an admin; an
unsupported format is refused with 400 and leaves no row and no file; the answers
reflect the ingested content.

**Escalation.** A tenant blocked from uploading is a support matter — email
`tdhungit@gmail.com` with the file's format and size.

## 9. Rollback

### 9.1 Application rollback

**Symptoms.** A regression that the previous artifact does not have.

**Action.**

1. Redeploy the **previous artifact** — the same commit that was verified before.
2. **Do not run `alembic downgrade`.** It is not the rollback path: the M11/M12
   downgrades discard billing and operator state. Roll the application back and fix
   the schema **forward**.
3. Migrations must be backward compatible for one release (expand now, contract
   later), because the API and the worker can run different versions during a
   rolling deploy. If a migration was not written that way, that is a release-blocking
   defect, not something to undo at incident time.
4. Deploy order for the rolled-back version: worker, then API, then SPA.

**Verification.** `/health/ready` is 200 on the new instances; `ops_status.py` exits
0; the symptom is gone.

### 9.2 Catastrophic recovery (restore from backup)

**Symptoms.** Data loss, corruption, or a database that cannot be trusted.

**Action.** Follow [`docs/backup-restore-v6.md`](backup-restore-v6.md) exactly:
restore to **isolated staging first**, verify, then cut over. A restore loses
everything written after the recovery point — the approved **RPO is 24h** and the
**RTO is 8h**, and a restore is the path that spends both.

**Verification.** The restored database is at the single Alembic head; row counts and
upload-to-row consistency are verified **before** any cutover.

### 9.3 Credential compromise

**Symptoms.** A leaked password, API key, JWT signing key, integration token or
operator grant.

**Action**, in order of blast radius:

| Credential | Tool | Effect |
|---|---|---|
| A tenant API key | Revoke it in the console (admin only) | Immediate — the key stops working on its next request |
| A tenant session | Deactivate or delete that user | Immediate — the account's JWTs are refused on its next request |
| The **JWT signing key** | Rotate `JWT_SECRET_KEY` | Ends **every** tenant's JWTs at once; API keys and K4 widget session tokens are unaffected |
| An integration token | Remove the integration in the console | That source stops syncing |
| An **operator grant** | `uv run python scripts/platform_owner.py revoke --user-id <id>` | Immediate — `require_platform_owner` re-reads the grant on every request |

```bash
uv run python scripts/platform_owner.py list
uv run python scripts/platform_owner.py revoke --user-id <id>
```

**Verification.** The compromised credential fails; unaffected tenants still work;
`ops_status.py` is clean.

**Note the boundary.** There is **no per-session revocation** and no invalidation on
password reset — deactivation, user deletion and a signing-key rotation are the
incident tools, and the 24-hour token lifetime is the bound on a stolen token
(D13/R11, deferred to 2027-02-28). A lost factor cannot strand a tenant because
there is no second factor to lose.

## 10. Track B only: Stripe and billing

**Out of scope for this launch.** Track A runs with `BILLING_ENABLED=false` and
`PLATFORM_CONSOLE_ENABLED=false` (D1, D5); there is no Stripe credential, no
webhook endpoint and no billing state. **This section is written for a future,
separately approved Track B and must not be rehearsed as part of the Track A
tabletop.**

When Track B is approved, the incident is handled through
[`docs/billing.md`](billing.md): only a **verified** Stripe event updates the
mirrored subscription state, webhooks are verified by signature and are idempotent
and order-guarded, and refunds, disputes, reconciliation and webhook failures have a
named Stripe operational owner. The full Track B checklist is
[`plans/PLAN_V5.md`](../plans/PLAN_V5.md) and gate V6-6G.

**Do not enable billing to test an incident.** Turning the flag on is a
separately authorized staged change with monitoring, abort thresholds and a rollback
owner — never a diagnostic step.

## 11. Tabletop record

**The tabletop has NOT been held.** V6-43's Done-when is "a tabletop/rehearsal is
completed with named participants and findings closed or tracked", so this task
stays unticked until the session below has happened and its findings are recorded.

**Participants (by role).** The repository owner Jacky holds every role recorded in
[`docs/preflight-v6.md`](preflight-v6.md) → Recorded decisions — product,
infrastructure, security, privacy, engineering and support. A single-person tabletop
is recorded as such and is **not** independent review. If a second person is
available, the operator and the privacy owner should be different people.

**Scenarios to walk, in this order** (they build on each other):

1. The API is unreachable for 20 minutes. Who notices first — the alert, a customer,
   or the owner? What is said to the customer, and within what window?
2. The database is unreachable. `/health/ready` answers 503 and `/health` answers
   `degraded`. Who reads that, and what is the first action?
3. Redis is unreachable. The queue stops draining. What happens to a job that was
   queued five minutes earlier, and who finds out?
4. A worker dies holding a job. Walk the lease expiry, the reaper, and the replay
   with `--actor`.
5. A digest recipient is stuck in `sending`. Walk `jobs.py recipients` and
   `replay-recipient`, and confirm nobody resends it automatically.
6. A tenant reports that another tenant saw their conversation. Walk containment,
   erasure, the audit trail and the backup caveat.
7. An API key is leaked. Walk revocation and confirm what is unaffected.
8. A migration is applied and turns out to be wrong. Walk the no-downgrade rule and
   the forward fix.
9. The queue is 10,000 deep after an outage. Walk backlog recovery and decide the
   abort threshold for a customer answer.
10. A provider's cost spikes. Walk the cost-anomaly check and the decision to
    disable a feature.

**Agenda.** 60 minutes: 10 minutes to walk the runbook as written, 30 minutes on the
scenarios, 20 minutes to record findings.

**Findings template.** For each finding: the scenario number, what the runbook said,
what actually happened, the severity, the owner, and either the fix or an expiry
date. A finding with no owner and no expiry is not a finding, it is a note.

**Before launch.** The tabletop must be held, its findings closed or tracked with
owners and dates, and the result pasted into this section. Until then this section
records that the runbook is **written but untested by people**.

## 12. Who may do what

| Action | Who | Tool |
|---|---|---|
| Deploy from a passing CI run | **The operator named at signature, and no one else** (D10 §5) | The deployment's own mechanism — a manual step, never an automatic one |
| Disable a feature flag | The operator | The deployment's configuration (e.g. `PLATFORM_CONSOLE_ENABLED=false`) |
| Revoke an operator grant | The operator, out of band | `scripts/platform_owner.py revoke` |
| Replay a job or a digest recipient | The operator | `scripts/jobs.py replay` / `replay-recipient` — `--actor` (and `--reason`) recorded |
| Run the retention purge | A company administrator | `POST /api/privacy/retention` (preview first with `dry_run`) |
| Restore from backup | The operator | [`docs/backup-restore-v6.md`](backup-restore-v6.md) |
| Contact a customer | **The support owner** — `tdhungit@gmail.com`, Mon–Fri 09:00–17:00 ICT, acknowledgement within 1 business day (D11) | Email |
| Decide a data incident | **The privacy owner** — Jacky | Email |
| Authorize a live launch | The launch owner, by a recorded GO | [`plans/PLAN_V6.md`](../plans/PLAN_V6.md) → V6-52 |

**One approval, one person.** The owner holds all of these roles. That is recorded as
a single-approver limitation in the risk register, not as independent review.
