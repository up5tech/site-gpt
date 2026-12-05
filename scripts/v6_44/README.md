# scripts/v6_44 — the rollback rehearsal

One command, on disposable infrastructure:

```bash
uv run python scripts/v6_44/rehearse_rollback.py
```

It rehearses the **application rollback** that V6-44 asks for, in the only
place it can be rehearsed today: a throwaway PostgreSQL database.

## What it does

1. Refuses any database name that does not start with `v6_rollback_`
   **before** it opens a connection (`scripts/db_guard.require_disposable`).
2. Creates the throwaway database and migrates it to the single Alembic head.
3. Finds the **previous release** from the migration chain itself: the commit
   that predates the migration the current head added. The answer is derived,
   not pinned, so it stays correct as the chain grows.
4. Checks that release out into a temporary `git worktree` and starts *its* API
   against the same, already-expanded database.
5. Writes a tenant with the current release, rolls the application back to the
   previous release, and shows that the previous release still serves, still
   reads that tenant, and leaves the tables the expansion added untouched.
6. Rolls forward again and shows the tenant is still there.
7. Drops the database and removes the worktree — on success, on failure and on
   Ctrl-C.

The measured result is written to
[`evidence/rollback-evidence.md`](evidence/rollback-evidence.md) and
[`evidence/rollback-evidence.json`](evidence/rollback-evidence.json).

## What it does not prove

It is **not** the staging proof V6-44's Done-when asks for. No staging
environment exists for this project, so no canary cohort, no traffic split, no
success threshold and no abort was exercised against a real deployment. The
rollout *definition* is [`docs/rollout-v6.md`](../../docs/rollout-v6.md); the
staging *proof* stays blocked.

## Requirements

- `git` (the previous release comes from the history)
- `uv` (the API runs with the project's own interpreter)
- A PostgreSQL server this run may create its own database on, named by
  `V6_44_DATABASE_URL`, `DATABASE_URL` or `.env`

No LLM, embedding provider, SMTP, Stripe or Redis credential is needed, and
none is reachable: the provider settings point at a closed loopback port and
the worktree holds no `.env`.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | every check passed |
| 1 | a check failed |
| 2 | a prerequisite is missing, or the database-name guard refused the run |
