# V6 staging rehearsal — the checklist, the expected results and the sign-off

| | |
|---|---|
| Task | **V6-50 · End-to-end staging rehearsal** — `L`, depends on V6-3G/V6-4G |
| Status | **The instrument exists; the run has not happened.** The runner and this checklist are implemented and tested (`scripts/v6_50/rehearse_staging.py`, `tests/test_v6_50_staging_rehearsal.py`). The task stays **unticked** because the managed staging environment does not exist yet, so no run has produced a signed record. |
| Track | **A** — hosted core, `BILLING_ENABLED=false`, `PLATFORM_CONSOLE_ENABLED=false` |
| Runner | [`scripts/v6_50/rehearse_staging.py`](../scripts/v6_50/rehearse_staging.py) and its [README](../scripts/v6_50/README.md) |
| Operator record | [`scripts/v6_50/operator_evidence.example.json`](../scripts/v6_50/operator_evidence.example.json) |
| Related | [`docs/deployment-v6.md`](deployment-v6.md) (the environment), [`docs/rollout-v6.md`](rollout-v6.md) (the thresholds and the rollback), [`docs/incident-runbook-v6.md`](incident-runbook-v6.md) (the procedures), [`docs/backup-restore-v6.md`](backup-restore-v6.md) (the restore), [`docs/risk-register-v6.md`](risk-register-v6.md) (R4, R7, R8), [`plans/PLAN_V6.md`](../plans/PLAN_V6.md) (the task) |

## 1. What this rehearsal is

The plan's wording: *exercise anonymous marketing, registration/login, tenant
creation, website/setup, content ingest, chat answer/citations, widget or
hosted page, admin settings, privacy export/erasure, retention preview, worker
restart/retry, alerting, restore and rollback; verify billing/platform remain
unavailable if Track A.*

This page is that list, written as **expected results** rather than as
actions, so the run can be checked against something written down in advance.
The runner drives the twenty-three steps a machine can observe and records the
four it cannot — a worker restart, an injected fault, a restore and a rollback
— from the operator's own signed record.

