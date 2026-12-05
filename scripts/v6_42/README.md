# V6-42 · Backup and restore rehearsal

A **restore**, not a backup-and-hope. The rehearsal takes a backup of a
database it created itself and then restores it into a **second, separate**
throwaway database, and checks what came back: the Alembic state, every
table's row count, the upload-to-row consistency, and whether the application
boots against the restored database.

Plan invariant #8 — *"Backup success is not restore evidence. Recovery tests
use isolated disposable/staging infrastructure and never overwrite a database
the team cares about"* — is why this script owns two databases and drops them
itself, and why the operator-facing procedure lives in
[`docs/backup-restore-v6.md`](../../docs/backup-restore-v6.md).

## Run it

```bash
V6_42_BACKUP_PASSPHRASE='…' bash scripts/v6_42/run.sh
V6_42_BACKUP_PASSPHRASE='…' bash scripts/v6_42/run.sh --keep   # keep the databases
```

The evidence lands in [`evidence/`](evidence): `restore-evidence.json` (machine
-readable) and `restore-evidence.md` (the short report). Exit codes: `0` every
check passed, `1` a check failed, `2` the run was refused.

## What it owns

| Thing | Name | Lifetime |
|---|---|---|
| Source database | `v6_backup_source` (`V6_42_SOURCE_DB`) | created, dumped, dropped |
| Restore database | `v6_backup_restore` (`V6_42_RESTORE_DB`) | created, restored into, dropped |
| Upload volume | a temporary `uploads/` directory | written, archived, deleted |
| Backup store | a temporary `backups/` directory | written, expired, deleted |

Both database names must start with `v6_backup_`. `scripts/db_guard.require_disposable`
checks that **before any connection is opened** and exits 2 otherwise, so a
production name, `postgres` or the development database is a refusal rather
than a dropped database:

```console
$ V6_42_SOURCE_DB=site_gpt_db bash scripts/v6_42/run.sh
refusing scripts/v6_42/rehearse.py: database 'site_gpt_db' does not start with
'v6_backup_'; this script drops databases and may only touch its own
$ echo $?
2
```

## Which tools it uses

* **`pg_dump` / `psql`** — from the host `PATH` when they are installed. This
  machine has neither, so the script falls back to the **`postgres:16-alpine`
  container** (override with `V6_42_PG_IMAGE`), whose client reaches the
  host's PostgreSQL over `host.docker.internal` (`V6_42_CONTAINER_HOST`). The
  connection travels in the environment (PGHOST/PGPORT/PGUSER/PGPASSWORD/
  PGDATABASE) and, for the container, in an `--env-file` with mode 0600 — the
  password is in no process list.
* **`openssl enc`** — AES-256-CBC with PBKDF2 (200 000 iterations) and a salt.
  The passphrase comes from the environment variable `V6_42_BACKUP_PASSPHRASE`
  and is handed to `openssl` by name (`-pass env:…`), never on argv. The
  plaintext dump and archive never touch the disk: both are piped straight
  into `openssl`, and the restore pipes `openssl` straight into `psql`/`tar`.
* **`tar`**, **`python -m alembic`**, **`python -m uvicorn`** — as on the
  host.

## What it checks

1. The encrypted dump and the encrypted upload archive decrypt to the same
   bytes they were created from (SHA-256 on both sides).
2. The restored `alembic_version` equals the single head **read from the
   migration chain**, and `alembic upgrade head` against the restored database
   is a no-op.
3. The restored database runs the same PostgreSQL and pgvector versions.
4. Every application table's row count matches the source — table by table,
   not as a total.
5. Every `attachments` row has its file in the restored upload volume and
   every restored file has a row, plus a **negative control**: the same check
   against a deliberately empty volume must fail, or it proves nothing.
6. The application boots against the restored database and answers `/health`
   and `/health/ready`.
7. The 30-day expiry expires exactly the artifacts older than the cutoff.

## What it does not do

* It does not configure the managed provider's backup schedule, encryption at
  rest or lifecycle rule. Those are operator actions, described in
  [`docs/backup-restore-v6.md`](../../docs/backup-restore-v6.md).
* It does not restore Redis. Redis state is rebuildable and is not in the
  backup (D3): the durable `job_queue` rows are in the database dump and
  `queue:jobs` carries only a wake-up nudge, so a restored deployment resumes
  from the table.
* It does not measure a production-sized restore. The measured numbers are
  for a rehearsal-sized database; the real restore must be re-measured on the
  managed deployment.
