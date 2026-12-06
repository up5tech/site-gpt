# Staged rollout and rollback — V6-44

| | |
|---|---|
| Status | **v1 — written for the rollout V6-44 asks for (2026-12-05).** The *definition* below is complete: the cohort ladder, the flags, the success and abort thresholds, the schema-compatibility rule and the rollback limits. The *proof* is not: there is no managed staging environment, so no canary cohort, no traffic split and no abort has been exercised against a real deployment. The local rehearsal below proves the rollback mechanism on disposable infrastructure, and it is not a substitute. |
| Tool | [`scripts/v6_44/rehearse_rollback.py`](../scripts/v6_44/rehearse_rollback.py) and its [README](../scripts/v6_44/README.md); the measured evidence is in [`scripts/v6_44/evidence/rollback-evidence.md`](../scripts/v6_44/evidence/rollback-evidence.md). |
| Neighbours | [`docs/deployment-v6.md`](deployment-v6.md) holds the topology, the deploy order and the migration rule; [`docs/incident-runbook-v6.md`](incident-runbook-v6.md) holds what an operator does when something is wrong; [`docs/architecture-v6.md`](architecture-v6.md) holds the target topology; [`docs/risk-register-v6.md`](risk-register-v6.md) holds the risks this page answers. |
| Authority | D1 (launch track and cohort), D2 (topology), D10 §5 (who may deploy from a passing run), D11 (support). |

**What this page is.** The rulebook for putting a release in front of users and
taking it back out. It says who is in the cohort at each stage, which flag
holds which surface back, what has to be true to continue and what has to be
true to abort, and — the part that is easy to get wrong — **what a rollback
does and does not put back**.

**What this page is not.** It is not a launch approval. V6-44's Done-when is a
staging proof, and V6-52's is a recorded GO. Neither exists. The release rule
in [`plans/PLAN_V6.md`](../plans/PLAN_V6.md) is unchanged: passing engineering
checks is necessary and not sufficient.

## 1. The cohort ladder

D1 fixed the launch cohort: **public registration, Vietnam cohort, Track A**
(hosted core, billing off). The ladder below is the order the cohort grows in.
Each stage is a gate to the next, not a phase that runs on a timer.

| Stage | Who is in it | What is true | What has to be true to go on |
|---|---|---|---|
| **S0 — internal** | The owner and the operator's own test tenants | The deployment is live, the flags are at their launch values, no real customer is on it | Every check in §3 is green for one full working day, and the restore rehearsal in [`docs/backup-restore-v6.md`](backup-restore-v6.md) has been repeated against **this** deployment's backup, not a local one |
| **S1 — first cohort** | The first registered tenants, by invitation | The public shell, registration, the hosted chat and the embeddable widget work for them | The success thresholds in §4 hold for 7 days, no abort threshold in §5 has fired, and the support queue has no open critical report |
| **S2 — open registration** | Anyone who registers | The same surfaces | The same, for 14 days, **and** the S1 cohort's usage has not regressed |
| **S3 — cohort complete** | The whole Vietnam cohort | — | — |

**There is no stage after S3 for Track A.** Paid activation is not on this
ladder: `BILLING_ENABLED` stays false, the paid surfaces stay 404, and the
public pricing page keeps showing its being-finalised state. A stage is only
entered by the operator named at the D10 signature.

**A cohort member who asks to leave** is deleted through the erasure path in
[`docs/privacy-and-support-v6.md`](privacy-and-support-v6.md); a rollback never
deletes customer data.

## 2. The flags, and what each one holds back

A flag is a launch control only if it is **off by default**, **read at request
time** and **recorded when it changes**. These are the ones this launch uses.