**Done when** (the plan's own words): *a clean staging run has signed expected
results, no critical/open-high defect, and no customer data or live card is
used.* The runner can satisfy the first two mechanically; the third is a rule
the runner enforces rather than a fact it can check afterwards.

## 2. What it needs

| Prerequisite | Where it comes from |
|---|---|
| A managed staging environment | [`docs/deployment-v6.md`](deployment-v6.md) §12 — the same stack, the same ingress, the managed PostgreSQL and Redis |
| The artifact under test | the digest-pinned image, and the SPA built with the staging API origin baked in |
| The operator token | `OPS_STATUS_TOKEN` from the staging profile — without it the operator-view step is *blocked*, not passed |
| The operator's own four records | the evidence file described in §5 |

The runner refuses to start unless `V6_50_CONFIRM=staging`, so it cannot be
pointed at production by accident. It refuses a non-reserved email domain, so
the account it creates cannot reach a real inbox.

## 3. The checklist — machine-verified steps

Each row is a step in `STEPS`; the expected result is what the runner asserts.

| Step | What it exercises | Expected result |
|---|---|---|
| `environment-identity` | the API is the product's own | `GET /api/public/config` answers 200 and carries only the display keys |
| `health-live` | liveness | `GET /health/live` answers 200 `{"status": "alive"}` without touching a dependency |
| `health-ready` | readiness | `GET /health/ready` answers 200 and the database is ready; a Redis outage is reported, not fatal |
| `health-contract` | the original contract | `GET /health` answers 200 with `status`, `db`, `redis` and `rate_limiter` |
| `public-config` | the anonymous public configuration | no key outside `status_message` and `support_email` |
| `public-shell` | anonymous marketing | the SPA origin answers 200 with an HTML document, when the request asks for HTML |
| `register` | registration | `POST /api/register` creates the tenant and answers 200 |
| `login` | sign-in | `POST /api/token` issues a bearer token |
| `tenant-current` | the tenant the console sees | `GET /api/companies/current` reads the rehearsal's own company |
| `website-create` | website setup | `POST /api/websites/` creates the website and answers its id |
| `website-page-add` | the page the crawl fetches | `POST /api/websites/{website_id}/pages` registers the page to crawl |
| `settings-roundtrip` | admin settings | `PUT /api/settings/` writes and `GET /api/settings/` reads the value back |
| `ingest-accepted` | content ingest | `POST /api/ingest` accepts the crawl and enqueues it |
| `session-token` | the widget session | `POST /api/session-token` mints a token for the rehearsal's session, **before** its first message |
| `chat-answer` | chat answer and citations | `POST /api/chat` answers with a non-empty answer and a `sources` list |
| `widget-asset` | the widget's script | `GET /widget.js` answers 200 as JavaScript carrying `ChatWidgetConfig` |
| `widget-config` | the widget's configuration | `GET /api/widget-config` answers 200 with the tenant's assistant name |
| `privacy-export` | privacy export | `GET /api/privacy/export` answers 200 with the website's records |
| `retention-preview` | retention preview | `POST /api/privacy/retention` with `dry_run` reports what a policy would delete and deletes nothing |
| `privacy-erasure` | privacy erasure | `DELETE /api/privacy/conversations/{session_id}` erases the session |
| `ops-status` | the operator view | `/api/ops/status` answers 401 without its token, 401 with a wrong one and 200 with the right one, with `Cache-Control: no-store` |
| `billing-off` | billing stays unavailable | the billing status reports `enabled: false` and every other billing route is 404 |
| `platform-off` | the console stays unavailable | every `/api/platform` route answers 404 |

Two of these can report `warn` rather than `pass`, and a warning is visible in
the report rather than hidden in it:

* **`health-ready`** warns when the database is ready but Redis is not — the API
  degrades rather than stops, and the alert path is the operator's job.
* **`chat-answer`** warns when the answer comes back without a citation,
  because the crawl had not landed a document yet; the retrieval path was then
  not exercised, and the operator's record has to cover it.
* **`ingest-accepted`** warns when the API answers 409 (an ingest was already
  running — the claim held) or 429 (the environment's rate limit answered).

Two of the steps are ordered deliberately, and the order is part of the
expected result:

* **`session-token` runs before `chat-answer`.** A session that already holds
  messages cannot be claimed afterwards — the route refuses it with 403, and
  rightly so: knowing a session id must never be enough to obtain its
  credential. The widget mints the token first, and so does the rehearsal.
* **`chat-answer` waits for the crawl.** The ingest is a background job, so the
  step polls `GET /api/documents/` until the crawl has produced a document (or
  `V6_50_CONTENT_TIMEOUT` seconds have passed) and reports how long it waited.
  A question asked before the content landed would measure nothing.

A **429 anywhere** means the journey was not exercised. It is a warning, not a
defect: the limiter is doing its job. Re-run from the same address later.

One half of the operator view's contract cannot be observed from outside while
a token is configured: the route answers **404** only when the deployment has
no `OPS_STATUS_TOKEN` at all, and **401** for a missing or wrong header when it
has one. The rehearsal asserts the 401 half and records the configuration fact
in the report; the 404 half belongs to the deployment's own configuration and
to the V6-10 production validator, which refuses a production boot without the
token.

## 4. The checklist — operator-verified steps

These four cannot be observed from outside, so the operator performs them and
records what happened. A missing record is **blocked**, never a pass.

### 4.1 `worker-restart-retry`

*Procedure:* [`docs/incident-runbook-v6.md`](incident-runbook-v6.md) §4 (worker
backlog or a stuck worker).

1. Note the queue state: `GET /api/ops/status` with the operator token, and
   `uv run python scripts/jobs.py recipients --state sending` if a digest
   recipient is stuck.
2. Restart the worker unit of the deployment.
3. Confirm the worker claims the queued work again: the queue depth falls and
   the job's row leaves `queued`.
4. Confirm a **failed** job is retried rather than dropped: the row's `attempt`
   grows, and it reaches `done` or `dead` — `uv run python scripts/jobs.py
   dead` lists the dead rows and `replay` returns one to `queued`.
5. Confirm the heartbeat returns in the operator snapshot.

*Expected:* the queued work is claimed again, the failed job is retried under
its own retry profile, the heartbeat comes back, and no row is lost.

### 4.2 `alerting-injection`

*Procedure:* the failure-injection checklist in
[`plans/PLAN_V6.md`](../plans/PLAN_V6.md) §6 (Wave 2, the V6-21/V6-23 staging
items) and the runbook's
[database outage](incident-runbook-v6.md#2-database-outage),
[Redis outage](incident-runbook-v6.md#3-redis-outage) and
[API outage](incident-runbook-v6.md#1-api-outage) sections.

1. Stop one dependency of a **replica** (the database or Redis), never the
   shared production service.
2. Confirm the intended alert appears in `GET /api/ops/status`
   (`api.database_unreachable`, `api.redis_unreachable`, …) and that the
   external check reports it:
   `OPS_STATUS_URLS=… OPS_STATUS_TOKEN=… uv run python scripts/ops_status.py`.
3. Bring the dependency back and confirm the alert clears in the next snapshot.

*Expected:* the intended alert fires while the dependency is down and clears
when it returns, and the operator view never leaks a token or an internals
dump.

### 4.3 `restore`

*Procedure:* [`docs/backup-restore-v6.md`](backup-restore-v6.md) §5 (restore
runbook).

1. Take the managed backup (or use the day's), then restore it into an
   **isolated** staging database.
2. Confirm the recovered point, the elapsed time and the integrity checks: the
   Alembic state matches the head, every application's row count matches, and
   the upload-to-row reconciliation is complete.
3. Confirm the restored application boots and answers `/health` and
   `/health/ready`.

*Expected:* the restore recovers within the approved **RPO 24 h / RTO 8 h**
objectives, and the integrity checks match. The repository's own rehearsal
measured 0.474 s for the backup and 0.890 s for the restore on disposable
infrastructure — see
[`docs/backup-restore-v6.md`](backup-restore-v6.md) §9 for what that does and
does not prove. A production-sized restore must be re-measured.

### 4.4 `rollback`

*Procedure:* [`docs/rollout-v6.md`](rollout-v6.md) §7 and the runbook's
[rollback section](incident-runbook-v6.md#9-rollback).

1. Redeploy the **previous artifact** against the current schema — not
   `alembic downgrade`.
2. Confirm the previous release still serves, still reads the tenant the
   current release wrote, leaves the new tables alone and loses no row.
3. Roll forward again.

*Expected:* the previous artifact serves the expanded schema and no data is
lost. The repository's own rehearsal did exactly this locally — see
[`docs/rollout-v6.md`](rollout-v6.md) §8 for what the local proof does not
cover.

## 4.5 The local pre-flight — the checklist before the environment

The checklist above can be executed without a managed staging deployment:
`scripts/v6_50/run_preflight.py` stands up a disposable stack (a throwaway
database, an OpenAI-compatible stand-in provider, the API, the worker and the
built SPA) and drives the machine steps against it.

```bash
uv run python scripts/v6_50/run_preflight.py
```

**A pre-flight is not staging evidence.** It runs on disposable
infrastructure with a stand-in provider, so it proves the *plumbing and the
checklist* rather than the deployment. Its four operator steps are
**deferred**, not attested: a person still has to perform them on the staging
run and record that. The report says so in every section, and the task stays
unticked until the staging run itself exists.

It keeps the host's data out of it: its own throwaway database, its own
**empty** Redis database (the run refuses to start if that database already
holds keys, and flushes it afterwards), and the repository's own rehearsals —
which start their own API instances — are pointed at the same database.

What it is good for: a wrong expectation is found on a disposable stack today
instead of on the scarce staging run. The pre-flight of 2026-12-06 found four
of them — the public config's response keys, the operator route's status
codes, the order the session token has to be minted in, and the fact that a
website without a registered page has nothing to crawl.

## 5. The operator's record
Copy
[`operator_evidence.example.json`](../scripts/v6_50/operator_evidence.example.json),
fill it in and point the runner at it:

```bash
V6_50_OPERATOR_EVIDENCE=scripts/v6_50/operator-evidence.json \
  uv run python scripts/v6_50/rehearse_staging.py
```

```json
{
  "environment": "staging",
  "operator": "your name",
  "run_at": "2026-12-06T09:00:00Z",
  "steps": {
    "worker-restart-retry": { "status": "pass", "observed": "…", "evidence": "…" },
    "alerting-injection":  { "status": "pass", "observed": "…", "evidence": "…" },
    "restore":             { "status": "pass", "observed": "…", "evidence": "…" },
    "rollback":            { "status": "pass", "observed": "…", "evidence": "…" }
  }
}
```

A step marked `fail` is a failure of the rehearsal. A step missing from the
file is **blocked** — the rehearsal asked for it and nobody has said it
happened.

## 6. The rules the run obeys

**No customer data.** The account carries a reserved-domain address
(`@rehearsal.example.test` by default) and the company name is prefixed
`Rehearsal`. The runner refuses a domain that is not reserved. Nothing in the
run reads a real tenant, and the operator records the company name and website
id so the rehearsal's rows can be deleted afterwards.

**No live card.** There is no card field in the script. The checkout route is
only ever called after the billing status has answered `enabled: false`; when
billing answers *enabled*, the step fails and the run makes no Stripe call at
all. A Track A rehearsal that finds billing switched on has found a launch
blocker, not a rehearsal to finish.

**No credential in the report.** The bearer token, the account password and the
operator token stay in the environment. The evidence document records what was
observed, never a secret.

**Blocked is not passed.** A step whose prerequisite failed is blocked; a step
only a person can observe is attested. The verdict is `pass` only when no step
failed and none was blocked.

## 7. The report

`scripts/v6_50/evidence/staging-evidence.json` and `.md` hold the run: every
step, its expected result, its status and what was observed, plus the
environment and the operator's name. The `.md` is the document a person reads
before signing.

The evidence directory is not committed. The report belongs to the go/no-go
record (V6-52), not to a blind commit.

## 8. Sign-off

> **This block is deliberately unsigned.** The rehearsal has not been run: the
> managed staging environment does not exist yet. A signature here would be a
> claim without evidence.

| | |
|---|---|
| Environment | — |
| Artifact (image digest) | — |
| Commit | — |
| Alembic head | — |
| Operator | — |
| Date (UTC) | — |
| Rehearsal result (`pass` / `fail`) | — |
| Open defects (critical / high) | — |
| Decision (GO / NO-GO) | — |

Signing this block is the **V6-52** decision, not part of V6-50: the record
that carries the decision is
[`plans/PLAN_V6.md`](../plans/PLAN_V6.md) §6 (Wave 5).

## 9. What this page does not prove

* **It is not a launch authorisation.** V6-52 records the decision; V6-53
  creates the tag.
* **It is not a substitute for the browser acceptance suite.** The journeys
  here are API-level; the rendered journeys at desktop and mobile sizes are
  V6-32's suite, which runs against the same environment separately.
* **It does not prove the commercial path.** Track A keeps billing and the
  console off; the rehearsal verifies that they are off, and Track B's Stripe
  rehearsal is a separate, separately authorized gate.
* **It does not close the risk register.** A signed rehearsal closes R4's
  rehearsal half; the managed deployment's own backup configuration, the
  access review and the incident tabletop are separate items, recorded in
  [`docs/risk-register-v6.md`](risk-register-v6.md).
