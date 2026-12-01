# V6-20 seven-scenario matrix

The evidence V6-20 and gate V6-2G box 1 need is one observation per scenario per
job type, on disposable infrastructure (`docs/preflight-v6.md` §6). This
directory produces those observations and records **what each one caught**. It
does not close R5 or V6-20: the record shows where the mechanism holds and where
a type's own handler still decides the outcome.

## Run it

```bash
bash scripts/v6_20_matrix/run.sh                       # every type, in order
bash scripts/v6_20_matrix/run.sh --type retention      # one type at a time
bash scripts/v6_20_matrix/run.sh --type ingest --scenario 3
```

`run.sh` starts its own `redis:6.2` container on a random loopback port, points
the matrix at it, and removes it afterwards. PostgreSQL is a database the matrix
creates, migrates to head and drops on `MATRIX_PG` (default
`postgresql://postgres:postgres@127.0.0.1:5432`); the server is never stopped.
`MATRIX_DB` must start with `v6_gate_2g`, because the runner drops databases.

Each run prints a Markdown record (per type: verdict table, then one
collapsible block of evidence per scenario) and writes the same data as JSON to
`/tmp/v6_20_matrix_logs-<timestamp>/results.json`. Worker logs are in the same
directory.

## The seven scenarios

| # | Scenario | Window opened by |
|---|---|---|
| 1 | Crash before the handler's first commit | `LOCK TABLE <first table>` so the handler is inside the job but committed nothing, then `kill -9` |
| 2 | Crash during the handler | poll the type's own partial state (committed batches, documents, pages, claim rows), then `kill -9` |
| 3 | Crash after the external effect, before acknowledgement | poll the stub's counter, then `kill -9` |
| 4 | Crash after the commit, before the acknowledgement | run to `done`, re-deliver the same payload (a `done` row is history, not a blocker) |
| 5 | Transient provider/database failure | provider stub `fail_once`, a failing sitemap path, or a closed SMTP port |
| 6 | Poison job | a malformed id in the payload, so the handler raises deterministically |
| 7 | Duplicate delivery | the same producer payload twice, plus the same raw message pushed twice |

## What is real, and what is stubbed

Real: the `job_queue` row and its SQL, `SqlDelivery` claiming, the lease and the
reaper, the retry profiles, the terminal `dead` state, the suppression rule, the
ops snapshot, the real handlers, and a real `site_gpt.app.worker` process that
is killed with `kill -9`.

Stubbed, and named in every evidence line that depends on it:

- **Providers** — an OpenAI-compatible endpoint reached through
  `OPENAI_API_BASE_URL`; no application module is patched. Modes are `ok`,
  `fail` and `fail_once`.
- **SMTP** — a local sink that accepts and counts mail, reached through
  `MAIL_SERVER`/`MAIL_PORT`.
- **The site** — a local page server with two pages and a sitemap. The worker's
  SSRF guard is told to allow loopback in the worker subprocess only
  (`crawler.assert_fetchable_url`), because a public site is not reachable from
  this checkout.
- **Time** — a 30-minute lease or a 6-hour stale window is not sat through: the
  harness backdates the column, calls the real `job_queue.reap_expired`, and
  says so.

## Verdicts

- **PASS** — the scenario's pass condition was observed.
- **CAUGHT** — the run showed the condition does *not* hold for this type. This
  is the useful result: it names the handler-side window (a duplicate send, a
  swallowed dependency failure, no claim check on a redelivery).
- **INCONCLUSIVE** — the harness could not land the kill in the window (the
  handler finished first).
- **N/A** — the type has no such path (for example, `retention` sends nothing,
  so there is no external effect to duplicate).

A `CAUGHT` row is evidence for R5, not a reason to change a handler inside this
verification step. Any fix belongs to its own task with its own tests.
