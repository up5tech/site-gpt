# V6-31 — migration-chain, current-head and PostgreSQL checks in CI

`ci_migrations.py` is the job behind `.github/workflows/ci.yml` → **Migrations
and PostgreSQL checks**. It needs a PostgreSQL server (the workflow starts a
throwaway `pgvector/pgvector:pg16` container) and no LLM, embedding, SMTP,
Stripe or browser credential.

```bash
# Local run against the server in .env (or V6_31_DATABASE_URL).
uv run python scripts/v6_31/ci_migrations.py

V6_31_DATABASE_URL=postgresql+psycopg2://user:pass@127.0.0.1:5432/postgres \
  uv run python scripts/v6_31/ci_migrations.py --keep
```

## What it checks

1. **Single head** — `alembic.ini` resolves exactly one head revision.
2. **Empty database → head** — `v6_ci_migrations` is dropped, recreated and
   upgraded from nothing; `alembic_version` must equal the head.
3. **Previous head → head** — the same database is recreated at the head's own
   `down_revision` and upgraded forward, so the supported forward upgrade path
   is exercised without the whole historical downgrade chain (the V3/V4 gates
   own that and need checkouts this CI job does not have).
4. **PostgreSQL-only tests** — `tests.test_job_queue` and
   `tests.test_digest_recipients_postgres` run against `v6_ci_queue` through
   `JOB_QUEUE_TEST_DATABASE_URL`. They skip in the provider-free fast set, which
   has no server.

Both databases are dropped in `finally` unless `--keep` is given.

## Name guard

The script drops databases, so `scripts/db_guard.py::require_disposable` runs
**before** any connection: both database names must start with `v6_ci_`.
`V6_31_DB=postgres` (or any other name) exits 2 with a refusal. The same helper
is the guard the V3 and V4 gates now use (`v3_gate` / `v4_gate` prefixes);
`gate_v5_5g`, `gate_v6_2g`, the V6-20 matrix and the V6-20 rehearsal already
refuse foreign names.

## Secrets

`V6_31_DATABASE_URL` is only ever printed through `db_guard.redact_url`, and
captured subprocess output is scrubbed of the password before it is shown. The
job uploads no artifact, so a failing run leaves no credential in the job log or
its artifacts. The container login (`ci:ci`) exists only for the run.
