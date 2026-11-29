# V6-20 — background-job delivery matrix (evidence)

| | |
|---|---|
| Status | **Evidence for V6-20, plus its mechanism-neutral seam.** V6-20 has not started and **D9's record is [`PENDING — Recorded decision D9`](preflight-v6.md#pending--recorded-decision-d9)**: this records what the queue and each handler do today, not what they should do. The defects in findings 1, 8 and 9 were repaired as standalone fixes on the same branch, and the seam section's job envelope and `NullDelivery` — no observable behaviour change — were implemented on 2026-11-26 without deciding anything. Nothing else here is a change or a policy choice. |
| Snapshot | Readings taken on `feat/v6` at `3a4dbde`, Alembic head `0b22b30bf930` (2026-11-23); findings 1, 8 and 9 were then fixed on the same branch (`e4bdc21`, `ab7cb8a`, `88860c6`) and this document was updated to match. |
| Queue | `enqueue_job` is `LPUSH queue:jobs` (`services/redis.py:152`); the consumer is `BRPOP queue:jobs` (`worker.py:268`) followed by dispatch. There is **no acknowledgement, visibility timeout, retry counter or dead-letter list**: once `BRPOP` returns, the message exists only in the worker's memory, and a handler exception is caught, printed with a traceback, and the message is gone. `lpush` + `brpop` makes the queue FIFO. |
| Readings | `worker.py`, `services/redis.py`, `services/ingest_claim.py`, `services/digest.py`, `services/topics.py`, `services/insights.py`, `services/retention.py`, `services/sitemap.py`, `services/mail.py`. The crash column is what those paths imply; no crash was injected. |

## Matrix

