# V6-44 rollback rehearsal — evidence

Generated 2026-12-05T08:28:40+00:00 · commit `7b42a50d703e` · branch `feat/v6`

**This is a local rehearsal on a throwaway database.** It is not the staging
proof V6-44 asks for: no staging environment exists, so no canary cohort, no
traffic split and no abort threshold was exercised. The rollout *definition*
is [`docs/rollout-v6.md`](../../docs/rollout-v6.md); the staging *proof* stays
blocked.

## What was rehearsed

- The current head is `8f4c2d7a91e6`.
- The previous release is `6abe83e18f32 (docs(v6): repair the stale copy artifacts in the signing commit)` — the commit that predates the
  migration the current head added, found from the migration chain itself.
- The expansion added these tables: `digest_recipients`, `job_queue`.
- The current release was started against the expanded schema, a tenant was
  written through its own API, the application was rolled back to the previous
  release, and the previous release was shown to still serve and still read that
  tenant. The application was then rolled forward again.

## Rows

| Table | Before the rollback | After the rollback |
|---|---|---|
| `companies` | 1 | 1 |
| `users` | 1 | 1 |

## Checks

| Check | Status | Detail |
|---|---|---|
| R1 — the previous release predates the current head's migration | **PASS** | the head's migration was added after 6abe83e18f32, so the rollback is against a real schema expansion |
| R2 — the previous release's own code is what runs | **PASS** | the process imported /private/var/folders/1y/w8_v9k9d2yd6v3yy_dlqhd7c0000gn/T/v6_44_previous_oei100q6/src/site_gpt/__init__.py |
| R3 — the expanded schema is in place | **PASS** | 34 tables, including `digest_recipients`, `job_queue` |
| R4 — the current release serves the expanded schema | **PASS** | GET http://127.0.0.1:57273/health answered 200 with db=True, status=ok |
| R5 — the current release writes a tenant | **PASS** | POST /api/register answered 200 {"status":"ok"} |
| R6 — the previous release serves the same expanded schema | **PASS** | GET http://127.0.0.1:57285/health answered 200 with db=True, status=ok |
| R7 — the previous release reads the tenant the current release wrote | **PASS** | POST /api/token answered 200 with a token |
| R8 — no data was lost across the rollback | **PASS** | companies/users before {'companies': 1, 'users': 1}, after {'companies': 1, 'users': 1} |
| R9 — the tables the expansion added are ignored, not destroyed | **PASS** | {'digest_recipients': 0, 'job_queue': 0} — the previous release never wrote to them and they are intact |
| R10 — the current release is healthy again after the rollback | **PASS** | GET /health answered 200 and POST /api/token answered 200 |
| R11 — the database-name guard refuses a foreign name | **PASS** | a foreign name was refused with exit 2 |

**11 passed, 0 failed.**
