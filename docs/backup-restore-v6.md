# V6 backup and restore procedure

| | |
|---|---|
| Status | **v1 — the procedure for the topology approved in D2 (2026-11-24).** The managed backup configuration is an operator action that has not been performed; this page says what must be configured and how it is verified. |
| Owner | **Jacky** — repository owner, the single approver for all roles ([Recorded decisions](preflight-v6.md#recorded-decision-d1)), and the named owner of the operational rows [R4](risk-register-v6.md#r4) and [R8](risk-register-v6.md#r8). |
| Decisions | [D2](preflight-v6.md#recorded-decision-d2) (managed PostgreSQL + pgvector, object storage), [D3](preflight-v6.md#recorded-decision-d3) (99.5% monthly, RPO 24 h, RTO 8 h, encrypted daily backups kept 30 days), [D7](preflight-v6.md#recorded-decision-d7) (retention, 30-day backups, 1-year audit, privacy owner). |
| Evidence | The recorded rehearsal: [`scripts/v6_42/evidence/restore-evidence.md`](../scripts/v6_42/evidence/restore-evidence.md) and [`restore-evidence.json`](../scripts/v6_42/evidence/restore-evidence.json); the script and its README are in [`scripts/v6_42/`](../scripts/v6_42/README.md). |
| Limitation | The rehearsal proves the **procedure** on disposable infrastructure. It does not prove the managed provider's backup configuration, its encryption at rest or its restore throughput on production-sized data. |

## 1. What is backed up

Two things, and a restore must bring back both:

| What | Where it lives today | How it is backed up |
|---|---|---|
| **The application database** | Managed PostgreSQL with pgvector, private network only. Every application table: tenants, users, settings, websites, documents, embeddings, attachments, conversations, chat messages, jobs, audit rows. | A logical dump of the whole database (`pg_dump`) and the managed instance's own automated backups, on the same daily schedule. The dump is what the rehearsal restores; the provider's backup is the faster path to a recovery point. |
| **The object store (the upload bucket)** | The managed bucket the uploaded bytes live in, reached through the storage adapter (`services/storage.py`). The rehearsal's stand-in is a local S3-compatible service; the managed deployment has no upload volume at all. | A daily copy of the bucket's objects into the backup store, encrypted, on the same schedule as the database. |

**Not backed up, on purpose:**

- **Redis.** Its state is rebuildable (D3): the durable `job_queue` rows live in the database dump and `queue:jobs` carries only a wake-up nudge, so a restored deployment resumes from the table. The instance's own durability settings (`maxmemory-policy noeviction`, `appendonly yes`) stay an operator check on the managed instance.
- **The SPA.** It is a build artifact, rebuilt from the release commit.
- **Container images.** Rebuilt from the same commit.
- **Third-party data.** Stripe, the LLM/embedding providers and the mail provider hold their own copies under their own retention; a restore here does not restore or delete theirs.

## 2. The daily schedule

D3 fixes the interval: **encrypted daily backups**, which is exactly the **RPO 24 h** objective — there is no margin in it, so the schedule must not slip. A snapshot taken at 03:00 that runs at 05:00 is a 26-hour gap and breaks the objective.

Two things must be configured by the operator, in the provider's console:

1. **Managed PostgreSQL**: automated backups on a 24-hour schedule, with a point-in-time-recovery window of **at least 24 hours** so a recovery point inside the day is reachable. The daily schedule is the floor, not the target — a PITR window longer than 24 h reduces the data loss after an incident without changing the stated RPO.
2. **The object store**: a daily copy of the bucket's objects into the backup store. It must be on the **same schedule as the database**, because a database snapshot with no matching objects is a half-restored system — which is exactly what the rehearsal's upload-to-row check catches.

Both must run unattended and must page or alert on failure. A backup that failed silently is a backup that does not exist.

## 3. Encryption and access control

- **At rest:** the managed provider encrypts the database's storage and the backup store's objects. That is the provider's setting and the operator's responsibility; this repository cannot verify it. It must be confirmed in the provider console before launch.
- **The rehearsal's own export path** encrypts what it writes with `openssl enc -aes-256-cbc -pbkdf2` (200 000 iterations, salted). The passphrase comes from the environment and is handed to `openssl` by name (`-pass env:…`), so it appears in no process list, no artifact, no log and no report. In the deployment the equivalent secret belongs in the secret store, never in a container image, a repository file or a shell history.
- **Access:** the backup store is readable by the owner and by the deployment's backup credentials only. No application runtime credential may read it, no API route exposes it, and the application has no code that reads or writes a backup. The passphrase is not one of the application's secrets and must not be reused from one.
- **Transport:** copies leave the provider's network encrypted; a restore into staging uses the same encrypted artifact, not a plaintext copy over an unencrypted channel.

## 4. Retention: 30 days, and who enforces it

D7: **backups are kept 30 days.** Expiry is enforced **by the backup schedule (the provider's lifecycle rule), not by the application** — the application runs no backup scheduler and has no backup job to disable or reconfigure. The operator must therefore confirm three things in the provider console:

1. backups expire after 30 days (a shorter window breaks the D7 promise to a data subject; a longer one keeps deleted data longer than D7 allows);
2. the expiry applies to the upload-volume copies as well as the database backups;
3. expired objects are actually deleted, and the console reports the deletion.

The rehearsal exercises the same 30-day rule on its own backup store: it writes artifacts dated 0, 29, 31 and 45 days old and checks that exactly the two older ones are expired and the others are kept. That is the rule, not the deployed enforcement.

## 5. Restore runbook

**Restore to isolated staging first. Never restore onto the database the team cares about, and never restore "in place" as the first move.** A restore that is tried directly in production has no way to fail safely.

**Step 0 — decide and announce.** The owner decides that a restore is needed and opens the incident. Record the recovery point being targeted and why the live state is being abandoned.

**Step 1 — restore into isolated staging.** Restore the database into a fresh, empty staging instance (never over an existing database) and the bucket's objects into a fresh, empty bucket. The rehearsal script does exactly this against two throwaway databases; for the managed deployment the equivalent is a provider-side restore into a new instance plus a copy of the bucket's objects into an empty bucket.

**Step 2 — verify before anything points at it.** These are the rehearsal's checks, and they are the pass conditions:

- the restored `alembic_version` equals the single head **read from the migration chain**, and `alembic upgrade head` against the restored database is a no-op;
- the PostgreSQL and pgvector versions match the ones the data was written with;
- every application table's row count matches the source, table by table;
- every `attachments` row has its object in the restored bucket, and every restored object has a row;
- the application boots against the restored database and `/health` and `/health/ready` answer with a live database;
- for any company whose data was erased after the backup was taken, the erasure is **re-applied** to the restored copy (see §7).

**Step 3 — reconcile Redis.** Redis is not restored. Let the restored `job_queue` rows rebuild the queue, and check the managed Redis instance's `maxmemory-policy` and `appendonly` before traffic returns — a `queue:jobs` that can be evicted is a lost backlog.

**Step 4 — cut over.** Point the API and worker at the restored database and the restored bucket, then start the API first and the worker second, and watch `/health/ready` and the queue depth. Do not re-point the live database: the restored instance becomes the live one.

**Step 5 — record the evidence.** The recovery point, the times, the integrity checks and the owner — the same shape as [`restore-evidence.md`](../scripts/v6_42/evidence/restore-evidence.md). A restore without recorded evidence is not a completed restore.

## 6. RPO and RTO, and what the rehearsal's numbers mean

| Objective | Value | Where it comes from |
|---|---|---|
| **RPO** (recovery point objective) | **24 hours** | [D3](preflight-v6.md#recorded-decision-d3) |
| **RTO** (recovery time objective) | **8 hours** | [D3](preflight-v6.md#recorded-decision-d3) |
| Availability target | 99.5% monthly | [D3](preflight-v6.md#recorded-decision-d3) |

The recorded rehearsal measured a backup and a restore of a rehearsal-sized database and compared them against these objectives; the numbers are in the evidence file and are not copied here, because a copied number goes stale. What the comparison means:

- **The RPO is met by the schedule, not by the restore.** A daily backup means the worst-case loss is 24 hours. The restore speed does not change that; a faster restore does not reduce the data loss.
- **The RTO is met with a very large margin at rehearsal size** — the restore of a small database takes seconds against an 8-hour budget. That margin is *not* evidence for the production RTO: a production restore is bounded by the data volume and the provider's restore throughput, which are orders of magnitude apart from a rehearsal-sized database.
- **Therefore the production restore must be re-measured** on the managed deployment, at production data volume, before launch. Until that measurement exists, the 8-hour RTO is an objective the deployment has not yet demonstrated — and the rehearsal says so rather than implying otherwise.

## 7. Deletion, erasure and privacy inside backups (D7)

- **In the live system, deletion is immediate.** The erasure and retention services remove the product rows and unlink the upload bytes at once.
- **Inside a backup, deleted data survives until the backup expires.** D7 fixes that window at **30 days**: a data-subject deletion is complete in the live system at once and complete in backups within 30 days. This must be stated in the privacy notice (V6-41 owns the wording).
- **A restore brings deleted data back.** This is the consequence the restore runbook has to handle: restoring a backup taken before an erasure resurrects that data. The pass condition in §5 step 2 is therefore that the erasure is **re-applied to the restored copy** before the restored instance serves traffic, and the restore is recorded with which companies were re-erased.
- **The 1-year audit trail is not affected by the 30-day backup window.** `platform_audit_logs` and `tenant_audit_logs` are retained for a year in the live database (D7); a backup older than 30 days does not exist, so an audit row older than the backup window can only be read from the live database's own retention, not from a restore.

## 8. A successful backup job does not prove a backup is usable

**Backup success is not restore evidence** (plan invariant #8). A backup job
reporting success says that a job ran, not that the artifact can be restored.
The job can succeed and the artifact still be unusable:

- the artifact is corrupt, truncated, or was written with a different passphrase than the one the operator has;
- the backup covers the database but not the bucket's objects, so half the tenant's content is missing;
- the dump's Alembic version is behind the code that will run against it, so the application starts against a schema it does not expect;
- the dump restores but the pgvector version differs, so the embeddings do not load;
- the restore was never actually run — the backup was only ever *taken*;
- the backup is older than anyone believes, because the schedule silently stopped.

Only a **performed restore, with recorded integrity checks, an owner and a date**, closes that gap. The rehearsal in this repository is exactly that, against disposable infrastructure — see §9.

## 9. What this repository's rehearsal proves, and what it cannot

**It proves the procedure.** That a logical dump and an archive of the uploaded objects taken from this application restore into a separate database with the right Alembic state, the same rows in every table and the same objects, that the upload-to-row check catches a half-restore (a negative control runs it against an empty store and it must fail), that the application boots against the restored database, and that the 30-day expiry rule expires what it should. The rehearsal runs against the local backend of the storage adapter (its own throwaway directory); the managed deployment's objects are backed up by the provider, and that copy is an operator action below.

**It cannot prove the managed deployment.** These remain operator actions, each to be confirmed in the provider console and recorded before launch:

- that the managed PostgreSQL instance really takes daily backups, with the PITR window D3 requires;
- that the provider encrypts the storage and the backup objects at rest;
- that the object store's daily copy of the bucket actually runs and completes;
- that the backup store's 30-day lifecycle rule deletes what it should;
- that a restore of a production-sized database completes inside the 8-hour RTO;
- that the restored instance is reachable on the private network with the right credentials and no public listener.

The rehearsal's measured numbers are therefore a **procedure proof on disposable infrastructure**, and the evidence the launch needs is the same rehearsal run against the managed deployment's own backups, recorded in the same shape.

## 10. Owner, review and related records

- **Owner:** Jacky (repository owner) — the named owner of the operational rows [R4](risk-register-v6.md#r4) and [R8](risk-register-v6.md#r8), and the privacy/legal owner under D7.
- **Review:** the rehearsal is re-run after every migration that changes the schema, after every change to the backup configuration, and at least once per quarter; the evidence is replaced each time.
- **Related records:** the target topology and the restore path are in [`docs/architecture-v6.md`](architecture-v6.md) (§1 and §4); the deployment and rollback order is V6-40's; the incident and recovery runbooks are V6-43's; the customer-facing privacy wording is V6-41's.