| Flag | Default | What it holds back | Who may change it |
|---|---|---|---|
| `BILLING_ENABLED` | `false` | Every paid surface — Checkout, the Portal, the subscription and entitlement reads | Nobody, in Track A. It stays false |
| `PLATFORM_CONSOLE_ENABLED` | `false` | The whole `/platform` console, including for a granted operator — the ingress refuses it before the app is asked | Nobody, in Track A. It stays false (D5) |
| `DIGEST_ENABLED` | `false` | The scheduled digest and its recipients | The operator, at S1 and later |
| `GOOGLE_DRIVE_ENABLED` | `false` | The Drive ingest path | The operator |
| `live_inbox_enabled` (per company) | off | The agent console for one tenant; the public handoff keeps working | That company's admin |
| `conversation_insights_enabled` (per company) | off | The insight run and the `outcomes` block in the analytics summary | That company's admin |
| `sitemap_scan_enabled` (per company) | off | The scheduled sitemap scan | That company's admin |
| `SESSION_TOKEN_MODE` / `EMBED_TOKEN_MODE` | `compat` | The legacy session and embed reads | The operator, with D13's deferral recorded |
| `APP_ENV` / `DOCS_ENABLED` | `development` / `true` | In production the validator refuses the dev JWT fallback, a wildcard CORS, an unset pepper, a non-Redis limiter and `DOCS_ENABLED=true` | Nobody at runtime: `production_config_errors` refuses the startup |

**A flag is not a rollout control.** These flags decide what a *tenant* may use.
The rollout ladder in §1 decides how many tenants there are. The two are
separate, and a flag that is switched on for the cohort is switched on for the
cohort — not "for a percentage of it".

## 3. What "healthy" means before traffic moves

The deploy order is in [`docs/deployment-v6.md`](deployment-v6.md) §5:
**migrate → worker → API → SPA**. Before the SPA is served to anyone:

1. `GET /health` answers 200 with `db: true` and `redis: true` and
   `rate_limiter.degraded: false`. A `degraded` health is a failed check, not a
   warning — the endpoint reports a degraded backend so an orchestrator can act
   on it.
2. The worker is registered and its last job finished cleanly
   (`worker.stopped {"graceful": true}` on the previous deploy, no
   `worker.job.failed` in the log).
3. The migration reached the single head, and **the previous artifact still
   runs against that schema** — that is §6 and the rehearsal below.
4. The public shell, the pricing page's being-finalised state, registration,
   login, the hosted chat and the widget all answer, on the deployed build.
5. No credential appears in the logs, the audit rows or the built bundle
   (the CI scan and `tests/test_frontend_bundle_secrets.py`).

## 4. The success thresholds

A stage continues while **all** of these hold. They are measured from the
deployment's own logs and the `/health` endpoint — no new vendor is needed.

| Signal | Threshold | Where it is read |
|---|---|---|
| `/health` | `db`, `redis` true and `rate_limiter.degraded` false on every probe | the ingress probe and `GET /health` |
| API errors | no 5xx above 1% of requests over 24 h | the ingress access log |
| API latency | p95 under 1 s for `/health` and `/api/chat`, p95 under 500 ms for the rest | the ingress access log |
| Worker backlog | no job older than 15 min, and the backlog below 100 rows | the job queue's own rows (`job_queue`) |
| Job failures | below 1% of jobs over 24 h, and no repeat of the same failure | `worker.job.failed` events |
| Redis | `maxmemory-policy` is `noeviction` and persistence is on | the provider console, or `CONFIG GET` where it is allowed |
| Disk | below 70% on the database and the object store's storage | the provider console |
| Support | no open critical report, and no more than two non-critical reports per week | the support channel D11 names |
| Cost | the provider bill within the budget D2's capacity assumption set | the provider's usage page |

**A stage does not advance on a timer.** It advances when the thresholds hold
for the whole period in §1, and the operator records the decision.

## 5. The abort thresholds

One of these is enough. Aborting is **cheap and reversible**; continuing is
not.

| Signal | Threshold | The action |
|---|---|---|
| Data loss | any confirmed loss of a customer's data | stop the rollout, roll back, and follow the data-incident section of [`docs/incident-runbook-v6.md`](incident-runbook-v6.md) |
| Auth | any session, token or login defect that lets one tenant see another's data | stop the rollout **immediately** and roll back; revoke the affected sessions |
| Migration | the previous artifact does **not** run against the current schema | stop the rollout; the schema has to be fixed forward (§6) |
| Availability | `/health` degraded for more than 15 minutes, or the API 5xx rate above 5% | roll back |
| Cost | the daily provider bill above twice the budgeted daily figure | stop the rollout and cut the provider's limit before investigating |
| Support | three reports of the same critical defect in 24 h | stop the rollout and roll back |
| Security | any credential found in a log, an artifact or a response | roll back, rotate the credential, and follow the credential-compromise section of the runbook |