| Job (payload) | Producer | Re-arm path | Idempotency key | Destructive side effect | A crash between `BRPOP` and commit loses |
|---|---|---|---|---|---|
| **`ingest`** (`website_id`) | `POST /api/ingest` and `/api/v1/ingest` after `claim_ingest`; `handle_sitemap_scan`; `scheduler_loop` re-crawl (`CRAWL_REFRESH_HOURS`); `requeue_stuck_ingests` at startup and on each scheduler tick. | `websites.ingest_status` + `updated_at`. `claim_ingest` takes over a `processing` row older than `STUCK_INGEST_AFTER` (6 h); `recover_stuck_ingests` flips it to `failed` and re-enqueues. | The website row's atomic claim (`UPDATE … WHERE not processing OR older than 6 h`), taken by the **producers**; the crawl itself upserts `documents` by `(website_id, url)` and replaces chunks. The consumer never re-reads the claim, so a re-delivered job re-crawls instead of being refused. | Deletes `documents` whose URL the crawl no longer lists (only when the crawl returned something), deletes embeddings of an extra document that has no usable text, and cascades embeddings of removed documents. | The message. The row is already `processing`, so the website looks busy until the 6 h stale window, then `recover_stuck_ingests` re-queues it. Per-document commits mean a crash leaves **partially refreshed** knowledge until that retry. |
| **`digest`** (`company_id`, `period_start`, `period_end`) | `digest_loop` → `enqueue_due_digests` (`DIGEST_ENABLED`, company `digest_enabled`, matching `digest_hour`, `period_settled` false). Also queued after the `topic_clusters` job for the same week, so the digest reads completed clusters. | A `digest_log` row per `(company_id, period_start)`. `claim_period` creates it before the email; once it is older than `DIGEST_CHECK_SECONDS` it no longer settles the period, so the scheduler queues it again in the company's `digest_hour` and the job takes the claim over; a claim is deleted when the period is empty, has no recipients, or **every** send failed. | Unique `digest_log (company_id, period_start)` + `sent_at`: only one worker can stamp a period. | Sends email (external), writes `digest.generated` integration event, and deletes its own claim row on the empty/no-recipient/all-failed paths. | The message, but the claim is what matters: crash **before** the claim commits → nothing happened, `period_settled` is false and the next send hour queues it again. Crash **after the mail server accepted but before `sent_at` commits** → the period is re-sent once its claim is stale and the scheduler next queues it, i.e. at the following send hour, up to a day later (**duplicate email**). Crash after a partial send (`sent > 0` already stamped) → the failed recipients are never retried. |
| **`retention`** (`company_id`, optional `dry_run`) | `retention_loop` → `enqueue_due_retention` for `retention.companies_with_policy`. The missing `await` that made this a no-op has been fixed (finding 1), so the daily purge is actually queued. | Only the daily loop; the job has no claim row and no stale recovery. A hand-queued job (`{"type": "retention"}`, dispatched through `_JOB_HANDLERS` at `worker.py:1158`) runs once. | The policy's cutoff: deletion is `created_at < cutoff` (conversations by `last_message_at`) in id-scoped batches, committed individually, so a repeat run deletes nothing already gone. | Hard-deletes `chat_messages`, `chat_feedback`, `handoff_requests`, `contacts`, `digest_log`, `conversations`, `attachments` rows and their files on disk, and expired `extra_documents` (text + embeddings). | Nothing, in the sense that a partially applied purge is safe to resume: each batch commits on its own and the next run re-selects by age. The schedule itself was the failure mode until finding 1 — nothing was queued automatically at all — so a lost job simply waits for the next daily tick. |
| **`topic_clusters`** (`company_id`, `period_start`, `period_end`) | `topic_loop` → `enqueue_due_topics` (company opt-in, `window_settled` false); `enqueue_due_digests` queues it before the digest for an unsettled week. | `topic_cluster_runs` row unique on `(company_id, period_start)`: the insert **is** the claim. `completed` is final, `running` is skipped while its heartbeat is fresh and taken over after `STALE_RUN_AFTER` (30 min), `failed` is retryable; `recover_stale_runs` flips dead claims to `failed` on each tick. | The unique run row per window; clusters replace the window only after embeddings and names exist, so a failed run leaves the previous clusters. | Replaces the window's `topic_clusters` rows (derived data only); an empty window clears them. Nothing source-level is deleted. | The message; the window is re-queued on the next loop tick once `window_settled` sees a stale/failed run. Cost of the crash is a **repeated embedding + naming call** after the 30 min stale window, not lost data. |
| **`sitemap_scan`** (`website_id`) | `sitemap_loop` → `enqueue_due_sitemap_scans` (company opt-in, website `active` with a sitemap URL, Redis key absent). | A best-effort Redis key `sitemap:scan:<website_id>` with TTL `SITEMAP_SCAN_INTERVAL_SECONDS`, written after the enqueue; a missing key or Redis error means one extra scan, never a skipped one. No database claim. | No database key. Safety is in the order: nothing changes unless a fully successful, non-empty fetch came back; adds are `(website_id, url)`-scoped; retiring is idempotent. | Marks vanished pages `inactive` and deletes **every** `documents` row of that URL (embeddings cascade), adds new pages, and queues one `ingest` through `claim_ingest`. | The message, and the Redis key is already set, so the website waits a full interval. A crash **before** the handler's commit applies nothing (one transaction). A crash **after** that commit but before the ingest enqueue leaves the page list changed and **no ingest queued**; the next scan sees `added=0, removed=0` and queues nothing either, so the knowledge catches up on the periodic re-crawl — or, when the crash came after `claim_ingest` had committed, at the 6 h stuck-ingest recovery, which flips the stranded `processing` row to `failed` and re-enqueues it. |
| **`insights`** (`company_id`) | `insight_loop` → `enqueue_due_insights`, which queues **every** opted-in company on every tick with no settled check. | `conversation_insights` row unique on `conversation_id`: the insert is the claim. A `processing` claim older than `STALE_CLAIM_AFTER` (30 min) is taken over in place; `failed` is retryable; `completed` is refreshed when the conversation has grown. The loop's next tick re-queues the company regardless. | The unique `conversation_id` row (one label set per conversation), refreshed rather than duplicated. | Writes derived labels (`sentiment`, `resolution`, `summary`, model, status) only; the FK cascade is the delete path. No source rows are touched. | The message only. The next interval re-queues the company; conversations left in `processing` by the dead run are taken over after 30 min. Cost is a **repeated provider call** for that batch, not lost data. |

## Findings that belong to V6-20

