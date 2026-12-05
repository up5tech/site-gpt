# V6-20 — background-job delivery matrix (evidence)

| | |
|---|---|
| Status | **Evidence for V6-20, with D9's mechanism implemented through the row-plus-nudge cutover.** D9 chose C ([Recorded decision D9](preflight-v6.md#recorded-decision-d9)): the row is the job and Redis is only a wake-up nudge. `SqlDelivery` became the shipped implementation on 2026-11-30; the cutover, polling, lease renewal, reaper and unknown-type settling are recorded in the current-implementation section below. The matrix, rehearsal and runbook are the pre-cutover evidence (2026-11-23/26/27), kept for the record; where they disagree with the current section, the current section wins. **V6-20 is done (2026-12-05):** the replay CLI (`scripts/jobs.py`) and the `job_queue` view in `GET /api/ops/status` are implemented, and the seven-scenario matrix's second full run records **40 PASS, 0 CAUGHT, 0 INCONCLUSIVE, 2 N/A** (`scripts/v6_20_matrix/`, recorded below). The first run's eight caught rows are all addressed: the `sitemap_scan` failed fetch and the `ingest` re-embedding are fixed in code, a total `insights` outage now fails the job, and the two `digest` windows are measured against the per-recipient retry D-1/D-2 chose rather than against a job retry the at-most-once profile cannot make. Every provider and the mail server stay local stubs, and no staging or two-worker contention run is part of this evidence. |
| Snapshot | Pre-cutover readings were taken on `feat/v6` at `3a4dbde`, Alembic head `0b22b30bf930` (2026-11-23); findings 1, 8 and 9 were then fixed on the same branch (`e4bdc21`, `ab7cb8a`, `88860c6`). **Cutover snapshot (2026-11-30):** working tree on `feat/v6` above `fb2bfea`, Alembic head `8f4c2d7a91e6` (M14); suite **82 modules / 1415 tests (14 skipped, 0 failures)**, `node --test tests/*.mjs` **46/46** (unchanged; no JS changed). |
| Queue | `enqueue_job` writes one `job_queue` row (`enqueue_row` → `job_queue.enqueue`; a live or `dead` row for the same `(type, natural_key)` suppresses the write), then `LPUSH`es only `{"type":"wake"}`. The consumer `BRPOP`s with `WORKER_QUEUE_POP_TIMEOUT_SECONDS`, claims the next due row with `SELECT … FOR UPDATE SKIP LOCKED` under a 30-minute lease, settles it with `complete`/`fail` (retry profile or `dead`), renews the lease every 10 minutes while a handler runs, and a reaper returns expired leases every 60 seconds. A pre-cutover message is drained into a row; a failed drain/claim re-pushes the raw message. `lpush` + `brpop` keeps nudges FIFO, and a lost nudge costs one poll. |
| Readings | Pre-cutover: `worker.py`, `services/redis.py`, `services/ingest_claim.py`, `services/digest.py`, `services/topics.py`, `services/insights.py`, `services/retention.py`, `services/sitemap.py`, `services/mail.py`; the matrix's crash column is what those paths implied, with no crash injected. Cutover: `worker.py`, `services/delivery.py`, `services/job_queue.py`, `services/redis.py`, `alembic/versions/8f4c2d7a91e6_v6_m14_job_queue.py`, `tests/test_worker_cutover.py`, `tests/test_job_queue.py`. |

## Current implementation — row-plus-nudge cutover (2026-11-30)

The sections below record the pre-cutover queue and the seam built ahead of D9. This section records what replaced them. Where the two disagree, this section is current.

### The row is the job; Redis is the nudge

`enqueue_job` is two steps:

1. `enqueue_row` writes one `job_queue` row through `job_queue.enqueue`, keyed by the job's natural key (`website:<id>`, `company:<id>`, or `company:<id>:<period_start>`). The partial unique index over the live states (`queued`, `processing`, `dead`) makes a producer tick during a live or stopped job a no-op; `enqueue_job` then pushes nothing.
2. Only when a row was created does it `LPUSH` `{"type":"wake"}` to `queue:jobs`. The nudge carries no job identity or payload. A lost nudge costs one poll (the `BRPOP` timeout), and a failed push is logged (`queue.nudge_failed`) without failing the producer: the row is already durable.

The row carries `type`, `natural_key`, `payload` (ids and parameters only), `state` (`queued`/`processing`/`done`/`dead`), `attempt`, `max_attempts`, `not_before`, `lease_owner`, `lease_expires_at`, `last_error` and `finished_at`. Retry profiles are D9's: `ingest` 6 attempts (1 m/5 m/30 m/2 h/6 h), periodic types 4 (1 m/15 m/2 h), `digest` 1 per period. A `fail` with no retry left parks the row `dead`, and the live-key index keeps the next producer tick from minting a fresh job for that key.

### Polling, claiming and lease renewal

The consumer `BRPOP`s `queue:jobs` with `WORKER_QUEUE_POP_TIMEOUT_SECONDS` and calls `SqlDelivery.claim`:

- A `wake` nudge, or no message on the timeout, claims the oldest due row: `state='queued'`, `not_before <= now`, ordered by `not_before` then `created_at`, with `SELECT … FOR UPDATE SKIP LOCKED`. The claim stamps `processing`, the owner (`<hostname>:<pid>`) and a 30-minute lease. A nudge needs no per-job data; the row supplies it.
- A message with any other `type` is a pre-cutover payload or a hand push. `claim` first drains it into a row (an ad-hoc key when its ids are missing), then claims the oldest due row — which may be an earlier backlog row, not necessarily the one just drained. That is what keeps `queue:jobs` drained through the cutover.
- `None` means nothing is due; the loop polls again.
- If the drain or claim raises, the raw popped message is `LPUSH`ed back to `queue:jobs` before a 2-second retry pause, so a transient database error cannot lose the only copy of a pre-cutover job. Re-pushing is idempotent for a well-formed payload: the natural key suppresses the second drain. A nudge is not re-pushed because its row already exists. If Redis is unavailable for the re-push, the error is logged (`worker.job.requeue_failed`).

While a handler runs, `_renew_lease_while` renews the lease every `CLAIM_LEASE/3` (10 minutes). If `renew_lease` finds the row no longer owned by this process, it logs `worker.lease_lost` and stops; the handler keeps running, and its late completion/failure is refused by the owner guard. `reaper_loop` runs every 60 seconds and returns expired `processing` rows to `queued` (`worker.jobs.reaped`), so a killed worker's in-flight job becomes available again without waiting for its producer's next tick. `complete` moves the row to `done`; `fail` records the error and applies the profile (retry at `not_before`, or `dead`). Both are owner-guarded, so a reaped worker cannot settle a row another worker now holds. `fail` writes the one `worker.job.failed` event and the V6-21 counter; a lost lease does neither.

### Unknown types are settled

A claimed row whose `type` has no `_JOB_HANDLERS` entry logs `worker.job.unknown` with `job_id`, `job_type` and the row's `attempt`, then calls `complete`; it writes no `worker.job.failed` event and does not move the failure counter. A pre-cutover message of an unknown type is drained into a row and marked `done`. The warning is its trace.

### Tests and the recorded run

- `tests/test_job_queue.py` — 14 PostgreSQL cases: enqueue suppression, `SKIP LOCKED` claiming, the three retry profiles, reaping, renewal and terminal state. It skips without `JOB_QUEUE_TEST_DATABASE_URL` and was run **14/14** against a throwaway `pgvector/pgvector:pg16` database.
- `tests/test_digest_recipients_postgres.py` — 9 PostgreSQL cases for the per-recipient rows: the model's unique index and check constraint as the server builds them, a second row for one recipient in one period refused, a losing insert race caught by the index, another recipient/period/company still distinct, two settled rows with a cleared address coexisting, the replay's `SELECT … FOR UPDATE` blocking a second session (`nowait`), and `digest.replay_recipient` itself timing out while another session holds the row — so the blocking query is the service's, not a copy. It skips without `JOB_QUEUE_TEST_DATABASE_URL` and was run **9/9** against a throwaway `pgvector/pgvector:pg16` database (alongside the job-queue module, 23/23 together).
- `tests/test_digest_smtp_sink.py` — 4 cases against a real loopback SMTP sink (`127.0.0.1`, ephemeral port, nothing patched between `send_period`/`replay_recipient` and aiosmtplib): a two-recipient send delivers exactly two messages, one per `RCPT TO`, with the delivered rows' addresses cleared and the claim stamped; one replay of a `sending` row delivers exactly one more message, stamps the period as the last outstanding row, and a second replay of the now-`sent` row is refused without a third; a `550` on one `RCPT` leaves that row `pending` with `phase=pre_data class=SMTPRecipientsRefused` (D-1 through a real server) and the next digest hour mails only that row, completing the period; and re-arming a dead `digest` job through `job_queue.replay` plus `worker.handle_digest` sends nothing — once because the claim is stamped, and once with the claim reopened, where the existing `sent` rows are reused and skipped. It runs in the ordinary suite — no external host, no credentials.
- `tests/test_worker_cutover.py` — 8 cases running the real `worker()` and `SqlDelivery` on an in-memory SQLite job table: a row with no message (lost nudge), a nudge, a legacy drain, a failed drain and a failed claim re-pushing the raw message, a handler failure left as a retry, renewal while a handler sleeps, and the reaper loop.
- `tests/test_worker_delivery.py` keeps the seam/consumer contract on `NullDelivery` (the harness stubs `worker.SqlDelivery`); `tests/test_redis_helpers.py` pins row-first enqueue, suppression, the nudge payload, a failed nudge and the SQLite row/natural key.

Recorded 2026-11-30 on the `feat/v6` working tree above `fb2bfea`, Alembic head `8f4c2d7a91e6` (M14): **82 Python test modules / 1415 tests (14 skipped, 0 failures)**, `node --test tests/*.mjs` **46/46**, `python3 scripts/check_v6_doc_links.py` **OK**. The 14 skips are the PostgreSQL-only job-queue module; its separate run was 14/14. No live Redis or production database was used: the cutover tests use a fake Redis surface and SQLite.

### What remains open

