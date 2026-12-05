# V6-42 restore rehearsal — evidence

**Owner:** Jacky (repository owner, the single approver recorded in `docs/preflight-v6.md` → Recorded decisions).
**Recorded at:** 2026-12-05T07:59:40.781484+00:00
**Result:** PASS

## Recovery point and timings

- Recovery point (dump started): `2026-12-05T07:59:41.626723+00:00`
- Backup duration: **0.474 s**
- Restore duration: **0.890 s**
- Backup artifacts: database logical dump (68320 bytes encrypted), upload volume archive (10272 bytes encrypted)

## Alembic state

- Head read from the migration chain: `8f4c2d7a91e6`
- Restored `alembic_version`: `8f4c2d7a91e6` — matches
- `alembic upgrade head` against the restored database: a no-op

## PostgreSQL and pgvector version

- Source server: `PostgreSQL 16.13 (Debian 16.13-1.pgdg12+1) on aarch64-unknown-linux-gnu, compiled by gcc (Debian 12.2.0-14+deb12u1) 12.2.0, 64-bit`
- Restored server: `PostgreSQL 16.13 (Debian 16.13-1.pgdg12+1) on aarch64-unknown-linux-gnu, compiled by gcc (Debian 12.2.0-14+deb12u1) 12.2.0, 64-bit`
- pgvector extension: `0.8.2` — the same version as the source

## Redis (not backed up)

- Redis is rebuildable and is not in the backup (D3). The durable `job_queue` rows are in the database dump and `queue:jobs` holds only a wake-up nudge, so a restored deployment resumes from the table. Redis durability settings (`maxmemory-policy noeviction`, `appendonly yes`) remain an operator check on the managed instance.

## Row counts (source → restored)

| Table | Source | Restored | Match |
|---|---|---|---|
| `api_keys` | 1 | 1 | yes |
| `attachments` | 3 | 3 | yes |
| `billing_events` | 1 | 1 | yes |
| `catalog_plans` | 1 | 1 | yes |
| `chat_feedback` | 1 | 1 | yes |
| `chat_messages` | 1 | 1 | yes |
| `companies` | 1 | 1 | yes |
| `contacts` | 1 | 1 | yes |
| `conversation_insights` | 1 | 1 | yes |
| `conversations` | 1 | 1 | yes |
| `digest_log` | 1 | 1 | yes |
| `digest_recipients` | 1 | 1 | yes |
| `documents` | 1 | 1 | yes |
| `embed_tokens` | 1 | 1 | yes |
| `embeddings` | 1 | 1 | yes |
| `extra_documents` | 1 | 1 | yes |
| `handoff_requests` | 1 | 1 | yes |
| `integration_deliveries` | 1 | 1 | yes |
| `integrations` | 1 | 1 | yes |
| `job_queue` | 1 | 1 | yes |
| `plan_prices` | 1 | 1 | yes |
| `platform_audit_logs` | 1 | 1 | yes |
| `platform_owners` | 1 | 1 | yes |
| `platform_settings` | 1 | 1 | yes |
| `session_tokens` | 1 | 1 | yes |
| `settings` | 1 | 1 | yes |
| `subscriptions` | 1 | 1 | yes |
| `tenant_audit_logs` | 1 | 1 | yes |
| `topic_cluster_runs` | 1 | 1 | yes |
| `topic_clusters` | 1 | 1 | yes |
| `users` | 1 | 1 | yes |
| `website_pages` | 1 | 1 | yes |
| `websites` | 1 | 1 | yes |

**Totals:** 35 source rows, 35 restored rows across 33 tables — every table matches.

## Upload-to-row consistency

- `attachments` rows in the restored database: 3; files in the restored upload volume: 3
- Rows whose file is missing from the restored volume: 0
- Files in the restored volume with no row: 0
- Result: **consistent**
- Negative control (the same check against an empty volume): 3 missing of 3 rows — the check detects a half-restore.

## RPO / RTO

- RPO objective: **24 h** (D3); the daily schedule meets it exactly, so the worst-case loss is 24 h.
- RTO objective: **8 h** (D3); the measured restore took 0.890 s, leaving 28799 s of headroom (fits).
- The measured restore is of a rehearsal-sized database; a production restore is bounded by the provider's restore throughput and the data volume, and must be re-measured on the managed deployment before launch.

## Encryption, retention and access

- Backup artifacts are encrypted with `openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt`; the passphrase comes from the environment variable `V6_42_BACKUP_PASSPHRASE` and is never passed on a command line, never written into an artifact, the log or this report.
- Retention: **30 days** (D7). The expiry was exercised on the rehearsal's own backup store: 2 artifact(s) older than the cutoff were expired and 4 kept.
- In the real deployment the expiry is the managed provider's backup lifecycle rule (D7: "Backup expiry is enforced by the backup schedule, not by the application"). The application runs no backup scheduler, so the sweep exercised here is the rehearsal's own copy of that rule, not the deployed one.

## The restored application boots

- `GET /health` → HTTP 200, `{"db": true, "rate_limiter": {"backend": "memory", "degraded": false}, "redis": true, "status": "ok"}`
- `GET /health/ready` → HTTP 200, `{"db": true, "redis": true, "status": "ready"}`

## Checks

- PASS — the encrypted dump decrypts to the same bytes (sha256 510e63b970db501c…)
- PASS — the encrypted upload archive decrypts to the same bytes (sha256 b086ad96b29548ea…)
- PASS — the restored database is at the single Alembic head (head 8f4c2d7a91e6, restored 8f4c2d7a91e6)
- PASS — alembic upgrade head against the restored database is a no-op (no migration ran)
- PASS — the restored database runs the same PostgreSQL and pgvector versions (pgvector 0.8.2)
- PASS — every application table has the same row count after the restore (33 tables, 35 rows)
- PASS — every attachments row has its file in the restored upload volume, and every file has a row (3 rows, 3 files, 0 missing, 0 orphaned)
- PASS — the upload-to-row check detects a half-restore (negative control) (3 of 3 rows missing against an empty volume)
- PASS — the restored application boots and answers /health with a live database (HTTP 200 {"db": true, "rate_limiter": {"backend": "memory", "degraded": false}, "redis": true, "status": "ok"})
- PASS — the restored application answers /health/ready (HTTP 200 {"db": true, "redis": true, "status": "ready"})
- PASS — the 30-day expiry expires exactly the artifacts older than the cutoff (expired 2, kept 4 (two synthetic artifacts were older than the cutoff))

## What this does and does not prove

- It proves the **procedure**: that a logical dump and an upload-volume archive taken from this application restore into a working database with the right Alembic state, the same rows and the same files, and that the application boots against it.
- It does **not** prove the managed deployment's own backup configuration: the managed PostgreSQL daily snapshot, the upload volume's copy schedule, the provider's encryption at rest and the restore throughput on production-sized data are operator actions, recorded in `docs/backup-restore-v6.md`.
- A backup job that reports success is **not** restore evidence (plan invariant #8); this report is the evidence.