1. **The retention scheduler enqueued nothing — found and fixed.** `worker.enqueue_due_retention` (`worker.py:506`) called `enqueue_job({...})` without `await`, and `enqueue_job` is a coroutine (`services/redis.py:152`): the call produced a never-awaited coroutine, pushed nothing, and `retention_loop` still logged `retention purge queued for N companies` from the returned id list. A company's retention policy was therefore enforced only by a hand-queued job or the privacy purge endpoint. No test or gate covered the producer. **Fixed on `feat/v6` as a standalone bug fix:** the call now awaits, and `EnqueueDueRetentionTests` in `tests/test_worker.py` proves an opted-in company is enqueued with the right payload and a zero-day policy queues nothing. This is a defect repair, not a V6-20 start — the queue contract, retry policy and D9 are untouched.
2. **No delivery guarantee exists at the queue level.** Every type relies on its own record or its loop's next tick. `ingest` is the only type with an explicit stale claim (6 h) and startup recovery; `digest`, `topic_clusters` and `insights` use 30 min / `DIGEST_CHECK_SECONDS` claim windows; `retention` and `sitemap_scan` have no claim row at all.
3. **Duplicate external sends are possible for `digest`.** `sent_at` is stamped only after every recipient has been attempted, so a crash between "mail server accepted" and that commit re-sends the period. A partial send (`sent > 0`) stamps the period and never retries the failed recipients.
4. **Duplicate provider spend is possible for `topic_clusters` and `insights`** after a crash: their claims prevent concurrent runs, not a second run after the stale window.
5. **A `sitemap_scan` crash can leave knowledge stale until the refresh schedule**, because the page diff commits before the ingest is enqueued and a repeat scan sees no change to act on. A crash that lands after `claim_ingest` committed but before the enqueue is the milder case: the website row is stranded in `processing`, so `recover_stuck_ingests` re-enqueues it at the 6 h window.
6. **A deterministic failure repeats every interval** for `digest`, `topic_clusters` and `insights`, because their loops re-queue on a timer with no attempt counter. Nothing bounds the number of repeats; only the claim windows bound concurrency.
7. Everything above is observed on the current code; none of it is a behaviour change, a policy choice or a D9 decision.
8. **The scheduler loops held no reference to their own tasks — found and fixed.** `worker()` started its seven loops with bare `asyncio.create_task(...)` calls and kept none of the tasks; the event loop stores tasks weakly, so a loop that is still running can in principle be garbage-collected and its timer then stops silently. `start_background_loops()` now starts every loop through `_keep_task`, which holds it in the module-level `_background_tasks` set and releases it through a done-callback. The same loops start under the same conditions, so no job, queue or claim semantics changed. **Fixed on `feat/v6` (`ab7cb8a`)**; `BackgroundLoopRetentionTests` in `tests/test_worker.py` pins the reference set, the release on completion and the no-duplicate rule. The collection itself is not reproducible on CPython 3.13 — the loop's timer handle keeps a strong reference — so what is tested is the bookkeeping, not a collected task.
9. **A fire-and-forget email could fail silently, and the coroutine could be abandoned — found and fixed.** `send_email` schedules `send_email_async` when a loop is running and no caller holds the result, so an SMTP failure surfaced only as asyncio's garbage-collection warning; `_log_failed_send` now retrieves that exception and logs it without the recipient. The coroutine is also built before `loop.create_task`, so a loop that refuses the task (typically during shutdown) raised into the caller and left the coroutine un-awaited: the scheduling step is now guarded the way `integrations.emit_event` guards its own, closing the coroutine and logging the loss instead of raising. **Fixed on `feat/v6` (`ab7cb8a`, `88860c6`)**; `BackgroundSendLoggingTests` and `UnschedulableSendTests` in `tests/test_mail.py` cover the logged failure, the quiet success and the refused schedule. The SMTP failure is mocked and no shutdown-time `RuntimeError` was reproduced — only injected — so the loss is recorded, never retried.
10. **Producers re-create work regardless of a dead job or attempt state — a per-job attempt limit bounds one job, not the work.** Every producer in the matrix runs on its own timer and never reads a job's delivery state: `enqueue_due_insights` (`worker.py:1037–1054`) queues **every** opted-in company on every `INSIGHT_INTERVAL_SECONDS` tick with no settled or failed check; `enqueue_due_digests` (`worker.py:627`) queues a period again as soon as its `digest_log` claim is older than `DIGEST_CHECK_SECONDS`, whether the previous run failed, finished late or stopped; `retention` and `sitemap_scan` re-queue on the daily loop and after the `sitemap:scan:<website_id>` key's TTL; `topic_clusters` re-queues a `failed` run. Nothing the queue carries is visible to a producer — `attempt` lives inside the popped message and `NullDelivery` persists nothing — and no producer key says "this company or period already has a stopped job". Whatever a mechanism adds to a delivery record is therefore scoped to **one** `job_id`: the next tick or send hour mints a new job with `attempt: 0` and runs the same failing work again. This is finding 6 restated as a mechanism property: an attempt limit cannot bound repeats by itself. That is evidence about the producers as they are; whether a producer should suppress a key with a stopped job, carry an attempt budget across re-enqueues, or stay unchanged is D9's retry/terminal-state question, and D9's answer is [PENDING — Recorded decision D9](preflight-v6.md#pending--recorded-decision-d9).

    **Consequence for the gate.** Gate V6-2G scenario 6 asks for "bounded attempts, then a terminal state; no repeat every interval; the failure is visible without reading a log" (`preflight-v6.md` → the V6-2G matrix). Delivery work alone can satisfy the terminal state and the visibility clause, but not the no-repeat clause: with the producers unchanged, the terminal job is followed by a fresh one on the next interval. The scenario cannot pass without a producer rule, whichever mechanism D9 chooses.

## What this does not decide

- Whether the guarantee should be at-least-once, at-most-once or job-specific (D9).
- Whether to add acknowledgement/visibility-timeout, a reliable Redis processing list, or a database outbox.
- Retry limits, backoff, dead-letter ownership and the replay procedure.
- Whether producers should stop re-creating a job whose earlier attempt was stopped — finding 10 records the current producer behaviour and why scenario 6 depends on it, without proposing a rule.
- Any further code change: finding 1's missing `await` was repaired as a standalone bug fix (it restored the behaviour the loop already claimed), and nothing else recorded here is a change, a policy choice or a D9 decision.

The first three questions above are D9's, and the brief that records their options is `docs/preflight-v6.md` → `Appendix — D9 decision brief`: §1a carries the consequences of an acknowledgement list and of a durable job record for each of the six job types, and §6 the evidence matrix that would close V6-20 and gate V6-2G box 1. D9's answer is [PENDING — Recorded decision D9](preflight-v6.md#pending--recorded-decision-d9), so this document still decides none of them.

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

Across the six, at this snapshot: **0 of 6** types have a delivery record, **2 of 6** (`retention`, `sitemap_scan`) have no claim of any kind, **6 of 6** have no attempt counter, and a failed job is visible only as a `worker.job.failed` line plus the `ops:worker:job_failures` counter (findings 2, 6 and 7).

### Three gaps that are not delivery problems

These are handler and side-effect windows. No acknowledgement mechanism closes them, and building one here would not change them:

1. **`digest` duplicate and partial send.** The duplicate comes from `sent_at` being stamped after the mail server accepted, and the missing recipient retry from `sent == 0` being the only path that releases the claim. Closing them needs a pre-send stamp or a provider idempotency key and a per-recipient record — a side effect, not a delivery. Whether a repeat is acceptable for a digest at all is D9 §2's per-type classification.
2. **`sitemap_scan` diff-then-enqueue.** The page diff commits, then the ingest is claimed and enqueued as separate steps. Closing it means recording the intended ingest in the same commit as the diff (or holding the sitemap job until the ingest is enqueued), which is what the durable-record option makes possible and the acknowledgement list only makes retryable.
3. **`ingest` redelivery.** `handle_ingest` sets `processing` itself instead of consulting `claim_ingest`, so a redelivered job re-crawls and re-embeds while another worker's crawl of the same site may be running. Adding the check changes the type from at-least-twice to at-most-once while the row says `processing`, which is the choice D9 §2 has to name — so it waits.

### The mechanism-neutral seam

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

**The second implementation, in tests only.** `tests/test_worker_delivery.py::AckListDelivery` is an acknowledgement list written against nothing but the same three calls — `claim` marks an id in flight (and answers `None` for one already claimed), `complete` drops it, `fail` drops it and increments the attempt — and the consumer scenarios above run through it by replacing `worker.NullDelivery`, the one name the loop already reads. The handled-job, raising-handler, unknown-type and redelivery cases pass with it, a redelivery of the same `job_id` is claimed at `attempt 1` after a failure, and two copies of a payload with no id each get their own id and both run. So the three calls are enough for a mechanism that keeps state, and the duplicate rule stays D9 §2's: no line of `worker.worker()`, no handler and no `src/` module knows the class exists. Recorded 2026-11-26: full suite **79 modules / 1351 Python tests OK**, `node --test tests/*.mjs` **46/46**, Alembic head unchanged at `0b22b30bf930`. Gate V6-2G was re-run through `scripts/gate_v6_2g/run_disposable_redis.sh` on the pushed HEAD, `2c59e9f` (2026-11-27T00:23:03+00:00, clean tree so the commit cell carries no `+dirty`) — **11 passed, 3 blocked (items 6, 8, 12), 0 failed**, exit 0 — with the gate asserting this seam's evidence rather than just the counts: item 5 `Repeated job failure` pairs three `worker.job.received` lines with three `worker.job.failed` lines by `job_id` and requires `attempt` and `job_type` to match on each, and item 13 `Graceful shutdown` sends `kill -TERM` into two job types, a `digest` build and then a `retention` purge, each held on a table lock — both finish (11.2 s, 11.2 s) before `worker.stopped {"graceful":true}` with no `worker.job.failed`, and the hand-pushed payloads carry no envelope, which exercises the pop-time normalisation path for real.

**Sequence:** this was the first V6-20 commit — a refactor plus two additive log fields, with no policy in it. The replay/dead-letter procedure can be written in the same mechanism-neutral form (job id, outcome, who may re-push), but its pass conditions in the D9 brief's §6 stay unmet until the second implementation exists.

## What a crash, a duplicate and an unknown actually do (rehearsal)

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

**What this does not do.** It ticks no box in `plans/PLAN_V6.md`: V6-20 stays unticked, gate V6-2G box 1 stays unsignable, and the D9 brief's §6 pass conditions are unchanged. It decides none of D9's four questions — it does not say whether a lost job is acceptable, whether a duplicate is, what the retry limit should be, or where a failure should be surfaced. It measures the behaviour those questions are about, on the day of the run, so the answer can be chosen against numbers instead of a reading of the code.

## Operator runbook for background jobs (mechanism-neutral, before D9)

What an operator can do **today**, on a queue that acknowledges nothing. It describes
telling that work is happening, recognising a lost or stopped job from outside, and
putting the work back through the job's own producer with that producer's claim and
idempotency caveat attached. It is deliberately **not** the replay procedure V6-20's
Done-when asks for: the questions only D9 can answer — who may replay, and where a
replay is recorded — are left as blanks in §5.

Read-only throughout. Nothing here re-queues automatically, changes a job's handling
or decides a mechanism; the two actions it describes are a producer tick and, as a
last resort, a hand push.

### 1. Telling that work is happening

Queue-level, for the deployment as a whole:

```bash
redis-cli LLEN queue:jobs                       # backlog depth
redis-cli GET ops:queue:last_pop                # when a worker last took something off
redis-cli GET ops:worker:heartbeat              # legacy: some worker is alive
redis-cli --scan --pattern 'ops:worker:heartbeat:*'   # one per worker: <host>:<pid>
redis-cli GET ops:worker:job_failures           # handler raises inside the alert window
OPS_STATUS_TOKEN=… uv run python scripts/ops_status.py   # exit 0 clean / 1 critical / 2 unreadable
```

What each of those does **not** prove: `last_pop` is "a worker popped *a* job", not
"this job ran"; the heartbeat names the loops the process started (`queue`,
`scheduler`, `delivery`, `retention`, `topics`, `sitemap`, `insights`, plus `digest`
only when `DIGEST_ENABLED`), not that any of them did work; `job_failures` counts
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
   `worker.count_low` when `OPS_EXPECTED_WORKERS` is configured. Anything the dead
   process had already popped is gone: no `worker.job.failed`, no counter increment,
   because the process that would have written either is gone.
2. **One job was lost while the worker stayed healthy.** Heartbeat fresh, depth 0,
   `last_pop` recent, no completion line for that type — and whatever the type's own
   claim had time to write, left in its claim state:

   | Type | What a lost job leaves behind |
   |---|---|
   | `ingest` | `websites.ingest_status = processing` until the 6 h stale window |
   | `digest` | a `digest_log` claim with `sent_at` NULL |
   | `topic_clusters` | a `topic_cluster_runs` row left `running` |
   | `retention`, `sitemap_scan`, `insights` | nothing at all |

   **No `worker.job.failed` line and a flat `ops:worker:job_failures` is the normal
   appearance of a lost job.** The absence of failures never means nothing was lost.
3. **A handler raised.** `worker.job.failed` with `job_type`, `job_id` and `attempt`,
   plus one increment of `ops:worker:job_failures` (the alert at
   `JOB_FAILURE_ALERT_COUNT`). The loop moves on and does not retry, so the message is
   gone; a failure that is deterministic reappears on the type's next tick — `digest`
   after `DIGEST_CHECK_SECONDS` and the next send hour, `topic_clusters` on its tick
   or after the 30 min stale window, `insights` on the next interval,
   `retention`/`sitemap_scan` daily, `ingest` at the 6 h stuck-ingest recovery — and
   nothing bounds how often.

A fourth case is neither lost nor failed in the alert's sense: a payload whose `type`
nothing handles gets one `worker.job.received` and one `worker.job.unknown` with the
same `job_id`, **no** `worker.job.failed`, and no counter movement. It is a log line
and nothing else.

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
"retention", "company_id": "<uuid>"}'` still works, and the seam accepts a payload
with no envelope (the id is minted at pop time, `attempt: 0`). It skips every
producer claim, so it can repeat work the claim exists to prevent, and nothing
distinguishes it from ordinary work afterwards. It is recorded here because it is
the only path left when the producer itself is broken — whether it stays available
to an operator is D9 §3's call, not this document's.

### 4. What `job_id` does and does not prove

It **does** prove:

- that one pop, one skip (`worker.job.unknown`) and one failure (`worker.job.failed`)
  are about the same delivery — the three lines that carry it;
- that a redelivery carried the same identity: `envelope()` preserves an existing
  `job_id` and `claim_of()` reports the `attempt` the payload arrived with;
- that a payload pushed without one — by an operator, by `redis-cli`, or by a
  producer that predates the seam — is still followable from its pop, because the id
  is minted there;
- which `request_id` the handler's own lines will carry, since the loop binds one per
  job.

It **does not** prove:

- that the job ran, finished or changed anything: `complete` is a no-op and no
  terminal record exists, so a crashed job leaves its id in exactly one line (the
  pop) and nowhere else;
- uniqueness or de-duplication: nothing enforces one id per unit of work, and two
  payloads that arrive without a `job_id` get two different ids — a duplicate push is
  indistinguishable from a new job, while the same id appearing twice is the only
  evidence of a redelivery;
- attempt semantics: `attempt` is whatever the payload said, and only a mechanism
  increments it. Under `NullDelivery` every delivered job is `attempt: 0`, so a
  non-zero attempt proves a producer set it, not that an earlier attempt was
  recorded;
- that a replay is safe: `attempt: 1` says nothing about what the first attempt left
  behind (a half-refreshed crawl, an email already at the mail server);
- age: the id is not a timestamp and a Redis list entry carries none, so `job_id`
  cannot say when the job was queued or how long it has waited — `ops:queue:last_pop`
  is the only age proxy and it is per queue, not per job;
- that the log holds the only copy, or that a copy survives: nothing durable stores
  the id, so log retention is the trace's retention;
- authority: nothing in the id says who asked for the run, or whether it was allowed.

### 5. Left blank for D9

| Question | Owner | Recorded here |
|---|---|---|
| Who may re-push a job — role, on-call, approval, self-service? | D9 §3 | **blank** |
| Where a replay is recorded — audit row, event, log? | D9 §3/§4 | **blank**; today a replay is indistinguishable from a first delivery, because a hand push or a producer tick produces the same `worker.job.received` line |
| Whether a replay may happen before the cause is found, and for which types | D9 §3 | **blank** |
| Whether the hand push stays available to an operator at all | D9 §3 | **blank** |

Until those are answered this is a description, not the procedure: V6-20 stays
unticked and gate V6-2G box 1 stays unsignable.

### 6. What this runbook does not decide

The guarantee per type, the mechanism (acknowledgement list or durable record), the
retry limit and backoff, dead-letter ownership, the replay authority and audit trail
above, and where a failure is surfaced — all of it is D9's, and the options are
the D9 brief in [`preflight-v6.md`](preflight-v6.md#appendix--d9-decision-brief).