**Who may abort.** The operator named at the D10 signature, at any time, for
any reason, without asking anyone. An abort needs no approval; a *resume*
needs the same person to say so. Support may escalate an abort request to that
operator, and while the decision is pending the rollout stays stopped — an
abort decision is never made by silence.

**Who may restore.** The same operator. A restore discards everything written
since the backup, so it is the *last* resort and not a rollback (§7).

## 6. Schema compatibility — the rule and the proof

**The rule.** A release may only ship migrations that are *expand-only*: add a
table, add a column, add an index, widen a type, or make a column nullable.
Never rename, never drop, never narrow, never change a column's meaning in the
same release that reads it. The *contract* change comes later, in a release
that no longer needs the old column — and only after the old artifact is out of
service.

**Why.** A rollback redeploys the previous artifact. If the previous artifact
cannot read the current schema, there is no rollback — only a restore, which
discards data. The expand/contract rule is what buys the rollback.

**The proof, locally.** [`scripts/v6_44/rehearse_rollback.py`](../scripts/v6_44/rehearse_rollback.py)
rehearses exactly this on a throwaway database. It finds the previous release
from the migration chain itself — the commit that predates the migration the
current head added — checks it out into a temporary worktree, starts **that**
release's API against the already-expanded database, and shows that it still
serves, still reads what the current release wrote, and leaves the new tables
alone. The measured result is in
[`scripts/v6_44/evidence/rollback-evidence.md`](../scripts/v6_44/evidence/rollback-evidence.md).

| | |
|---|---|
| Head rehearsed | `8f4c2d7a91e6` (M14) |
| Previous release | `6abe83e` — the commit before M14 |
| What M14 added | the `job_queue` and `digest_recipients` tables |
| Result | **11 checks passed, 0 failed** — the previous release serves the expanded schema (`db: true`), the tenant the current release wrote is still there, no row was lost, the new tables were untouched, and the current release is healthy again after rolling forward |

**What that proof is not.** It is a local rehearsal on disposable
infrastructure. It is not a staging rollout, and it says so in its own output.

## 7. What a rollback does and does not put back

This is the part operators get wrong under pressure, so it is written down.

| | A rollback | A restore |
|---|---|---|
| What it changes | the running application and its configuration | the database and the object store's objects, to a point in time |
| What it needs | the previous artifact, which the release registry keeps | a backup, and the RPO's worth of writes that follow it |
| Data written after the deploy | **kept** | **lost** |
| Schema | unchanged — the schema stays at the current head | rewound to the backup's schema |
| How long | minutes | hours (D3: RTO 8 h) |
| When | the release is the problem | the data is the problem |

**A rollback is not `alembic downgrade`.** The M11/M12 downgrades discard
data, and an applied migration is not reversible in any useful sense. The
rollback path is: **redeploy the previous artifact, keep the current schema,
fix the schema forward in the next release.** If the previous artifact cannot
run against the current schema, the rollout is aborted and the schema is
repaired forward — the database is not rewound underneath the running service.

**A rollback does not remove the rows the new release wrote.** If the new
release wrote rows the old release does not know about — the `job_queue` rows
of M14 are the example — those rows stay. The old release ignores them, and
the new release picks them up again when it comes back. That is why the
expansion must be additive: the rows are inert, not harmful.

**What a rollback does not restore.** Provider-side state — a Stripe
subscription, a webhook that already fired, a queued email, an ingested
document that was already embedded. Track A has no Stripe, but it does have
mail and ingestion, and both are outside the rollback.

## 8. What still has to happen for V6-44

1. **A managed staging environment** (`docs/deployment-v6.md` §12 stands it up).
   Without it there is no cohort, no traffic split and no threshold to measure.
2. **The staging rehearsal itself**: deploy the current release, move a tenant
   cohort through S0 → S1, watch the thresholds in §4, and — deliberately —
   abort at S1 and roll back on the deployed topology.
3. **The restore rehearsal against the deployment's own backup**, not a local
   one. The evidence in [`docs/backup-restore-v6.md`](backup-restore-v6.md) is
   from a local database.
4. **A recorded decision** by the operator named at the D10 signature that the
   staging run passed — and then V6-52's GO, which is a separate record.

Until those exist, V6-44 stays **unticked**, and this page stays a definition
rather than a report.