**Closed 2026-12-05.** D9's matrix has two full runs on disposable infrastructure — the first (2026-12-01, *Seven-scenario matrix run* below) at 32 PASS / 8 CAUGHT / 2 N/A, and the second (2026-12-05, *Second full run* below) at **40 PASS / 0 CAUGHT / 2 N/A**. The first run's caught rows were open work, not closure; each one is addressed below or fixed in code. **One is now fixed in code (2026-12-04):** `sitemap_scan` no longer reports a failed fetch as `nothing changed` — `handle_sitemap_scan` asks `extract_urls_from_sitemap` for `raise_on_error=True`, logs `sitemap.fetch_failed` and lets the raise fail the job, so the queue retries it and dead-letters it if it never succeeds, while a genuinely empty sitemap still returns before touching a row; `tests/test_sitemap_scan.py::test_a_failed_fetch_fails_the_job_and_keeps_every_row` drives the shipped fetcher against a raising transport. The rest were open at that point and are addressed below: three types absorbed a transient provider failure and settled `done` (`ingest`, `topic_clusters`, `insights`), `ingest` re-crawled on redelivery and repeated provider calls after a crash, and `digest` repeated a send when the crash landed between the mail and `sent_at`. The *Second full run* section records the code changes and their measurements. The replay transition is implemented: `job_queue.replay`, reached as `scripts/jobs.py replay --job-id … --actor …`, keeps `attempt`, raises `max_attempts` by one profile's attempt count, clamps the delay, returns a `dead` row to `queued` with `not_before = now` and writes one `platform_audit_logs` row, while `scripts/jobs.py dead --limit` lists the stopped rows. The `digest_recipients` narrow case §5a covers is built too, as its own command: the sender and the per-recipient replay exist, and `scripts/jobs.py replay-recipient` is the path for one stuck recipient. R5's visibility clause is met by `GET /api/ops/status`, which carries `job_queue.queue_snapshot`: counts by live state, the newest stopped rows with attempt and stop time, the oldest queued and stopped ages, and the rows `processing` past their lease, alerted as `queue.dead_rows` (warning) and `queue.lease_expired` (critical). The handler-side windows the first run caught are now closed or answered, and the second run re-measures them: `ingest` no longer re-embeds an unchanged page (so a redelivered job keeps its chunks at zero provider cost), a run of `insights` that classified nothing raises `InsightsRunFailed` instead of settling `done`, `handle_digest` writes a `digest.period_unsent` warning when a period reached nobody, and the `digest` crash windows are read from `digest_recipients` (`pending` retries at the next digest hour, `sending` is the operator's replay) instead of from a job-level retry the one-attempt profile cannot do. The pre-cutover sections below remain the evidence for the mechanism those runs replaced.

## Second full run — 2026-12-05 (40 PASS, 0 CAUGHT)

Same harness, same seven scenarios, six types, on its own throwaway PostgreSQL database and its own `redis:6.2` container. **40 PASS, 0 CAUGHT, 0 INCONCLUSIVE, 2 N/A** — the two N/A rows are `retention` scenarios 3 and 5, which have no external effect or provider to duplicate or fail. The run started 2026-12-05T02:48:32Z on `56146c5` plus the working-tree changes below; the harness printed the commit cell itself.

What changed between the runs, and why each change is a measurement rather than a relabel:

- **`ingest` idempotence (scenarios 3 and 4).** `handle_ingest` compares a crawled page with the stored `documents.content` before embedding: an unchanged page whose chunks exist is skipped (`ingest.completed` now carries `unchanged_pages`/`unchanged_extra_documents`). Scenario 3 shows the retry embedding only the page the kill left unfinished (one provider call per document, no page repeated), and scenario 4 shows a second delivery changing no row at zero provider cost. Scenario 4's rubric also stopped demanding that a second delivery skip the *crawl*: crawling on demand is the job, so the property is effect idempotence (rows and chunks compared, not the read).
- **A total `insights` outage fails the job.** `run_for_company` still records a failed batch instead of raising, so one bad batch cannot stop the others, but a run that claimed conversations and classified none now raises `services.insights.InsightsRunFailed`; `handle_insights` lets it out and the queue records attempt 1 and retries (`tests/test_worker_idempotence.py`, `tests/test_worker_insights.py`). A partial run still settles.
- **A transient failure that outlives the provider client's retries.** The first run's `fail_once` was answered by the OpenAI client's own retries — `ingest` recorded three calls for two documents — so the handler never saw an error and the row settled `done`. The stub gained `fail_first:<n>`, which fails the first *n* calls across both routes, and scenario 5 uses three: the first attempt fails, the retry succeeds, and the row shows `attempt: 1` with one `worker.job.failed`.
- **`digest` windows read from the recipient rows.** Scenario 5 passes when the failure left a `pending` recipient (the next digest hour sends it) or a `sending` one (D-3's replay, correct at-most-once); scenario 2 additionally proves recovery: after the claim ages past `DIGEST_CHECK_SECONDS`, the next producer tick sends the week exactly once, and the fresh claim is never taken over — the duplicate-mail guard.
- **A poison job's terminal state.** The harness now waits on a deadline rather than 12 ticks, because `ingest` has six attempts and a loaded machine reached only attempt 5 before the loop ended.
- **`digest` visibility.** `handle_digest` logs `digest.period_unsent` at WARNING with the four counts when a period did not reach every recipient; the telemetry that reads those events is V6-21's.

What this run still does not show: every provider, the mail server and the crawled site are local stubs, so it proves the mechanism on this tree rather than a real provider's timeouts or rate limits; it is one worker on one host, so it says nothing about two workers racing for the same row; and it spends no real money and sends no real mail.

## Seven-scenario matrix run — 2026-12-01

`preflight-v6.md` §6 names seven scenarios. This is the first run that exercises all seven against all six types, on disposable infrastructure. The harness is `scripts/v6_20_matrix/` and its README states what it stubs.

- **Run:** started 2026-12-01T04:01:27Z on `feat/v6` at `df519b0`, with the harness in the same commit.
- **Database:** `v6_gate_2g_matrix` on `127.0.0.1:5432`, created, migrated to Alembic head `8f4c2d7a91e6`, dropped at the end. **Redis:** its own `redis:6.2` container on a random loopback port, flushed before and after every scenario, removed at the end. No live Redis and no production database were involved.
- **The worker is real:** a `site_gpt.app.worker` subprocess started from a `-c` snippet in its own session and killed with `kill -9`. The scenarios read `job_queue` rows by id, the worker's `worker.*` log events, and each type's own tables.
- **The stubs:** an HTTP provider serving the chat/embeddings shape in `ok`, `fail` and `fail_once` modes, an SMTP sink that accepts without AUTH, and a local `PageServer` for the site under crawl, with the SSRF guard patched to allow loopback **in the worker subprocess only**.
- **The clocks it fakes, and only these:** the reaper's lease is backdated by −1 min instead of waiting `CLAIM_LEASE` (30 min); a retry's `not_before` by −1 min instead of the profile's backoff (up to 8 h); and, for one `digest` scenario, the `digest_log` claim by −2 h so it is older than `DIGEST_CHECK_SECONDS`.

**Totals: 32 PASS, 8 CAUGHT, 2 N/A, 0 INCONCLUSIVE, 0 UNRUN.** A CAUGHT row is evidence, not a closure: it says the run reached a window the matrix exists to find. Neither R5 nor V6-20 closed on that run; the *Second full run* (2026-12-05) is what closed them and signed gate V6-2G box 1.

### Per-type verdicts

**`retention`** — 5 PASS, 2 N/A.

| # | Scenario | Verdict | What the run saw |
|---|---|---|---|
| 1 | Crash before the handler's first commit | **PASS** | the row survived the kill, was re-delivered by the reaper and completed; no side effect before the kill |
| 2 | Crash during the handler | **PASS** | the purge resumed from its own committed batches and removed every expired row once (12 000 → 3 000 → 0) |
| 3 | Crash after the external effect, before acknowledgement | **N/A** | this type has no external send or provider call, so there is no duplicate to observe |
| 4 | Crash after the commit, before the acknowledgement | **PASS** | the second purge deleted nothing: the cutoff had nothing left to remove |
| 5 | Transient provider or database failure | **N/A** | no provider or HTTP dependency is on this type's path, so the harness has no transient to inject |
| 6 | Poison job (deterministic failure) | **PASS** | bounded at 4 attempts, parked dead with the error kept, the next producer tick wrote nothing, and the row is in the ops view |
| 7 | Duplicate delivery | **PASS** | the duplicate was drained into the live row instead of running twice |

**`ingest`** — 4 PASS, 3 CAUGHT.

| # | Scenario | Verdict | What the run saw |
|---|---|---|---|
| 1 | Crash before the handler's first commit | **PASS** | the row survived the kill, was re-delivered by the reaper and completed; no side effect before the kill |
| 2 | Crash during the handler | **PASS** | the retry completed the work and the partial state stayed the one the type documents |
| 3 | Crash after the external effect, before acknowledgement | **CAUGHT** | the retry repeated the llm effect: 2 calls before the kill, 4 after, 2 duplicates |
| 4 | Crash after the commit, before the acknowledgement | **CAUGHT** | the second delivery re-crawled and re-embedded the site (2 provider call(s)); `handle_ingest` does not consult `claim_ingest` |
| 5 | Transient provider or database failure | **CAUGHT** | the injected llm failure was absorbed: the row settled `done` at attempt 0 with 0 `worker.job.failed` events, and `websites.ingest_status` still read `completed` |
| 6 | Poison job (deterministic failure) | **PASS** | bounded at 6 attempts, parked dead with the error kept, the next producer tick wrote nothing, and the row is in the ops view |
| 7 | Duplicate delivery | **PASS** | the duplicate was drained into the live row instead of running twice |

**`sitemap_scan`** — 6 PASS, 1 CAUGHT.

| # | Scenario | Verdict | What the run saw |
|---|---|---|---|
| 1 | Crash before the handler's first commit | **PASS** | the row survived the kill, was re-delivered by the reaper and completed; no side effect before the kill |
| 2 | Crash during the handler | **PASS** | the retry completed the work and the partial state stayed the one the type documents |
| 3 | Crash after the external effect, before acknowledgement | **PASS** | the retry refetched the sitemap, which is a read: no row changed and no ingest was queued twice |
| 4 | Crash after the commit, before the acknowledgement | **PASS** | the second scan found an empty diff: it refetched, and no page was added or retired twice |
| 5 | Transient provider or database failure | **CAUGHT** | a failed fetch completes the job as 'nothing changed': no failure is recorded and no retry follows |
| 6 | Poison job (deterministic failure) | **PASS** | bounded at 4 attempts, parked dead with the error kept, the next producer tick wrote nothing, and the row is in the ops view |
| 7 | Duplicate delivery | **PASS** | the duplicate was drained into the live row instead of running twice |

**`digest`** — 5 PASS, 2 CAUGHT.

| # | Scenario | Verdict | What the run saw |
|---|---|---|---|
| 1 | Crash before the handler's first commit | **PASS** | the row survived the kill, was re-delivered by the reaper and completed; no side effect before the kill |
| 2 | Crash during the handler | **PASS** | the retry took the stale claim over and stamped the period sent (this row is a race: the previous run caught it, below) |
| 3 | Crash after the external effect, before acknowledgement | **CAUGHT** | the retry repeated the mail effect once: 2 mails for one period (1 duplicate) |
| 4 | Crash after the commit, before the acknowledgement | **PASS** | `digest_log.sent_at` made the second delivery a no-op: no second email |
| 5 | Transient provider or database failure | **CAUGHT** | the injected mail failure was absorbed: the row settled `done` at attempt 0 with 0 `worker.job.failed` events, the claim was deleted and no mail was sent |
| 6 | Poison job (deterministic failure) | **PASS** | bounded at 1 attempt, parked dead with the error kept, the next producer tick wrote nothing, and the row is in the ops view |
| 7 | Duplicate delivery | **PASS** | the duplicate was drained into the live row instead of running twice |

**`topic_clusters`** — 6 PASS, 1 CAUGHT.

| # | Scenario | Verdict | What the run saw |
|---|---|---|---|
| 1 | Crash before the handler's first commit | **PASS** | the row survived the kill, was re-delivered by the reaper and completed; no side effect before the kill |
| 2 | Crash during the handler | **PASS** | the retry completed the work and the partial state stayed the one the type documents |
| 3 | Crash after the external effect, before acknowledgement | **PASS** | the retry after the llm effect did not repeat it: the run row is the gate |
| 4 | Crash after the commit, before the acknowledgement | **PASS** | the completed run row made the second delivery a no-op |
| 5 | Transient provider or database failure | **CAUGHT** | the injected llm failure was absorbed: the row settled `done` at attempt 0 with 0 `worker.job.failed` events, and the window's run still read `completed` with its clusters written |
| 6 | Poison job (deterministic failure) | **PASS** | bounded at 4 attempts, parked dead with the error kept, the next producer tick wrote nothing, and the row is in the ops view |
| 7 | Duplicate delivery | **PASS** | the duplicate was drained into the live row instead of running twice |

**`insights`** — 6 PASS, 1 CAUGHT.

| # | Scenario | Verdict | What the run saw |
|---|---|---|---|
| 1 | Crash before the handler's first commit | **PASS** | the row survived the kill, was re-delivered by the reaper and completed; no side effect before the kill |
| 2 | Crash during the handler | **PASS** | the retry completed the work and the partial state stayed the one the type documents |
| 3 | Crash after the external effect, before acknowledgement | **PASS** | the retry after the llm effect did not repeat it: the per-conversation claim is the gate |
| 4 | Crash after the commit, before the acknowledgement | **PASS** | the second delivery classified nothing new |
| 5 | Transient provider or database failure | **CAUGHT** | the injected llm failure was absorbed: the row settled `done` at attempt 0 with 0 `worker.job.failed` events, and all 8 conversations still landed `completed` |
| 6 | Poison job (deterministic failure) | **PASS** | bounded at 4 attempts, parked dead with the error kept, the next producer tick wrote nothing, and the row is in the ops view |
| 7 | Duplicate delivery | **PASS** | the duplicate was drained into the live row instead of running twice |

### What the eight CAUGHT rows are

**1. Four types absorb a transient provider failure and report success** (`ingest`, `digest`, `topic_clusters`, `insights`; scenario 5). The stub answers the first call with a 500 and the rest normally. In every case the job row settled `done` at `attempt 0` with **zero** `worker.job.failed` events, because the handler catches the error and finishes: `ingest` ended with `websites.ingest_status=completed`, `topic_clusters` with a completed run and its clusters written, `insights` with 8 of 8 conversations labelled. The queue retries what a handler raises, and these handlers do not raise. For `digest` the handler also deletes the claim when every send failed, so the period is not lost — `period_settled` is false and the next `digest_hour` queues it again — but nothing told the operator that a whole week's mail did not go out.

**2. `sitemap_scan` reports a failed fetch as `nothing changed`** (scenario 5). The handler's own rule is that a failed or empty fetch is a no-op, and the run confirms the consequence: one `done` row, no failure event, no retry, and a sitemap that has been unreachable for a week looks exactly like one with no changes. **Fixed 2026-12-04:** the handler now fetches with `raise_on_error=True`, logs `sitemap.fetch_failed` and re-raises, so the row fails and the queue retries it; only an empty *successful* fetch stays a no-op (D7's fail-safe is untouched). The matrix has not been re-run, so this row is fixed in code with a unit test, not closed in the recorded run.

**3. `digest` repeats a send in the crash window** (scenario 3). The harness holds the `digest_log` claim row, so the kill lands after the sink accepted the mail and before `sent_at` can commit — `digest_log` rows=1 with `sent_at=0`, 1 mail sent. After backdating the claim and reaping the lease, the retry sent a second mail: **2 mails for one period, 1 duplicate**. This is the duplicate §5a's per-recipient sender and `sending` stamp exist to close, observed rather than argued from the code.

**4. `ingest` repeats its provider calls (scenario 3) and re-crawls on redelivery (scenario 4).** Scenario 3: 2 effects before the kill, 4 after the retry — 2 duplicates. Scenario 4: a second delivery of the same payload created a second job row, re-crawled and re-embedded the site (2 provider calls) and left the same 2 documents, because `handle_ingest` does not consult `claim_ingest` — the residual the matrix above already records for this type.

**5. `digest` can skip a period that never sent** (scenario 2, in the earlier run of the same tree). The kill landed after the claim committed and before the mail: the retry then met a claim younger than `DIGEST_CHECK_SECONDS`, sent nothing, and settled the job `done` with `sent_at=0` and `mail=0`. The period then waits for its next send hour.

### Two rows are races, and one of them was forced

Same code, same harness, two runs eleven minutes apart:

| Row | Earlier run (03:50) | Recorded run (04:01) | Why it flips |
|---|---|---|---|
| `ingest` scenario 3 | PASS, 0 duplicates | CAUGHT, 2 duplicates | the kill lands between the provider call and its commit, or after it |
| `digest` scenario 2 | CAUGHT, period skipped unsent | PASS, retry stamped and sent | the kill lands before or after `sent_at` commits |
| `digest` scenario 3 | CAUGHT | CAUGHT | the claim row is held, so the kill cannot land after the stamp |

A PASS on a racy row means that run did not land in the window; it does not mean the window is closed. Only `digest` scenario 3 is forced. `ingest` scenario 3 has no row to hold — the effect is the provider call itself — so its verdict is a sample, and the honest reading is that the duplicate exists and one of two runs hit it.

### What the run does not show

- `retention` scenarios 3 and 5 are N/A: the type has no external send and no provider call to duplicate or fail.
- Every provider and the mail server are local stubs. The run proves the mechanism on this tree, not a real provider's timeouts, rate limits or partial responses.
- The type tables are asserted where the evidence above prints them (`documents`, `websites.ingest_status`, `topic_cluster_runs`, `conversation_insights`, `digest_log`, the sink's mail count); other columns are not.
- Verdicts are counted per job row id. A producer tick can add a second row for the same natural key once the first settles — `retention` scenario 7 shows one handled run and two rows for the key — so "the same key ran twice" is read from the handled-run count, not the row count.
- One worker, one host, no contention: it says nothing about two workers racing for the same row, and it sent no mail and spent no provider money outside the sink.

### Where it leaves the task

R5 and V6-20 stay open. What remains is the five handlers that absorb a failure (a decision as much as a fix: is a silently degraded ingest acceptable?), `handle_ingest` consulting its claim, the `digest` per-recipient sender and `sending` stamp that §5a plans, and a per-type operator replay procedure. Any of it can be re-measured with one command: `bash scripts/v6_20_matrix/run.sh --type ingest --scenario 5`.

## Matrix

> This matrix is the pre-cutover snapshot. Its last column is history: a claimed `job_queue` row now survives a crash (lease + reaper), and the consumer re-pushes a pre-cutover message whose claim/drain failed. The handler-side windows in the cells still apply.

| Job (payload) | Producer | Re-arm path | Idempotency key | Destructive side effect | A crash between `BRPOP` and commit lost (pre-cutover) |
|---|---|---|---|---|---|
| **`ingest`** (`website_id`) | `POST /api/ingest` and `/api/v1/ingest` after `claim_ingest`; `handle_sitemap_scan`; `scheduler_loop` re-crawl (`CRAWL_REFRESH_HOURS`); `requeue_stuck_ingests` at startup and on each scheduler tick. | `websites.ingest_status` + `updated_at`. `claim_ingest` takes over a `processing` row older than `STUCK_INGEST_AFTER` (6 h); `recover_stuck_ingests` flips it to `failed` and re-enqueues. | The website row's atomic claim (`UPDATE … WHERE not processing OR older than 6 h`), taken by the **producers**; the crawl itself upserts `documents` by `(website_id, url)` and replaces chunks. The consumer never re-reads the claim, so a re-delivered job re-crawls instead of being refused. | Deletes `documents` whose URL the crawl no longer lists (only when the crawl returned something), deletes embeddings of an extra document that has no usable text, and cascades embeddings of removed documents. | The message. The row is already `processing`, so the website looks busy until the 6 h stale window, then `recover_stuck_ingests` re-queues it. Per-document commits mean a crash leaves **partially refreshed** knowledge until that retry. |
| **`digest`** (`company_id`, `period_start`, `period_end`) | `digest_loop` → `enqueue_due_digests` (`DIGEST_ENABLED`, company `digest_enabled`, matching `digest_hour`, `period_settled` false). Also queued after the `topic_clusters` job for the same week, so the digest reads completed clusters. | A `digest_log` row per `(company_id, period_start)`. `claim_period` creates it before the email; once it is older than `DIGEST_CHECK_SECONDS` it no longer settles the period, so the scheduler queues it again in the company's `digest_hour` and the job takes the claim over; a claim is deleted when the period is empty, has no recipients, or **every** send failed. | Unique `digest_log (company_id, period_start)` + `sent_at`: only one worker can stamp a period. | Sends email (external), writes `digest.generated` integration event, and deletes its own claim row on the empty/no-recipient/all-failed paths. | The message, but the claim is what matters: crash **before** the claim commits → nothing happened, `period_settled` is false and the next send hour queues it again. Crash **after the mail server accepted but before `sent_at` commits** → the period is re-sent once its claim is stale and the scheduler next queues it, i.e. at the following send hour, up to a day later (**duplicate email**). Crash after a partial send (`sent > 0` already stamped) → the failed recipients are never retried. |
| **`retention`** (`company_id`, optional `dry_run`) | `retention_loop` → `enqueue_due_retention` for `retention.companies_with_policy`. The missing `await` that made this a no-op has been fixed (finding 1), so the daily purge is actually queued. | Only the daily loop; the job has no claim row and no stale recovery. A hand-queued job (`{"type": "retention"}`, dispatched through `_JOB_HANDLERS` at `worker.py:1158`) runs once. | The policy's cutoff: deletion is `created_at < cutoff` (conversations by `last_message_at`) in id-scoped batches, committed individually, so a repeat run deletes nothing already gone. | Hard-deletes `chat_messages`, `chat_feedback`, `handoff_requests`, `contacts`, `digest_log`, `conversations`, `attachments` rows and their files on disk, and expired `extra_documents` (text + embeddings). | Nothing, in the sense that a partially applied purge is safe to resume: each batch commits on its own and the next run re-selects by age. The schedule itself was the failure mode until finding 1 — nothing was queued automatically at all — so a lost job simply waits for the next daily tick. |
| **`topic_clusters`** (`company_id`, `period_start`, `period_end`) | `topic_loop` → `enqueue_due_topics` (company opt-in, `window_settled` false); `enqueue_due_digests` queues it before the digest for an unsettled week. | `topic_cluster_runs` row unique on `(company_id, period_start)`: the insert **is** the claim. `completed` is final, `running` is skipped while its heartbeat is fresh and taken over after `STALE_RUN_AFTER` (30 min), `failed` is retryable; `recover_stale_runs` flips dead claims to `failed` on each tick. | The unique run row per window; clusters replace the window only after embeddings and names exist, so a failed run leaves the previous clusters. | Replaces the window's `topic_clusters` rows (derived data only); an empty window clears them. Nothing source-level is deleted. | The message; the window is re-queued on the next loop tick once `window_settled` sees a stale/failed run. Cost of the crash is a **repeated embedding + naming call** after the 30 min stale window, not lost data. |
| **`sitemap_scan`** (`website_id`) | `sitemap_loop` → `enqueue_due_sitemap_scans` (company opt-in, website `active` with a sitemap URL, Redis key absent). | A best-effort Redis key `sitemap:scan:<website_id>` with TTL `SITEMAP_SCAN_INTERVAL_SECONDS`, written after the enqueue; a missing key or Redis error means one extra scan, never a skipped one. No database claim. | No database key. Safety is in the order: nothing changes unless a fully successful, non-empty fetch came back; adds are `(website_id, url)`-scoped; retiring is idempotent. | Marks vanished pages `inactive` and deletes **every** `documents` row of that URL (embeddings cascade), adds new pages, and queues one `ingest` through `claim_ingest`. | The message, and the Redis key is already set, so the website waits a full interval. A crash **before** the handler's commit applies nothing (one transaction). A crash **after** that commit but before the ingest enqueue leaves the page list changed and **no ingest queued**; the next scan sees `added=0, removed=0` and queues nothing either, so the knowledge catches up on the periodic re-crawl — or, when the crash came after `claim_ingest` had committed, at the 6 h stuck-ingest recovery, which flips the stranded `processing` row to `failed` and re-enqueues it. |
| **`insights`** (`company_id`) | `insight_loop` → `enqueue_due_insights`, which queues **every** opted-in company on every tick with no settled check. | `conversation_insights` row unique on `conversation_id`: the insert is the claim. A `processing` claim older than `STALE_CLAIM_AFTER` (30 min) is taken over in place; `failed` is retryable; `completed` is refreshed when the conversation has grown. The loop's next tick re-queues the company regardless. | The unique `conversation_id` row (one label set per conversation), refreshed rather than duplicated. | Writes derived labels (`sentiment`, `resolution`, `summary`, model, status) only; the FK cascade is the delete path. No source rows are touched. | The message only. The next interval re-queues the company; conversations left in `processing` by the dead run are taken over after 30 min. Cost is a **repeated provider call** for that batch, not lost data. |

## Findings that belong to V6-20

> Findings 2, 6, 7 and 10 describe the queue before the cutover. The `job_queue` row, retry profiles and live-key suppression now close the queue-level part; findings 1, 8 and 9 remain the standalone fixes recorded below. The handler windows in findings 3–5 are unchanged.

1. **The retention scheduler enqueued nothing — found and fixed.** `worker.enqueue_due_retention` (`worker.py:506`) called `enqueue_job({...})` without `await`, and `enqueue_job` is a coroutine (`services/redis.py:152`): the call produced a never-awaited coroutine, pushed nothing, and `retention_loop` still logged `retention purge queued for N companies` from the returned id list. A company's retention policy was therefore enforced only by a hand-queued job or the privacy purge endpoint. No test or gate covered the producer. **Fixed on `feat/v6` as a standalone bug fix:** the call now awaits, and `EnqueueDueRetentionTests` in `tests/test_worker.py` proves an opted-in company is enqueued with the right payload and a zero-day policy queues nothing. This is a defect repair, not a V6-20 start — the queue contract, retry policy and D9 are untouched.
2. **No delivery guarantee existed at the queue level before the cutover.** Every type relies on its own record or its loop's next tick. `ingest` is the only type with an explicit stale claim (6 h) and startup recovery; `digest`, `topic_clusters` and `insights` use 30 min / `DIGEST_CHECK_SECONDS` claim windows; `retention` and `sitemap_scan` have no claim row at all.
3. **Duplicate external sends are possible for `digest`.** `sent_at` is stamped only after every recipient has been attempted, so a crash between "mail server accepted" and that commit re-sends the period. A partial send (`sent > 0`) stamps the period and never retries the failed recipients.
4. **Duplicate provider spend is possible for `topic_clusters` and `insights`** after a crash: their claims prevent concurrent runs, not a second run after the stale window.
5. **A `sitemap_scan` crash can leave knowledge stale until the refresh schedule**, because the page diff commits before the ingest is enqueued and a repeat scan sees no change to act on. A crash that lands after `claim_ingest` committed but before the enqueue is the milder case: the website row is stranded in `processing`, so `recover_stuck_ingests` re-enqueues it at the 6 h window.
6. **A deterministic failure repeated every interval before the cutover** for `digest`, `topic_clusters` and `insights`, because their loops re-queue on a timer with no attempt counter. Nothing bounds the number of repeats; only the claim windows bound concurrency.
7. Everything above is observed on the current code; none of it is a behaviour change, a policy choice or a D9 decision.
8. **The scheduler loops held no reference to their own tasks — found and fixed.** `worker()` started its seven loops with bare `asyncio.create_task(...)` calls and kept none of the tasks; the event loop stores tasks weakly, so a loop that is still running can in principle be garbage-collected and its timer then stops silently. `start_background_loops()` now starts every loop through `_keep_task`, which holds it in the module-level `_background_tasks` set and releases it through a done-callback. The same loops start under the same conditions, so no job, queue or claim semantics changed. **Fixed on `feat/v6` (`ab7cb8a`)**; `BackgroundLoopRetentionTests` in `tests/test_worker.py` pins the reference set, the release on completion and the no-duplicate rule. The collection itself is not reproducible on CPython 3.13 — the loop's timer handle keeps a strong reference — so what is tested is the bookkeeping, not a collected task.
9. **A fire-and-forget email could fail silently, and the coroutine could be abandoned — found and fixed.** `send_email` schedules `send_email_async` when a loop is running and no caller holds the result, so an SMTP failure surfaced only as asyncio's garbage-collection warning; `_log_failed_send` now retrieves that exception and logs it without the recipient. The coroutine is also built before `loop.create_task`, so a loop that refuses the task (typically during shutdown) raised into the caller and left the coroutine un-awaited: the scheduling step is now guarded the way `integrations.emit_event` guards its own, closing the coroutine and logging the loss instead of raising. **Fixed on `feat/v6` (`ab7cb8a`, `88860c6`)**; `BackgroundSendLoggingTests` and `UnschedulableSendTests` in `tests/test_mail.py` cover the logged failure, the quiet success and the refused schedule. The SMTP failure is mocked and no shutdown-time `RuntimeError` was reproduced — only injected — so the loss is recorded, never retried.
10. **Producers re-create work regardless of a dead job or attempt state — a per-job attempt limit bounds one job, not the work.** Every producer in the matrix runs on its own timer and never reads a job's delivery state: `enqueue_due_insights` (`worker.py:1037–1054`) queues **every** opted-in company on every `INSIGHT_INTERVAL_SECONDS` tick with no settled or failed check; `enqueue_due_digests` (`worker.py:627`) queues a period again as soon as its `digest_log` claim is older than `DIGEST_CHECK_SECONDS`, whether the previous run failed, finished late or stopped; `retention` and `sitemap_scan` re-queue on the daily loop and after the `sitemap:scan:<website_id>` key's TTL; `topic_clusters` re-queues a `failed` run. Nothing the queue carries is visible to a producer — `attempt` lives inside the popped message and `NullDelivery` persists nothing — and no producer key says "this company or period already has a stopped job". Whatever a mechanism adds to a delivery record is therefore scoped to **one** `job_id`: the next tick or send hour mints a new job with `attempt: 0` and runs the same failing work again. This is finding 6 restated as a mechanism property: an attempt limit cannot bound repeats by itself. That is evidence about the producers as they are; whether a producer should suppress a key with a stopped job, carry an attempt budget across re-enqueues, or stay unchanged is D9's retry/terminal-state question, and D9's answer is [Recorded decision D9](preflight-v6.md#recorded-decision-d9).

    **Superseded (2026-11-30).** Every producer now goes through `job_queue.enqueue`, whose insert conflicts with a live row (`queued`, `processing` or `dead`) on `(type, natural_key)`; a tick during a retry cycle writes nothing and a `dead` row suppresses the next tick until an operator replay. The attempt count lives on the row, not in the popped message. The producer rule this finding says scenario 6 needs is therefore implemented.

    **Consequence for the gate.** Gate V6-2G scenario 6 asks for "bounded attempts, then a terminal state; no repeat every interval; the failure is visible without reading a log" (`preflight-v6.md` → the V6-2G matrix). The row now supplies the bound and the terminal `dead` state, and suppression stops the next tick from minting a fresh job; the remaining evidence is the matrix run and the replay CLI, not a producer rule.

## What this does not decide

> D9 answered these on 2026-11-29; this list is the pre-decision record. The current section records what was built.

- Whether the guarantee should be at-least-once, at-most-once or job-specific (D9).
- Whether to add acknowledgement/visibility-timeout, a reliable Redis processing list, or a database outbox.
- Retry limits, backoff, dead-letter ownership and the replay procedure.
- Whether producers should stop re-creating a job whose earlier attempt was stopped — finding 10 records the current producer behaviour and why scenario 6 depends on it, without proposing a rule.
- Any further code change: finding 1's missing `await` was repaired as a standalone bug fix (it restored the behaviour the loop already claimed), and nothing else recorded here is a change, a policy choice or a D9 decision.

The first three questions above are D9's, and the brief that records their options is `docs/preflight-v6.md` → `Appendix — D9 decision brief`: §1a carries the consequences of an acknowledgement list and of a durable job record for each of the six job types, and §6 the evidence matrix that would close V6-20 and gate V6-2G box 1. D9's answer is [Recorded decision D9](preflight-v6.md#recorded-decision-d9), so this document still decides none of them.

## Scope V6-20 can settle before D9

D9 chooses *where* the delivery guarantee lives. Three things were true whichever option it picks and could therefore be built without pre-empting it: an in-flight job was not recorded anywhere, a failure left nothing but a log line, and there was no place the chosen mechanism could later be dropped in. This section records the gap inventory per type, the three gaps no delivery mechanism closes, and the seam that was **implemented on 2026-11-26** on that reasoning.

### What the matrix leaves open, per type

The matrix above states each type's recovery path. This is the part of each path that is **delivery**, not handler semantics — the message is in the worker's memory from `BRPOP` (`worker.py:268`) and a crash, a deploy or a handler exception removes it with nothing left to replay from.

| Job type | Delivery gap left open | Why its own claim does not close it | Closed by a queue-level delivery record? |
|---|---|---|---|
| **`ingest`** | A crash between the pop and `handle_ingest`'s first commit loses the job; the row stays `processing` until `STUCK_INGEST_AFTER` (6 h) and `recover_stuck_ingests` re-queues it. | The claim is taken by the **producers** (`worker.py:946`), never consulted by the handler, so it records "a crawl is due", not "this delivery is being attempted". | The lost message, yes — a retry inside the retry window instead of 6 h. It does **not** make the redelivery safe; that is the handler's missing claim check, which D9 has to classify. |
| **`digest`** | A lost message waits for the next `digest_hour` (up to 24 h). A crash between the mail server accepting and `sent_at` committing (`services/digest.py:491`) leaves an unsent claim that `claim_period` takes over once it is older than `DIGEST_CHECK_SECONDS` (1 h), so the period is sent again at the next send hour; a partial send (`sent > 0`) stamps the period and never retries the failed recipients. | `digest_log` records the **period**, not the delivery, and `sent_at` is written after the external side effect. | The lost message, yes. The duplicate and the partial send, **no** — see *Three gaps that are not delivery problems*. |
| **`retention`** | A lost job waits up to `RETENTION_CHECK_SECONDS` (24 h); nothing records that a given company's purge ran or failed; a deterministic failure repeats on every daily tick. | No claim row exists — only the idempotent age cutoff — so there is no row to say "this purge is in progress" or "this purge is done". | Yes, and it is the cheapest win: an in-flight entry is the record this type has never had, and a retry lands after the visibility timeout rather than a day later. |
| **`topic_clusters`** | A lost message waits for the next loop tick; after the 30 min `STALE_RUN_AFTER` window a redelivery repeats the embedding **and** the naming call; nothing bounds how often. | The unique `topic_cluster_runs` row prevents concurrent runs, not a second run after the window. | The lost message, yes. Repeated provider spend only if the mechanism carries an attempt count — both D9 candidates can. |
| **`sitemap_scan`** | A lost message costs a full `SITEMAP_SCAN_INTERVAL_SECONDS`. A crash after the page diff commits but before `claim_ingest`/`enqueue_job` (`worker.py:942-947`) leaves pages changed with no ingest queued, and the next scan sees `added=0, removed=0`, so knowledge stays stale until `CRAWL_REFRESH_HOURS` (24 h). | No claim row; the `sitemap:scan:<website_id>` key is best-effort and written after the enqueue. | The lost message, yes. The stranded diff, **no** — see *Three gaps that are not delivery problems*. |
| **`insights`** | A lost message waits up to `INSIGHT_INTERVAL_SECONDS` (24 h); `processing` rows repeat the provider call after 30 min; `failed` stays retryable forever and the daily loop re-queues the company regardless. | The per-conversation claim prevents concurrent labelling, not repeated batches. | The lost message, yes. Bounded repeats only with an attempt count. |

Across the six, at this pre-cutover snapshot: **0 of 6** types had a delivery record, **2 of 6** (`retention`, `sitemap_scan`) had no claim of any kind, **6 of 6** had no attempt counter, and a failed job was visible only as a `worker.job.failed` line plus the `ops:worker:job_failures` counter (findings 2, 6 and 7). Under the cutover all six have a `job_queue` row with an attempt counter and a terminal `dead` state.

### Three gaps that are not delivery problems

These are handler and side-effect windows. No acknowledgement mechanism closes them, and building one here would not change them:

1. **`digest` duplicate and partial send.** The duplicate comes from `sent_at` being stamped after the mail server accepted, and the missing recipient retry from `sent == 0` being the only path that releases the claim. Closing them needs a pre-send stamp or a provider idempotency key and a per-recipient record — a side effect, not a delivery. Whether a repeat is acceptable for a digest at all is D9 §2's per-type classification.
2. **`sitemap_scan` diff-then-enqueue.** The page diff commits, then the ingest is claimed and enqueued as separate steps. Closing it means recording the intended ingest in the same commit as the diff (or holding the sitemap job until the ingest is enqueued), which is what the durable-record option makes possible and the acknowledgement list only makes retryable.
3. **`ingest` redelivery.** `handle_ingest` sets `processing` itself instead of consulting `claim_ingest`, so a redelivered job re-crawls and re-embeds while another worker's crawl of the same site may be running. Adding the check changes the type from at-least-twice to at-most-once while the row says `processing`, which is the choice D9 §2 has to name — so it waits.

### The mechanism-neutral seam

> **Superseded (2026-11-30):** this section records the 2026-11-26 seam, when `NullDelivery` was the shipped implementation. `SqlDelivery` is now shipped and `NullDelivery` is the test/pre-D9 implementation; the envelope and three-call interface described here are unchanged, but the "nothing observable" claims and the test counts below are the seam's run, not the cutover's. The current run is in the section above.

Both D9 candidates need the same four things — a stable job identity, an in-flight state, a completion/failure transition carrying an attempt count, and one place that runs them — and differ only in where that state lives and how the next job is fetched. The shared part is what was built: three additive pieces, no migration, no new dependency, no new flag and no behaviour change. The differing part is deliberately not written.

1. **A job envelope**, minted in `services/redis.py::enqueue_job` — the single place every producer already goes through — and normalised at pop time in `worker.worker()`: `{"type": …, "job_id": "<uuid4>", "attempt": 0, …}`. `type` stays at the top level, so existing readers, the test suite and the gate's `redis-cli LPUSH` recipes keep working; a legacy payload with no `job_id` is accepted and given one when it is popped, with `attempt: 0`, while an envelope that is already there is preserved verbatim.
2. **One seam**, `services/delivery.py`, with the smallest interface both candidates implement unchanged:
   ```python
   claim(job)       -> Claim | None   # record the attempt; None = already done / parked
   complete(claim)  -> None            # the handler returned
   fail(claim, exc) -> Outcome         # attempt += 1; retry or park (the limit is D9 §3)
   ```
   and exactly one call site: the `try`/`except` around `await handler(data)` in `worker.worker()`.
3. **One implementation, `NullDelivery`**, whose `claim` costs nothing, whose `complete` is a no-op and whose `fail` does what the loop did before the seam — the structured `worker.job.failed` event (now carrying `job_id` and `attempt`) and the `ops:worker:job_failures` increment — and nothing else. The consumer and every handler kept their signatures and semantics, and D9 drops in the second implementation without touching either: the acknowledgement list becomes `LMOVE queue:jobs -> queue:processing:<worker>`, `LREM` on complete, re-push with `attempt + 1` or a dead list on failure, plus a reaper; the durable record becomes an insert/`FOR UPDATE SKIP LOCKED` claim, terminal and `not_before` updates, its M13 migration and a settle rule.

**What changed today: nothing observable.** `NullDelivery` records no attempt, retries nothing and parks nothing, which is exactly the old loop's behaviour; a hand-pushed payload still runs, an unknown type is still skipped without a claim, and one failure is still one event and one counter increment. **What it makes possible:** every job now has an id and an attempt number, an in-flight job has a place to be recorded, and a failure carries the identity an operator or a replay procedure needs — the four things both D9 candidates were going to need anyway. A lost message still waits for the next tick, hour or day until a mechanism is chosen.

**Not built, on purpose:** the visibility layer an earlier version of this plan listed — an `ops:worker:inflight` gauge and `worker.job.claimed`/`completed`/`retried`/`parked` events — because where a failed job is surfaced is D9 §4, and a gauge over a count nothing durably queries would suggest a guarantee this implementation does not provide. What the seam does add is a label, not a new signal: `job_id` and `attempt` on the three events about a job that already existed — `worker.job.received`, `worker.job.unknown` and `worker.job.failed` — so one job can be followed from the pop to its failure (and a hand-pushed job, whose id is minted at pop time) without a new event, a new counter, or any state a mechanism would own.

**What it leaves open — D9's four questions, unchanged:** at-least-once vs at-most-once vs per type (§2), acknowledgement list vs durable record (§1), retry limit, backoff, dead-letter ownership and replay procedure (§3), and where a failed job is surfaced (§4). It also leaves the three handler windows above exactly as they are.

**Tests and the re-run.** `tests/test_worker_delivery.py` is new (24 cases): the envelope's additive contract through `enqueue_job` (field for field, plus distinct ids), a legacy payload normalised at pop time, an existing envelope preserved, a malformed id or attempt replaced rather than trusted, `next_attempt` counting up without moving the id; one claim per job, with `complete` on return, `fail` on a raise, two claims for two jobs and an unknown type never claimed; and the unchanged failure count — one event, one `note_failure` call with the worker's own client, `retry=False`, the loop counting through the hook it always used; and that the `job_id`/`attempt` on `worker.job.received`, `worker.job.unknown` and `worker.job.failed` are the same for one job, including for a payload that carried no envelope. `tests/test_redis_helpers.py`'s old exact-payload pin was replaced by an additive-contract pin (`test_enqueue_payload_is_additive`), which still asserts every producer field by name.

**The second implementation, in tests only.** `tests/test_worker_delivery.py::AckListDelivery` is an acknowledgement list written against nothing but the same three calls — `claim` marks an id in flight (and answers `None` for one already claimed), `complete` drops it, `fail` drops it and increments the attempt — and the consumer scenarios above run through it by replacing `worker.SqlDelivery` (with `NullDelivery` as the no-database implementation), the one name the loop already reads. The handled-job, raising-handler, unknown-type and redelivery cases pass with it, a redelivery of the same `job_id` is claimed at `attempt 1` after a failure, and two copies of a payload with no id each get their own id and both run. So the three calls are enough for a mechanism that keeps state, and the duplicate rule stays D9 §2's: no line of `worker.worker()`, no handler and no `src/` module knows the class exists. Recorded 2026-11-26: full suite **79 modules / 1351 Python tests OK**, `node --test tests/*.mjs` **46/46**, Alembic head unchanged at `0b22b30bf930`. Gate V6-2G was re-run through `scripts/gate_v6_2g/run_disposable_redis.sh` on the pushed HEAD, `2c59e9f` (2026-11-27T00:23:03+00:00, clean tree so the commit cell carries no `+dirty`) — **11 passed, 3 blocked (items 6, 8, 12), 0 failed**, exit 0 — with the gate asserting this seam's evidence rather than just the counts: item 5 `Repeated job failure` pairs three `worker.job.received` lines with three `worker.job.failed` lines by `job_id` and requires `attempt` and `job_type` to match on each, and item 13 `Graceful shutdown` sends `kill -TERM` into two job types, a `digest` build and then a `retention` purge, each held on a table lock — both finish (11.2 s, 11.2 s) before `worker.stopped {"graceful":true}` with no `worker.job.failed`, and the hand-pushed payloads carry no envelope, which exercises the pop-time normalisation path for real.

**Sequence:** this was the first V6-20 commit — a refactor plus two additive log fields, with no policy in it. The replay/dead-letter procedure can be written in the same mechanism-neutral form (job id, outcome, who may re-push), but its pass conditions in the D9 brief's §6 stay unmet until the second implementation exists.

## What a crash, a duplicate and an unknown actually do (rehearsal)

> **Pre-cutover rehearsal (2026-11-26).** The handler recovery windows it measured still apply, but its queue-level conclusion ("the message is gone", "a fresh worker does nothing") is superseded: a claimed job now keeps a `processing` row with a lease, the reaper returns an expired lease to `queued`, and the attempt profile retries it. An unknown type is settled `done`, not merely logged.

Everything above is read from the code. This section is the same six types **run**, with the worker killed, a payload delivered twice and a payload nothing handles, so the recovery column stops being an inference. Recorded 2026-11-26 on commit `ff17bc1`, Alembic head `0b22b30bf930`:

```
bash scripts/v6_20_rehearsal/run.sh
```

That wrapper starts its own `redis:6.2` container on a random loopback port, runs the rehearsal against a throwaway database `v6_gate_2g_rehearsal` (created and dropped by the run), and removes the container afterwards. The shared PostgreSQL server is never stopped and the shared Redis is never contacted. Every observation is the worker's own JSON log plus the rows the rehearsal reads back; no handler is patched and no fault is simulated inside the code. The full row output was rows.md in the run's log directory.

### A crash mid-job

`kill -9` was sent 0.5 s after `worker.job.received` appeared for the pushed `job_id`, with a table the handler must read held by an `ACCESS EXCLUSIVE` lock, so the job is provably inside its handler when the process dies. A second, fresh worker then ran for 8 s with no help, and only after that was the type's own scheduler function called.

| Type | What the kill left behind | A fresh worker, 8 s, unhelped | The recovery path that actually ran | How long it waits in production |
|---|---|---|---|---|
| **`ingest`** | `websites.ingest_status=processing` | nothing: the killed `job_id` never reappears, no new `ingest` job | `requeue_stuck_ingests` re-queued it after the row was backdated -7 h; the fresh worker consumed it and the ingest completed | up to `STUCK_INGEST_AFTER` — 6 h |
| **`digest`** | a `digest_log` claim row with `sent_at` NULL | nothing | `enqueue_due_digests` re-queued it after the claim was backdated -2 h; the fresh worker consumed it | up to `DIGEST_CHECK_SECONDS` (1 h) before the claim is retakeable, then the next send hour |
| **`retention`** | nothing durable (the duplicate run below had already purged the rows, so the killed purge had nothing left to lose) | nothing | `enqueue_due_retention` re-queued it on the next tick | up to `RETENTION_CHECK_SECONDS` — 24 h |
| **`topic_clusters`** | the `topic_cluster_runs` row left `running` | nothing | `enqueue_due_topics` re-queued it after the run row was backdated -31 min; a second run completed while the killed row stayed `running` | up to `STALE_RUN_AFTER` — 30 min |
| **`sitemap_scan`** | nothing durable; the `sitemap:scan:<website_id>` key absent | nothing | `enqueue_due_sitemap_scans` re-queued it, and the scan set the key | up to `SITEMAP_SCAN_INTERVAL_SECONDS` — 24 h |
| **`insights`** | nothing durable | nothing | `enqueue_due_insights` re-queued it | up to `INSIGHT_INTERVAL_SECONDS` — 24 h |

Two things in that table are the point of the rehearsal. **A crash is invisible to the process.** In all six cases, a replacement worker started and did nothing about the job that had just died — no redelivery, no compensation, not even a `worker.job.failed` line, because the process that would have written one is gone. The only thing that ever recovered the work was the type's own stale-row rule or its loop tick, and for four of the six types that rule does not exist, so the wait is a full day. And **the left-behind state is a claim, not a delivery record**: `ingest` leaves `processing`, `digest` leaves an unsent period, `topic_clusters` leaves `running`, and the other three leave nothing at all. That is exactly the gap D9 §1 has to close, now measured rather than argued.

### The same payload delivered twice

One worker, the byte-identical payload pushed twice (same `job_id`, `attempt: 0`, so this is a producer replay, not a retry):

| Type | Runs observed | What the second one did |
|---|---|---|
| **`ingest`** | 2 × `worker.job.received`, 2 × `ingest.completed` | crawled and re-embedded the whole site again; the handler never consults `claim_ingest`, so nothing suppressed it |
| **`digest`** | 2 × `digest.period_completed`, both `reason: no recipients configured` | claimed, built, found no recipients and released the claim — so with recipients configured the second run would build again; nothing carried over from the first |
| **`retention`** | 2 × `retention.purged` | first deleted 203 `chat_messages` and 2 `conversations`; second deleted 0. Idempotent through the age cutoff, not through a record |
| **`topic_clusters`** | `topics.window_built` `completed`, then `skipped` | the unique run row suppressed the repeat — the one type whose own claim rejects a duplicate outright |
| **`sitemap_scan`** | 2 × `sitemap.nothing_changed` | fetched and diffed again (the rehearsal has no network, so the fetch failed and the handler returned before touching a row) |
| **`insights`** | 2 × `insights.run_completed`, both `status: skipped, eligible: 0` | the per-conversation claim had nothing to claim in this fixture; with eligible conversations the second batch would re-run whatever the first left `failed` |

This is D9 §2's input, not its answer: today a duplicate is harmless for `retention` and `topic_clusters`, repeats real work for `ingest` and `sitemap_scan`, and would repeat a send for `digest` once recipients exist. Which of those is acceptable per type is the question D9 has to name.

### A payload nothing handles

`LPUSH queue:jobs '{"type":"rehearsal.unhandled"}'` was consumed (queue depth back to 0) with one `worker.job.received` and one `worker.job.unknown` sharing the same `job_id`, **no** `worker.job.failed`, and `ops:worker:job_failures` unchanged at 0. So an unknown type is dropped silently by the counter the V6-21 alert reads — it is a log line and nothing else. That is also why the identity work matters: without `job_id` on both lines, the pop and the skip could only be matched by timestamp.

### The shortcuts, stated

* **Mid-job is a held table lock**, the trick gate item 13 already uses: `embeddings` for `ingest` (after the row is `processing`), `chat_messages` for `digest` and `retention`, `topic_clusters` for `topic_clusters`, `websites` for `sitemap_scan`, `conversation_insights` for `insights`. The handler is blocked inside the job, which is what "mid-job" means when there is no network to slow a crawl down.
* **The waits were not sat through.** Where the recovery is time-gated, the rehearsal backdated the one column that gates it (`websites.updated_at` -7 h, `digest_log.created_at` -2 h, `topic_cluster_runs.updated_at` -31 min) and then called the real scheduler function in a child process with the application environment. The observation is what the next tick would do; the row and column are printed beside it, so the shortcut is visible in the output, not just here.
* **No network, no SMTP, no model provider.** So `sitemap_scan` sees an empty fetch, `digest` finds no recipients, `insights` finds nothing eligible, and `ingest` crawls nothing — the embed of one seeded extra document is the work that makes its crash window reachable. Every one of those is reported in the row as the reason the handler finished the way it did.

**What this does not do.** It ticks no box in `plans/PLAN_V6.md` by itself — the harness records observations, and the task and gate V6-2G box 1 were signed on 2026-12-05 on the second full run — and the D9 brief's §6 pass conditions are unchanged. It decides none of D9's four questions — it does not say whether a lost job is acceptable, whether a duplicate is, what the retry limit should be, or where a failure should be surfaced. It measures the behaviour those questions are about, on the day of the run, so the answer can be chosen against numbers instead of a reading of the code.

## Operator runbook for background jobs (pre-cutover, kept for the record)

> **The queue changed on 2026-11-30.** `job_queue` is the source of truth: `queue:jobs` carries only nudges, a claimed job is a `processing` row with a lease, `reaper_loop` returns an expired lease to `queued`, and `worker.job.failed` comes from `SqlDelivery.fail` with the row's attempt. Replay is `scripts/jobs.py replay` (§5). The per-type producer, claim and duplicate caveats below still apply; the queue-level "acknowledges nothing" description is history.

The sections below describe the pre-cutover queue. They remain useful for the per-type recovery and producer paths: telling that work is happening, recognising a lost or stopped job from outside, and putting the work back through the job's own producer with that producer's claim and idempotency caveat attached. The replay procedure is D9's and is now `scripts/jobs.py`; the per-type caveats it has to respect are below.

### 1. Telling that work is happening

Queue-level, for the deployment as a whole:

```bash
redis-cli LLEN queue:jobs                       # pending nudges, not pending jobs
redis-cli GET ops:queue:last_pop                # when a worker last took a nudge/timeout
redis-cli GET ops:worker:heartbeat              # legacy: some worker is alive
redis-cli --scan --pattern 'ops:worker:heartbeat:*'   # one per worker: <host>:<pid>
redis-cli GET ops:worker:job_failures           # handler raises inside the alert window
OPS_STATUS_TOKEN=… uv run python scripts/ops_status.py   # exit 0 clean / 1 critical / 2 unreadable
```

For job state, query `job_queue` by `state` (`queued`/`processing`/`dead`); the Redis list is only the nudge channel.

What each of those does **not** prove: `last_pop` is "a worker popped *a* nudge", not
"this job ran"; the heartbeat names the loops the process started (`queue`,
`scheduler`, `reaper`, `delivery`, `retention`, `topics`, `sitemap`, `insights`, plus
`digest` only when `DIGEST_ENABLED`), not that any of them did work; `job_failures` counts
handler exceptions only, so a kill and an unknown type never move it; and a depth of
0 means the queue is empty, not that the work happened.

Per type, the smallest set of outside signals that shows a job of that type was
**taken** and then **finished** — the first is always the loop's
`worker.job.received` line with `job_type`, `job_id` and `attempt`, and the last is
the handler's own event:

| Type | Handler's completion line | Durable state to read beside it | The producer's own line |
|---|---|---|---|
| **`ingest`** | `ingest.completed` (`website_id`); `worker.stuck_ingest.requeued` when recovery re-queued it | `websites.ingest_status` (`processing`/`completed`/`failed`) and `websites.updated_at`; `documents.updated_at` for the crawl's own commits | none — the API route enqueues after `claim_ingest`; `sitemap.diff_applied` when a scan queued one |
| **`digest`** | `digest.period_completed` | `digest_log` row for `(company_id, period_start)`: `sent_at` is the final stamp, its absence a claim | `digest.queued` |
| **`retention`** | `retention.purged` (counts) and the service's `retention.purge_completed` | none: the run leaves no record beyond the rows it deleted, so the line's counts are the only evidence | `retention.queued` (`companies`) |
| **`topic_clusters`** | `topics.window_built` (`status`) and `topics.clustered` | `topic_cluster_runs.status` (`running`/`completed`/`failed`) and `updated_at` for the window | `topics.queued` |
| **`sitemap_scan`** | `sitemap.diff_applied` (`added`, `removed`) or `sitemap.nothing_changed` | `sitemap:scan:<website_id>` Redis key with its TTL, and the website's page rows | `sitemap.queued` |
| **`insights`** | `insights.run_completed` (`status`, `eligible`, `claimed`, `completed`, `failed`) and `insights.run_summary` | `conversation_insights.status` and `updated_at` per conversation | `insights.queued` |

One detail that matters when reading logs: the three `worker.job.*` lines carry
`job_id` and `attempt`; the handler's own lines carry the **request id** the loop
bound for that job and no `job_id`. A job is followed by grepping its `job_id` for
the pop/failure pair, taking the `request_id` from that line, and grepping the
`request_id` for what the handler did.

### 2. What a lost or stopped job looks like from outside

Three failures look different, and only one of them says anything:

1. **The worker stopped or crashed.** Heartbeat missing or stale
   (`worker.heartbeat_missing`/`worker.heartbeat_stale`), queue depth climbing while
   `ops:queue:last_pop` ages (`queue.age_high` once there is work waiting), and
   `worker.count_low` when `OPS_EXPECTED_WORKERS` is configured. Under the cutover
   the claimed row is not gone: it stays `processing` with its `lease_owner` and
   `lease_expires_at`, and `reaper_loop` returns it to `queued` within 60 s of expiry
   so the next consumer retries it on the row's attempt budget. Before the cutover,
   anything the dead process had popped was gone: no `worker.job.failed`, no counter
   increment, because the process that would have written either was gone.
2. **One job was lost while the worker stayed healthy.** Heartbeat fresh, depth 0,
   `last_pop` recent, no completion line for that type — and whatever the type's own
   claim had time to write, left in its claim state:

   Under the cutover every claimed job also leaves a `job_queue` row in `processing`
   with a lease; the type-specific state below is what the handler's own claim left
   in addition.

   | Type | What a lost job leaves behind |
   |---|---|
   | `ingest` | `websites.ingest_status = processing` until the 6 h stale window |
   | `digest` | a `digest_log` claim with `sent_at` NULL |
   | `topic_clusters` | a `topic_cluster_runs` row left `running` |
   | `retention`, `sitemap_scan`, `insights` | no type-specific claim; the `job_queue` row is the record |

   Under the cutover, a reaped row produces `worker.jobs.reaped` and is retried
   before any failure line; once its budget is exhausted, `worker.job.failed` is
   written and the row is `dead`. A `dead` row is the durable "lost" state. Before
   the cutover, no failure line and a flat `ops:worker:job_failures` was the normal
   appearance of a lost job, and the absence of failures never meant nothing was lost.
3. **A handler raised.** `SqlDelivery.fail` writes `worker.job.failed` with
   `job_type`, `job_id` and the row's `attempt`, plus one increment of
   `ops:worker:job_failures` (the alert at `JOB_FAILURE_ALERT_COUNT`). The row is
   retried at `not_before` on its profile, or parked `dead` when the budget is
   exhausted; a `dead` row suppresses the next producer tick. Before the cutover,
   the loop moved on without a retry, so the message was gone and a deterministic
   failure reappeared on the type's next tick with nothing bounding the repeats.

A fourth case is neither lost nor failed in the alert's sense: a row whose `type`
nothing handles gets one `worker.job.received` and one `worker.job.unknown` with the
same `job_id`, **no** `worker.job.failed`, and no counter movement; `SqlDelivery`
then marks the row `done`. A pre-cutover message of an unknown type is drained into a
row first. The warning is its only trace.

### 3. Putting the work back, through its producer

Use the producer. It is the only path that takes the type's own claim, mints the
envelope and has known duplicate semantics; a hand push skips all three.

Each producer is an ordinary async worker function that the loop calls on its
interval, so an operator can run one tick against the same Redis and Postgres the
worker uses — this bypasses the **interval**, never the claim:

```bash
uv run python -c "import asyncio; from site_gpt.app import worker; print(asyncio.run(worker.enqueue_due_retention()))"
uv run python -c "import asyncio; from site_gpt.app import worker; print(asyncio.run(worker.enqueue_due_topics()))"
uv run python -c "import asyncio; from site_gpt.app import worker; print(asyncio.run(worker.enqueue_due_sitemap_scans()))"
uv run python -c "import asyncio; from site_gpt.app import worker; print(asyncio.run(worker.enqueue_due_insights()))"
uv run python -c "import asyncio; from site_gpt.app import worker; print(asyncio.run(worker.enqueue_due_digests()))"
```

`ingest` has no such helper: its producer is the HTTP route, so the operator action
is `POST /api/ingest` (or `/api/v1/ingest` with a key) with the `website_id`, or a
worker restart, which runs `requeue_stuck_ingests` before consuming.

| Type | Producer to use | What makes the producer queue nothing | Idempotency caveat if it does run | Wait when left alone |
|---|---|---|---|---|
| **`ingest`** | `POST /api/ingest` | `claim_ingest` refuses while `ingest_status = processing` and younger than `STUCK_INGEST_AFTER` (6 h); after that it takes the claim over | Re-crawls and re-embeds the whole site. Upserts are by `(website_id, url)` and chunks are replaced, so text is rewritten rather than duplicated — but the crawl also deletes documents it no longer lists, cascading their embeddings | up to 6 h (stuck-ingest recovery), otherwise `CRAWL_REFRESH_HOURS` (24 h) |
| **`digest`** | `enqueue_due_digests()` | a stamped `sent_at`, or an unsent claim younger than `DIGEST_CHECK_SECONDS` (1 h); with `DIGEST_ENABLED=false` nothing is ever queued | Sends the period's email again. The unique `(company_id, period_start)` row is written **before** the send, so a crash after the mail server accepted but before `sent_at` commits is a real duplicate-send path (finding 3), not a theoretical one | up to 1 h for the claim to go stale, then the next `digest_hour` |
| **`retention`** | `enqueue_due_retention()` | a company with no policy or a zero-day policy | Safe to repeat: deletes `created_at < cutoff` in id-scoped committed batches, so a second run past the same cutoff finds nothing new. It is destructive — the handler honours `"dry_run": true` (and `POST /api/privacy/retention` is the same preview) — so preview before re-running | `RETENTION_CHECK_SECONDS` (24 h) |
| **`topic_clusters`** | `enqueue_due_topics()` | a `completed` run for that window (final) or a `running` one younger than `STALE_RUN_AFTER` (30 min) | Re-embeds the window and calls the naming model again; clusters are replaced only after both succeed, so a failed run leaves the previous labels intact | the next tick, or 30 min for a stale claim |
| **`sitemap_scan`** | `enqueue_due_sitemap_scans()` | the best-effort `sitemap:scan:<website_id>` key inside `SITEMAP_SCAN_INTERVAL_SECONDS` | Re-fetching an unchanged sitemap changes nothing and queues no ingest — which is exactly why a repeat scan does **not** repair a crash that landed after the page diff committed (finding 5); replay the `ingest` instead | `SITEMAP_SCAN_INTERVAL_SECONDS` (24 h) |
| **`insights`** | `enqueue_due_insights()` | nothing: every opted-in company is queued on every tick. Per conversation, a `completed` row is refreshed only when the conversation grew and a `processing` row younger than `STALE_CLAIM_AFTER` (30 min) is skipped | Re-runs the provider classification for whatever is `failed` or stale; labels are refreshed in place, never duplicated, so the cost is provider spend | `INSIGHT_INTERVAL_SECONDS` (24 h) |

The one thing that is not a producer: `redis-cli LPUSH queue:jobs '{"type":
"retention", "company_id": "<uuid>"}'` still works. `SqlDelivery.claim` drains it
into a `job_queue` row (an ad-hoc key when its ids are missing) and runs it from
there with the row's `job_id` and retry budget. It skips every producer claim, so it
can repeat work the claim exists to prevent. It is recorded here because it is
the only path left when the producer itself is broken — whether it stays available
to an operator is D9 §3's call, not this document's.

### 4. What `job_id` does and does not prove

> Under the cutover, `job_id` is the `job_queue.id` and is durable: the row's `state`, `attempt`, `lease_expires_at` and `last_error` are readable beside it. The pre-cutover limits below no longer apply to a claimed job.

It **does** prove:

- that one pop, one skip (`worker.job.unknown`) and one failure (`worker.job.failed`)
  are about the same delivery — the three lines that carry it;
- that a redelivery carried the same identity: `envelope()` preserves an existing
  `job_id` and `claim_of()` reports the `attempt` the payload arrived with;
- that a payload pushed without one — by an operator, by `redis-cli`, or by a
  producer that predates the seam — is still followable: the row's id is minted when
  the message is drained, and its `attempt` starts at 0;
- that a delivery record exists: a claimed job has a `processing` row, and `done`
  and `dead` are terminal states;
- which `request_id` the handler's own lines will carry, since the loop binds one per
  job.

It **does not** prove:

- that the job ran or changed anything: under the cutover `done` proves the handler
  returned, not that its external side effect is exactly-once; before the cutover
  `complete` was a no-op and no terminal record existed;
- uniqueness or de-duplication of a hand push: the live-key index suppresses a
  second row for the same `(type, natural_key)`, but two malformed payloads with no
  key get separate ad-hoc rows; the same id appearing twice is still the only
  evidence of a redelivery;
- attempt semantics: under the cutover `attempt` is the row's own count, incremented
  by `fail`; under the test `NullDelivery` every delivery is still `attempt: 0`. A
  non-zero attempt proves the row failed at least once, not why;
- that a replay is safe: `attempt: 1` says nothing about what the first attempt left
  behind (a half-refreshed crawl, an email already at the mail server);
- age: the row has `created_at` and `not_before`, so a job's wait is queryable; the
  Redis nudge itself still carries no per-job timestamp;
- that the log holds the only copy: before the cutover nothing durable stored the
  id; the row now does, and the log is the trace, not the record;
- authority: nothing in the id says who asked for the run, or whether it was allowed.

### 5. Replay — D9's answer, implemented 2026-11-30

D9 records the replay mechanism, and it is now `scripts/jobs.py`: `replay --job-id … --actor …` keeps `attempt`, raises `max_attempts` by one profile's attempt count (6 interactive, 4 periodic, 1 send), reads the delay clamped at the table's last entry, returns a `dead` row to `queued` with `not_before = now` and writes one `platform_audit_logs` row (`job.replay`) carrying the type, the natural key, the previous state and the ceiling before and after. `dead --limit` lists the stopped rows with their attempt and last error, and `--actor` is required because an out-of-band action still has to say who took it. `tests/test_job_replay.py` covers the grant, the three profiles, the clamped retry, the audit row, the refusals and the CLI. It replays `job_queue` rows only: a single `digest_recipients` row is replayed by `scripts/jobs.py replay-recipient` (§5a), not by this command. The table below keeps the policy questions D9 left open.

| Question | Owner | Recorded here |
|---|---|---|
| Who may re-push a job — role, on-call, approval, self-service? | D9 §3 | **answered by D-3 (§5a, 2026-12-02):** the deployment operator, a human with shell access to a host that can reach the database, for both the job and the recipient replay; `--actor` is mandatory and audited, `--reason` too; no HTTP route, API key, tenant role or console route; no second approver, no self-service |
| Where a replay is recorded — audit row, event, log? | D9 §3/§4 | **answered:** one `platform_audit_logs` row `job.replay` (actor, job id, type, previous state, `attempt`, ceiling before and after); the row's own `attempt` still leads the next `worker.job.received` |
| Whether a replay may happen before the cause is found, and for which types | D9 §3 | **answered by D-3:** yes for both paths and for every type — the cause may be outside the system (a wrong address, a provider outage) — with the state refusals below as the only precondition; `--reason` records the operator's judgment |
| Whether the hand push stays available to an operator at all | D9 §3 | **answered by D-3:** yes; `scripts/jobs.py` is its surface for both paths, and for a `sending` recipient row it is the only recovery |

The mechanism is recorded and the CLI exists. What was missing then — the matrix run on disposable infrastructure and the dead-row visibility — landed, and V6-20 was signed on 2026-12-05 with gate V6-2G box 1; the *Second full run* section records the measurement.

### 5a. Replay for `digest_recipients` — implemented 2026-12-02

§5 replays a `job_queue` row. The one recovery path it does not cover is a **detected loss of a single digest email**: D9 §8.7 chooses the pre-send stamp over a provider idempotency key, so a crash after the mail server accepted but before the row is stamped `sent` leaves that recipient's row in `sending`, and nothing may resend it automatically. The operator resolves it, one recipient at a time. This section records the path, the decisions behind it and what is still open. **Stage 0's sender is implemented (2026-12-02)**: `send_period` writes the recipient rows, applies D-1's failure states and returns D-2's four exits, covered by `tests/test_digest.py`. Every item of Stage 0's documented scope has landed: the `digest.send_unknown` counter (item 5) and the per-row attempt budget (D-2 rule 5) both landed 2026-12-03. **Stage 1's per-recipient replay is implemented (2026-12-02)** as `services/digest.py::replay_recipient`, reached as `scripts/jobs.py replay-recipient`, with `scripts/jobs.py recipients` as the read; `tests/test_digest.py` covers the refusals, the pre-send grant, the send and the period-completing stamp. The work is tracked as sub-task **V6-20a** in [`PLAN_V6.md`](../plans/PLAN_V6.md) → V6-20, which carries Stage 0, the B1–B9 blockers, the decisions (D-1, D-2 and D-3 settled 2026-12-02) and the evidence each stage needs.

**What existed before Stage 0, and why it was not enough.** Until 2026-12-02 `services/digest.py::send_period` claimed the period, built it, resolved recipients (`digest_recipients`, else the company's active admins/managers), looped `send_email_async`, and then stamped `digest_log.sent_at` and `recipient_count` only if at least one send succeeded. It wrote no recipient rows, recorded no per-recipient outcome, and a period whose every send failed deleted its claim and returned `failed` — the 2026-12-01 matrix run caught this (digest scenario 5: the job ends `done` with no `worker.job.failed`), so the row-level retry never saw the failure. `job_queue.replay` and `scripts/jobs.py replay|dead` therefore had nothing per-recipient to act on. Stage 0 replaced that path: the rows are written, a failure leaves its row `pending` or `sending` per D-1, the claim is kept after every send attempt, and the exits are D-2's four; the `digest.send_unknown` counter landed on the ops view on 2026-12-03 (B5) and the per-row attempt budget the same day, so Stage 0 has no open item.

**Stage 0 — the sender, without which a replay has no target.** This is V6-20's own remaining work (§8.7), and each item is a prerequisite rather than a detail of the replay:

1. One `digest_recipients` row per resolved recipient when the period is claimed, `pending`, address stored.
2. `pending → sending` in its **own commit** before the SMTP call, so a crash leaves `sending`, not `pending`.
3. `sending → sent` and the address cleared in the same transaction once the server accepts.
4. A failed send records `last_error` on its row and does not end the job; the row's next state is decision **D-1** below (settled 2026-12-02).
5. `digest.send_unknown` — a count of rows stuck `sending` past a threshold — because that is the page an operator answers (implemented 2026-12-03: `services/digest.py::send_unknown_snapshot`, threshold `SEND_UNKNOWN_AFTER` = 6 h).
6. `digest_log.sent_at` must stop meaning "this job loop finished" (decision **D-2**, settled 2026-12-02: `sent_at` means every recipient is `sent`, and the re-queue gate is "at least one row exists and none is `pending`").

**What Stage 0 does not do yet (2026-12-03).** Nothing: every item of the list above is code, and the two items that were open after Stage 0 landed — item 5 and D-2 rule (5) — are recorded below and in the paragraph above.

**D-2 rule (5), the per-row attempt budget — implemented 2026-12-03.** `send_period` raises `attempt` before each SMTP call (it always did) and the retry is now bounded by `SEND_ATTEMPT_CEILING` = **3 sends**, a module constant beside `SEND_UNKNOWN_AFTER` rather than a setting, settled with the repository owner on 2026-12-03. D9's `digest` profile is **1 attempt per period**, which describes the job; applied to a row it would park the first provable pre-`DATA` failure `dead` and throw away D-1's retry, so the row gets three sends — the first plus the next two digest hours — and a provable pre-`DATA` failure at the third leaves it **`dead`** with `last_error` still carrying D-1's `phase=pre_data class=…`. That is the state the table's check constraint accepts, the exits table counts and Stage 1 replays: no automatic send follows, D-2's no-`pending` exit settles the period (`partial`, `retry: false`) and the operator's audited replay is the only way on. The rule is deliberately narrow: a `sending` outcome keeps D-1's state at any attempt count, because nothing retries it automatically anyway, and a replay does not check the ceiling — `attempt` there is a record, and the grant is an explicit operator decision (a replay that fails pre-`DATA` leaves `pending` again; the next digest hour spends one of the remaining sends and re-evaluates). `attempt` is the count of sends made, so `SEND_ATTEMPT_CEILING` reads as "three sends". The ops view now counts the other half too: `digest.dead_recipients` is a warning carrying the count and `oldest_dead_period_age_seconds`, beside `digest.send_unknown`, so a row that used up its attempts needs no CLI to be noticed. That age is the oldest dead row's **`period_start`**, not its `updated_at`: a dead row's own timestamp is when its last attempt failed — it moves on every write and says nothing about how stale the undelivered report is — while the period is the clock the replay lives on, so the figure reads directly against `replay_window_days` (2026-12-04). `sending` rows keep `updated_at`, where "how long has this send hung" is the question. `tests/test_digest.py` covers three pre-`DATA` failures ending `dead` with D-2's `partial`/`retry: false`, and an in-exchange failure staying `sending` at the same count.

**Item 5, `digest.send_unknown` — implemented 2026-12-03.** `services/digest.py::send_unknown_snapshot` queries `digest_recipients` for the rows D9 §8.7 can strand and `api/ops.py` passes it to `telemetry.build_snapshot` as the `digest` section beside `job_queue`. The stuck-age threshold is settled: `SEND_UNKNOWN_AFTER` = **6 hours**, a module constant next to the sender rather than a setting, because the window follows from the send path — an SMTP exchange settles in seconds, so six hours means a crash or a hung worker — and matches `ingest_claim.STUCK_INGEST_AFTER`; the repository owner took the number on 2026-12-03. The view separates the two readings an operator needs: `sending` counts every in-flight row (the normal case while a digest runs) and `unknown` counts only the rows past the threshold, which is the count that pages. `unknown_rows` names the oldest five (id, company, period, attempt, age) and never the address or `last_error` — those stay in the row and in `scripts/jobs.py recipients`. `telemetry.evaluate` raises `digest.send_unknown` as a **warning** with the count, the oldest age and the threshold, and the number also rides in `thresholds.digest_send_unknown_seconds`. The alert is read even while Redis is down, because the rows are in the database and a dead Redis must not hide a stranded recipient; an unreadable database returns `ok: False` and stays silent, since `api.database_unreachable` already names that cause. **Both counts and both oldest-age figures are scoped to the replay window** (`period_start` inside `DELIVERY_RETENTION_DAYS`, the same test `replay_recipient` refuses on, reported as `replay_window_days`): a row past it can never be replayed, so it must not page. The two ages read different clocks on purpose — `oldest_unknown_age_seconds` from `updated_at` (how long the send has hung, against the 6 h threshold) and `oldest_dead_period_age_seconds` from `period_start` (how stale the report is, against `replay_window_days`); `tests/test_digest.py` pins that a dead row written an hour ago but belonging to a three-week-old period reports three weeks. B4's purge now deletes those rows, and the scoping stays as the second guard — a late cut-over on a quiet company cannot raise a page either. `tests/test_digest.py` covers the counting, the oldest-first sample, the address-free view, the unreadable read and both alert directions; `tests/test_job_queue_ops.py` covers the endpoint carrying the section.

**B4, the purge — implemented 2026-12-03.** `services/retention.py::purge_digest_recipients` deletes `digest_recipients` rows whose `created_at` is strictly older than `now - DELIVERY_RETENTION_DAYS` (30), through `delete_in_batches` in `RETENTION_BATCH_SIZE` (1000) committed batches, and `worker.py::purge_expired_digest_recipients` runs it on every `RETENTION_CHECK_SECONDS` tick beside the audit purge, logging `digest.recipients_purged` with the row count. It is **global, not per company**, for the same reason the audit purge is: `purge_company` is queued only for companies with a `retention_days` policy, so a company without one would keep every address and every `dead` row for ever — which is exactly what B4 recorded. The window is the delivery retention, not the visitor-data policy, and it is the replay window: `created_at` is the send attempt that wrote the row and is never earlier than its `period_start`, so a row an operator could still replay is never deleted here, and `idx_digest_recipients_created_at` is the index the filter walks. A `0`-day window deletes nothing (the same "keep for ever" convention as the rest of the module), which also means the ops scoping above still has a job. `tests/test_retention.py::DigestRecipientPurgeTests` covers a row past the window, a row inside it, the exact cutoff (it survives), all four states expiring alike, the bounded batches and the zero-day no-op; `tests/test_worker.py::RetentionPurgeWiringTests` covers the scheduling — the tick calls the purge once, logs its row count, keeps going when it raises, and the wrapper closes its session on both paths; `tests/test_digest.py` keeps the ops-side scoping cases.

**Stage 1 — the replay — implemented 2026-12-02 in `services/digest.py::replay_recipient`, tested in `tests/test_digest.py`.** A recipient replay is *not* a job replay: it is one SMTP send taken from a row that already carries the outcome, so it needs no lease, no `job_queue` row and no handler. It does:

- take the row `with_for_update()` and refuse without a write when the state is not replayable: `pending`, `sent`, a missing row, a row with no address, or a period past `DELIVERY_RETENTION_DAYS`;
- move it to `sending` and increment `attempt` in one commit **before** the SMTP call, in the same transaction as the audit row, so a crash mid-replay still leaves the grant recorded;
- rebuild the message from the period (`build_digest`, `render_digest_html`, `company_name`) using `period_end` from `digest_log` and the stored `period_start` as the key — the body is not stored, and the audit records that it was rebuilt — **before** the flip, so a build failure leaves the row untouched;
- send once with `send_email_async`, then stamp `sent` and clear the address, or record D-1's state and `last_error` on the row (never the address, never the body); and, when this row was the last outstanding one with nothing `pending`, stamp `digest_log.sent_at`/`recipient_count` and emit `digest.generated` exactly as a full delivery does (D-2/D-3) — with the invocation's own clock for the stamp, the same one the flip and the audit row carry, so one replay never reads two different "now"s;
- write one `platform_audit_logs` row: action `digest.recipient.replay`, target the row id, detail `{company_id, period_start, state_before, attempt_before, attempt_after, rebuilt: true, reason, outcome}`. `outcome` is `"granted"`: the table is append-only and the row is written before the send, so the result lands on the recipient row and in the `digest.recipient_replay_failed` line instead of rewriting the audit. The address stays out of the audit and the log; `record_audit` redacts secret-shaped keys, and a recipient address is not secret-shaped, so the call site simply does not pass it.

The CLI surface is the same out-of-band tool and is implemented: `scripts/jobs.py recipients --state sending --older-than 1h --limit 50` (id, company, period, state, attempt, last error, and the address — printed to the operator, never to a log; `--older-than` reads the row's `updated_at`, so a stuck `sending` row ages from its flip), and `replay-recipient --row-id … --actor … --reason …`, with `--actor` required for the same reason §5 requires it and `--reason` required for **every** replay, not only a `dead` row: D-3 records the operator's judgment in the audit rather than a gate, so the CLI does not let it default. The service refuses a `dead` row without a reason on its own; `sending` needs the operator's judgement too and gets the same mandatory flag. No HTTP route and no tenant role: a replay mails a customer.

**Which states are replayable, and why.**

| State | Replay | Reason |
|---|---|---|
| `sending` | **yes** — the case the path exists for | a crash after a possible accept; only the operator can decide to accept the duplicate risk |
| `dead` | **yes**, with a reason | the row exhausted its own budget; a replay grants one send, and `attempt` keeps the history. The sender cannot reach `dead` yet (above), so this row becomes reachable only once the budget exists |
| `pending` | **no** | the next `digest_hour` owns it; a replay would race that tick |
| `sent` | **no** — refused | the address is already cleared and the send confirmed |
| missing row, or a period past `DELIVERY_RETENTION_DAYS` | **no** — refused | the replay window is the retention window (D9 §8.5) |

`attempt` on this table is a record, not a ceiling **for a replay**: every replay is an explicit operator act, so it increments and stops there, which is the one place the job replay's "grant a budget" rule does not transfer and belongs in the CLI's own help text. The sender's automatic budget is the separate question above (D-2 rule 5), not implemented.

**Blockers.** Each of these must be settled before the replay can be implemented as above.

| # | Blocker | Why it blocks | Recommendation |
|---|---|---|---|
| B1 | The per-recipient sender and its replay | Both stages landed (2026-12-02): the rows, D-1's states, D-2's four exits and D-3's replay, tested in `tests/test_digest.py`; item 5's counter and D-2 rule (5)'s attempt budget (ceiling 3) landed 2026-12-03 | Nothing open here; V6-20's own handler windows and Done-when remain |
| B2 | `digest_log.sent_at` has two meanings | `claim_period` returns `None` once it is set, and `period_settled` treats the period as done, so stamping it while rows are still `pending` makes the next `digest_hour` unable to finish them — the opposite makes a finished period look unsent | D-2 below |
| B3 | A send failure has no safe default state | `pending` re-sends a message the server may already have accepted (a duplicate email); `sending` turns a transient SMTP outage into an operator task (a detected loss) | D-1 below — settled 2026-12-02 on the local-sink probe |
| B4 | Nothing purges `digest_recipients` | The table holds addresses; `retention.purge_company` expires `digest_log` but has no `digest_recipients` entry, so the address and the 30-day replay window are both unbounded | **Done 2026-12-03:** `retention.purge_digest_recipients` deletes rows with `created_at` past `DELIVERY_RETENTION_DAYS` for every company through `delete_in_batches`, run from `retention_loop` as `digest.recipients_purged`; it cannot ride `purge_company`, which only runs for companies with a policy |
| B5 | No read shows a stuck recipient on the ops view | `scripts/jobs.py recipients --state sending` listed them (2026-12-02) while `GET /api/ops/status` carried `job_queue` state only | Done 2026-12-03: `digest.send_unknown` counts `sending` rows older than `SEND_UNKNOWN_AFTER` (6 h module constant) and `digest.dead_recipients` counts the rows that used up their attempts, both warnings on the ops view and both scoped to `DELIVERY_RETENTION_DAYS` so an unreplayable row cannot keep them raised |
| B6 | The body is not stored | A rebuild can differ from what the other recipients received (messages purged or changed since), and identical bytes cannot be promised | Rebuild, and say so in the audit; storing the rendered body on the row is the alternative and conflicts with the "ids and parameters only" payload rule |
| B7 | Authority for a replay | §5's table left "who may re-push a job" and "before the cause is found" blank, and a replay here is customer-visible | D-3 — settled 2026-12-02: the deployment operator for both paths, `--actor` and `--reason` audited, no route or tenant role |
| B8 | A rolled period | A replay of a period older than `previous_period` sends a stale report; only retention bounds how stale | Refuse past retention, warn in the CLI below one week |
| B9 | Tests cannot run on SQLite alone | The row lock and the "one row per recipient per period" unique index are the concurrency proof; SQLite ignores `FOR UPDATE` | A PostgreSQL-only module on the `JOB_QUEUE_TEST_DATABASE_URL` pattern, plus a counting SMTP stub for the send. **Done 2026-12-04:** the lock and index in `tests/test_digest_recipients_postgres.py` (9 cases, **9/9** on a throwaway `pgvector/pgvector:pg16`; skips when the variable is unset), and the counting sink in `tests/test_digest_smtp_sink.py` (4 cases, **4/4**, real loopback SMTP, nothing patched between the services and aiosmtplib) |

**Decisions this plan needs (D-1, D-2 and D-3 settled 2026-12-02).**

**D-1 — what an exception does to a row. SETTLED 2026-12-02 by Jacky (repository owner), on the probe run below: a failure the sender can prove happened before the server accepted a body leaves the row `pending`; everything else — including both in-exchange timeouts — leaves it `sending`, and the phase goes into `last_error` because the exception class cannot tell the phases apart.** The sender applies the rule in this order. (1) fastapi-mail's `ConnectionErrors` — a refused connect, a greeting timeout, a login failure — means nothing entered the message exchange, so the row is `pending` with `last_error` `phase=pre_data class=<cause>`; this test comes **before** the aiosmtplib classes, because a greeting timeout's chain contains `SMTPReadTimeoutError`. (2) `SMTPRecipientsRefused`, a server's negative reply to `RCPT`, is also `pending`: no body was offered. (3) `SMTPReadTimeoutError` raised inside the exchange is `sending` with `phase=unknown class=SMTPReadTimeoutError`, since the same class covers a stall before and after `DATA`. (4) Any class the probe did not cover defaults to `sending` — the earlier fail-closed default, now on evidence rather than caution. `last_error` carries the phase and the class name only, never the address or the body, so the decision needs no new column, no migration and no setting: M14's `Text` `last_error` already holds it. A `pending` row is the retryable one — the next `digest_hour` sends it again — and a `sending` row is the detected loss Stage 1's per-recipient replay exists for, which is why `digest.send_unknown` counts `sending` rows alone.

The trade-off is deliberate: a duplicate email cannot be recalled, a detected loss costs one audited operator replay, and a retry is safe only where the probe proved no body was offered. `SMTPDataError` and any other post-`DATA` rejection are outside the evidence and therefore default to `sending`; widening the `pending` set needs a new probe and a new decision, not an inference.

**The probe** (run 2026-12-02 at `32033d4`, `scripts/v6_20_matrix/d1_failure_probe.py`; unpatched `services.mail.send_email_async` → fastapi-mail `FastMail.send_message` → aiosmtplib 5.1.0; this file's own sink on 127.0.0.1, `MAIL_TLS=false`):

| Case | Reached | Raised | Bodies accepted |
|---|---|---|---|
| connect failure (nothing listening) | no SMTP conversation | `ConnectionErrors` (← `SMTPConnectError` ← `ConnectionRefusedError`) | 0 |
| refused `RCPT` (`550 5.1.1`) | after `RCPT`, before `DATA` | `SMTPRecipientsRefused` (aiosmtplib) | 0 |
| timeout stalled at `RCPT` | after `RCPT`, before `DATA` | `SMTPReadTimeoutError` (← `TimeoutError` ← `CancelledError`) | 0 |
| timeout after `DATA` (body read, no final `250`) | after `DATA`, body accepted | `SMTPReadTimeoutError` (same chain) | 1 |
| greeting timeout (TCP, no `220`) | no SMTP conversation | `ConnectionErrors` (← `SMTPConnectTimeoutError` ← `SMTPReadTimeoutError` …) | 0 |

Three things the table settles. The two in-exchange timeouts raise the **same** class — and both took 120 s, because the sender's own `QUIT` waits out a second 60 s timeout — so no exception-type test can locate the phase, and the sender has to record it where it knows it. A greeting timeout is a timeout too, yet provably pre-`DATA` (no verb reached the server, 0 bodies), and only the wrapper says so. And the refused recipient is the clean case: a negative reply, 0 bodies, the client's `RSET`/`QUIT` in the transcript.

**What D-1 does to D-2.** With `pending` now reachable after a failed send, `sent_at` may not be stamped when the loop finishes: a transient connect failure that leaves a row `pending` would otherwise be recorded as a sent period and never retried. An earlier draft put the stamp at "no row is `pending` or `sending`"; **D-2 below settles it on every row `sent` instead** — a `sending` row is not delivery — and moves "stop the hourly re-queue" into a separate predicate over the rows. D-1 also makes `sending` a state that can outlive the job, cleared only by an operator, so "no automatic work left" and "delivered" stop being the same thing: a period whose rows are all `sent` is delivered, one whose remaining rows are `sending` is finished for automation but not delivered, and under a plain `sent_at` predicate the producer would queue it again every `digest_hour` with nothing to send. D-2 therefore has to name the marker that stops the hourly re-queue without claiming delivery — a second stamp, or `claim_period`/`period_settled` reading `pending == 0` as settled; **D-2 settles it below on the second, with the zero-row case kept unsettled**. It also inherits D-1's other consequence: the `send_period` branch that deletes its `digest_log` claim when every send failed must go, because with rows left `pending` the claim is what lets the next hour finish them, and re-creating it would collide with the unique `(company_id, period_start, recipient)` row already there.
**D-2 — when the period is settled. SETTLED 2026-12-02 by Jacky (repository owner): `sent_at` is stamped only when every recipient row is `sent` — that is delivery, and it alone emits the period's integration event; the scheduler's re-queue gate is a separate predicate over the rows — a period needs no job when its `digest_recipients` rows exist and none of them is `pending`.** The rules that follow. (1) `sent_at` keeps one meaning, delivered to every recipient, and `recipient_count` becomes the count of `sent` rows; a period with `sending` or `dead` rows keeps `sent_at` NULL and never reports itself delivered. (2) `period_settled` — the predicate `enqueue_due_digests` asks before queueing — returns True when `sent_at` is set **or** when at least one recipient row exists and no row is `pending`; that second branch is what stops the hourly `digest_hour` loop once the only remaining rows are `sending` (or `dead`): no automatic work is left, those rows are the operator's, and the period must not be queued again to send nothing. (3) Zero rows read as **unsettled**, not settled: a period claimed before Stage 0 inserted its rows, or a crash between the claim and the insert, has nothing to examine, and the stale-claim takeover is what recovers it — a vacuous "no pending" would lose the week silently. (4) `send_period` stops deleting its claim when every send failed (the branch under B2): under D-1 a pre-`DATA` failure leaves rows `pending` and the claim is what lets the next hour finish them, while deleting it would re-create the same rows against the unique `(company_id, period_start, recipient)` index. It ends `sent` only when every row is `sent` (stamp, event); otherwise it leaves the claim and `sent_at` NULL and returns a status that says whether automatic retry remains (`pending` rows) or only the operator does (`sending`/`dead`). (5) How many automatic attempts a repeatedly failing `pending` row gets before it stops being retried is D9's attempt budget applied to the recipient row in Stage 0 — not a second timestamp here. That number is now settled (2026-12-03): `services/digest.py::SEND_ATTEMPT_CEILING` = 3 sends, so a `pending` row retries at the next two digest hours and the third provable pre-`DATA` failure leaves it `dead` — see *D-2 rule (5)* above.

**Amendment to D-2, 2026-12-02 (from D-3) — the job-replay refusal is conditional on rows existing.** D-2's boundary for a job replay is stated as "refuse when recipient rows exist and none is `pending`"; that sentence is amended here, in D-2's own text, so the two settled decisions cannot be read as contradicting each other: **the refusal applies only when rows exist.** A `digest` period with **zero** recipient rows and `sent_at` NULL is accepted by a job replay — it is the crash between the claim and Stage 0's row insert, rule (3) already reads that state as unsettled, and the dead job's row suppresses the producer tick that would otherwise recover it, so the replay is the only path that can rebuild the rows. Rules (1)–(3) are untouched: `period_settled` still reads zero rows as unsettled for the automatic producer, the job replay is the manual path deciding what an operator may do with exactly that state, and `sent_at` is still stamped only when every row is `sent`. Read together, the producer queues a zero-row period, the operator may re-queue its dead job, and neither stamps delivery it did not make.

**Stage 0's sender contract — the four exits.** This table is the whole specification of `send_period`'s outcome under D-2; the `failed` status it returns today is retired, and no exit ends the job as failed or deletes the claim after a send attempt.

| Exit | When | Returned dict | `digest_recipients` writes | `digest_log` writes | Event |
|---|---|---|---|---|---|
| **Full delivery** | every row `sent` | `{"status": "sent", "sent": N, "recipients": N, "pending": 0, "sending": 0, "dead": 0, "retry": false}` | all N rows `sent`, address cleared | `sent_at = now`, `recipient_count = N`, one commit **before** the event | `digest.generated` once, after the stamp commits |
| **Partial, retryable** | ≥ 1 row `pending` | `{"status": "partial", "sent": n, "recipients": n, "pending": p, "sending": s, "dead": d, "retry": true, "reason": "pending recipients retry at the next digest hour"}` | n `sent` (address cleared), p `pending`, s `sending`, d `dead`, every failure carrying `last_error` `phase=… class=…` | no `sent_at` write (stays NULL), `recipient_count` left as it is (0 on a fresh claim), claim kept | none |
| **Partial, operator only** | no row `pending`, ≥ 1 row not `sent` (only `sending`/`dead` left) | `{"status": "partial", "sent": n, "recipients": n, "pending": 0, "sending": s, "dead": d, "retry": false, "reason": "operator replay required for sending/dead recipients"}` | as above; the `sending` rows are exactly what `digest.send_unknown` counts | no `sent_at`, `recipient_count` untouched, claim kept — and `period_settled` now reads True, so the scheduler stops queueing the period | none |
| **Zero recipients** | `recipients_for` returns none | `{"status": "skipped", "sent": 0, "recipients": 0, "pending": 0, "sending": 0, "dead": 0, "retry": false, "reason": "no recipients configured"}` | none inserted — resolution runs **before** the insert | claim row **deleted** in its own commit, `sent_at` stays NULL | none |

The two existing paths this leaves unchanged: **`empty`** (no activity in the period) deletes the claim and writes no rows, and **`skipped`** when `claim_period` returns `None` writes nothing at all (the period is already sent, or a live worker holds it), so its dict carries only `status`, `reason` and `period_start`. Both zero-activity and zero-recipient checks run **before** the recipient rows are inserted, so neither path can leave rows behind for its claim deletion to orphan.

The write order that produces those exits, in one place because the commits are the semantics:

1. `claim_period` — insert the `digest_log` row (`sent_at` NULL, `recipient_count` 0) in its own commit, or take over a stale claim in one.
2. Build the period; no activity → delete the claim, commit, return `empty`.
3. Resolve recipients; none → delete the claim, commit, return the zero-recipient `skipped`.
4. Insert one `digest_recipients` row per recipient, `pending` with the address, in one commit. On a stale-claim takeover the rows may already exist: reuse them and send only the `pending` ones, never insert a second time — the unique `(company_id, period_start, recipient)` index is the guard, and the rows, not the claim, are the concurrency truth, so the loop deliberately does not refresh `digest_log.updated_at` as a heartbeat.
5. Per recipient: commit `pending → sending` (and `attempt += 1`) **before** the call; send; then commit `sending → sent` with the address cleared, or write `last_error` and leave the row `sending` (D-1's ambiguous classes) or return it to `pending` (D-1's provable pre-`DATA` classes).
6. After the loop, read the rows back and take exactly one of the four exits. Nothing here deletes the claim.
7. Emit `digest.generated` only on the full-delivery exit, after the `sent_at` commit.

The dict keys have to reach the callers. `handle_digest` already logs `result.get("sent")` and `result.get("reason")`, so `sent` is the delivered count — today that log line always reads `None`, because `send_period` returns `recipients` instead; return `sent` and keep `recipients` equal to it so `POST /api/digest/send-now`'s existing field keeps its meaning. That route's `DigestSendResult` declares only `status`, `reason`, `recipients` and `period_start`, and a `response_model` drops undeclared keys, so the four counts and `retry` need optional fields added there (additive, no client contract change) or the HTTP body will show the status without the numbers it is meant to explain.

**Why not a second timestamp.** `sent_at` already answers "was this period delivered", and two places read it that way: `claim_period` refuses a sent period, and reporting treats it as delivered. D-1 makes "delivered" and "no automatic work left" different facts — `pending` is work, `sending` is an operator task — so encoding the second fact in the same column would either claim delivery that did not happen or restart the loop it is meant to stop. A new `settled_at` column was the alternative; it needs a migration and can drift from the rows that already carry the state, which is B2's two-meanings problem re-created. The rows are the source of truth, so the gate is a query over them.

**What D-2 does to D-3.** A job replay may re-queue a dead `digest` job only while `pending` rows exist (D-2's amendment above adds the zero-row case rule 3 leaves unsettled): under D-2 a period whose rows are all `sending` is already settled for automation, so replaying its dead job must refuse rather than run a handler with nothing to send, and the operator uses the recipient replay. That replay must also finish the period — when the last outstanding `sending` row becomes `sent` and no row is `pending`, it stamps `digest_log.sent_at`, sets `recipient_count` to the `sent` count and emits the same `digest.generated` event a normal send would; otherwise a period completed by replay would read as undelivered forever while the gate still called it settled, and nothing would notice. It must not stamp `sent_at` while any row is `pending` (the next hour will send it) or non-`sent` (`dead`). Both paths therefore share the D-2 predicate without either owning it.
**D-3 — the two replay paths and who may take them. SETTLED 2026-12-02 by Jacky (repository owner): both paths exist and neither replaces the other — a job replay re-queues a `dead` `digest` job and the handler sends only the rows still `pending`, while a recipient replay sends one row from `sending` (or `dead`) and completes the period when it delivers the last outstanding row; both are out-of-band CLI actions taken by the deployment operator, named and audited, never a route or a tenant role.** An operator reading only the job replay would expect it to finish a partial send, so the CLI help and this section say which one a given period needs.

**Refusals — D-2's predicate, applied to each path.**

- **Job replay** keeps every rule `job_queue.replay` already enforces — the row must be `dead`, it is locked for the update, `--actor` is non-empty, and one `platform_audit_logs` row `job.replay` is written in the same transaction with `attempt` kept and `max_attempts` raised by one profile — and gains the `digest` predicate from D-2: **refuse when `sent_at` is set** (the period is delivered, so there is nothing a handler could send) and **refuse when recipient rows exist and none is `pending`** (settled for automation; the remaining `sending`/`dead` rows are the operator's and a re-queue would run a handler with nothing to send — the recipient replay is the path). One narrow **widening, recorded as an amendment inside D-2 above**: a `digest` period with **zero** recipient rows and `sent_at` NULL is replayable, because that is the crash between the claim and Stage 0's row insert, D-2 rule (3) reads zero rows as unsettled, and the dead row suppresses the producer tick that would otherwise recover it — so the job replay is the only path that can rebuild the rows. Other types keep D9 §8.6 unchanged.
- **Recipient replay** refuses `pending` (the next `digest_hour` owns it and a replay would race that tick), `sent` (already delivered, address cleared, nothing to rebuild), a missing row, and any period past `DELIVERY_RETENTION_DAYS`, which is the replay window D9 §8.5 set; `sending` is the case the path exists for, and `dead` is replayable with a reason. Both increment `attempt` — a record here, not a ceiling — and write one `platform_audit_logs` row `digest.recipient.replay` in the transaction that flips the row to `sending`, **before** the send, so a crash mid-replay still leaves the grant recorded.
- **Neither path may stamp `sent_at`** while any row is `pending` or otherwise non-`sent`; only the recipient replay that delivers the last outstanding `sending` row completes the period, stamping `digest_log.sent_at`, setting `recipient_count` to the `sent` count and emitting `digest.generated` exactly as a normal full delivery does (D-2). A job replay that finishes the remaining `pending` rows ends on Stage 0's `sent` exit and gets the same stamp and event there.

**Who may replay.** The deployment operator — a human with shell access to a host that can reach the database and run `scripts/jobs.py` — for both paths. `--actor` names them and is mandatory; `--reason` is mandatory for a `dead` row and lands in the audit detail whenever it is given. There is no HTTP route, no API key, no tenant role and no `platform_owner` console route: a replay either mails a customer or re-runs provider spend, so it stays out of band even while the console is enabled for other work, and `POST /api/digest/send-now` is not a replay — it goes through `send_period`, which under Stage 0 can only send `pending` rows and refuses a period it did not claim. No second approver is required and no diagnosis is a precondition: a replay may happen before the cause is found, because the cause is often outside the system (a wrong address, a provider outage that has already passed), and the audited `--reason` is where that judgment is recorded rather than in a separate gate. That answers the three questions §5's table left to D9 §3 for the job replay, and fixes the same authority for the recipient replay Stage 1 builds.

**Settlement order — all three settled, in the order D-1, D-2, D-3.** D-1 was taken first (2026-12-02): it changed the one unresolved line in Stage 0's sender and its sink test was needed whichever way it went. D-2 followed the same day — its rule had to be written against the states D-1 fixed, and it settles the question D-1 left open: what stops the hourly re-queue for a period that is finished for automation but not delivered. D-3 closed the set on the same day: its subject is the pair of replay paths, one of which (the recipient replay) did not exist when it was settled and shipped as Stage 1 the same day, and its refusal rules and authority had to be written first because Stage 0's exit statuses and the existing `job_queue.replay` CLI both depend on them. Nothing in D-3 adds code to Stage 0; it fixed what Stage 1 would implement, which it then did.

**Evidence this path has and still needs.** Done in `tests/test_digest.py` (SQLite, 2026-12-02): the state refusals (`pending`, `sent`, missing, address-less, past retention), the single audit row written in the grant's commit **before** the send (observed through a second session, so it is a committed read and not a flush), one send per replay, a `dead` row replayed only with a reason, D-1's two failure states after a replay, and the period-completing stamp and event versus a period with a `pending` row. Still owed: the PostgreSQL row-lock and unique-index case (B9), a counting SMTP stub against a real sink, a crash-after-accept simulation, a next-`digest_hour` run finishing `pending` rows only, purge past `DELIVERY_RETENTION_DAYS`, and a job-replay case proving it does not re-send a `sent` row.

**What this does not change.** R5 and V6-20 stay open. The path adds no migration, no setting and no dependency (code only). The seven-scenario matrix already records the `digest` handler windows this path is meant to close (*Seven-scenario matrix run* above, `digest` rows 3 and 5: the duplicate send and the swallowed total failure, 2 mails for one period and a period that ended `done` with no mail and no failure event); this section records what closing the second half — the operator's per-recipient action — requires.

### 6. What this runbook does not decide

D9 decided the guarantee, mechanism, retry limits and replay shape on 2026-11-29; the
replay CLI is implemented (§5), and its evidence on disposable infrastructure is
the open part. This section is the pre-decision record; the options remain in the
D9 brief in
[`preflight-v6.md`](preflight-v6.md#appendix--d9-decision-brief).
