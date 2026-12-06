# V6-50 — the staging rehearsal runner

`rehearse_staging.py` drives a **staging** deployment through the end-to-end
journey the plan names, and writes one evidence document:

* `evidence/staging-evidence.json` — the machine-readable record
* `evidence/staging-evidence.md` — the same record, readable by whoever signs

The checklist, the expected results and the sign-off block live in
[`docs/staging-rehearsal-v6.md`](../../docs/staging-rehearsal-v6.md).

## The local pre-flight

`run_preflight.py` runs the same checklist against a **disposable local
stack**, so the expected results are executable rather than merely written
down — and a wrong expectation is found today instead of on the scarce
staging run:

```bash
uv run python scripts/v6_50/run_preflight.py
```

It stands up a throwaway PostgreSQL database, an OpenAI-compatible stand-in
provider (`fake_provider.py`), the API, the worker, and the built SPA; it
drives the rehearsal in its `--pre-flight` mode; and it then rehearses the
four operator procedures locally with the repository's own scripts.

**A pre-flight is not staging evidence.** It runs on disposable
infrastructure, it proves the plumbing and the checklist rather than the
deployment, and its four operator steps are **deferred**, never attested: a
person still has to perform them on the staging run and record that.

Its own report lands in `evidence/preflight-evidence.json` (and `.md`),
beside the rehearsal's step-by-step record.

## When to run it

After the staging environment exists (V6-40's runbook, §12) and before the
go/no-go record (V6-52). Run it on the environment that will actually be
launched — the same artifact, the same configuration, the same ingress.

## How to run it

```bash
V6_50_CONFIRM=staging \
V6_50_API_URL="https://staging.example.com" \
V6_50_BASE_URL="https://staging.example.com" \
V6_50_OPS_TOKEN="$(cat /path/to/ops-token)" \
V6_50_OPERATOR_EVIDENCE=scripts/v6_50/operator-evidence.json \
  uv run python scripts/v6_50/rehearse_staging.py
```

The environment the run reads:

| Variable | Required | Meaning |
|---|---|---|
| `V6_50_CONFIRM` | yes | must be literally `staging`; without it the run refuses before it starts |
| `V6_50_API_URL` | yes | the origin of the staging API |
| `V6_50_BASE_URL` | no | the origin serving the SPA; without it the marketing-shell step is *blocked* |
| `V6_50_OPS_TOKEN` | no | the operator token; without it the operator-view step is *blocked* |
| `V6_50_OPERATOR_EVIDENCE` | no | the operator's own record of the four manual steps; without it they are *blocked* |
| `V6_50_TRACK` | no | `A` (default) or `B` |
| `V6_50_SITE_URL` | no | the URL the rehearsal's website points at; default `https://rehearsal.example.test` |
| `V6_50_EMAIL_DOMAIN` | no | the account's domain; must be a reserved one (`.test`/`.example`) |
| `V6_50_COMPANY_NAME` | no | the tenant's name; default `Rehearsal <timestamp>` |
| `V6_50_PASSWORD` | no | the account's password; generated when absent |

Exit codes: `0` every step passed or was attested with a passing record, `1` a
step failed or was blocked, `2` the run was refused before it started.

## The three rules

**It never runs against production by accident.** The run refuses unless
`V6_50_CONFIRM` is `staging`. The report records the confirmation as the
operator's statement, not as something the script verified.

**It writes no customer data and touches no card.** The account carries a
reserved-domain address and a company name prefixed `Rehearsal`. There is no
card field anywhere in the script, and the checkout route is only ever called
after the billing status has answered `enabled: false` — when billing answers
*enabled*, the step fails and the run makes no Stripe call at all.

**A step that could not run is blocked, not passed.** The statuses are `pass`,
`fail`, `warn`, `blocked` and `attested`. A step whose prerequisite failed is
`blocked`; a step only a person can observe (a worker restart, an injected
fault, a restore, a rollback) is `attested` — the operator's record is
attached and it is labelled as attestation, never as a machine-verified pass.
The verdict is `pass` only when no step failed and none was blocked.

## The four manual steps

A machine cannot restart a worker, inject a dependency failure, restore a
backup or redeploy the previous artifact. The operator does those four things
and records them in an evidence file — see
[`operator_evidence.example.json`](operator_evidence.example.json) for the
shape:

```json
{
  "environment": "staging",
  "operator": "your name",
  "run_at": "2026-12-06T09:00:00Z",
  "steps": {
    "worker-restart-retry": {
      "status": "pass",
      "observed": "the worker was restarted; the queued ingest was claimed and the heartbeat came back in 12 s",
      "evidence": "https://where/the/log/is"
    }
  }
}
```

A missing entry is **blocked**, never a pass. An entry that says `fail` is a
failure of the rehearsal. The four step ids are `worker-restart-retry`,
`alerting-injection`, `restore` and `rollback`; each one's procedure lives in
[`docs/staging-rehearsal-v6.md`](../../docs/staging-rehearsal-v6.md).

## What it leaves behind

One company named `Rehearsal …`, one website and one conversation, all on the
staging database. The report records the company name and the website id so
the operator can delete them afterwards. No credential is written to the
evidence: the bearer token, the account password and the operator token stay
in the environment.

## The evidence directory

`evidence/` holds the report of the last run. It is **not** committed — the
report is attached to the go/no-go record (V6-52) rather than pushed blind.
