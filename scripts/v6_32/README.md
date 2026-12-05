# V6-32 — browser acceptance smoke

The browser journey V5-5G could only record as **blocked** (that gate is
headless). This directory makes it repeatable: a self-contained Playwright
package, and a runner that builds everything it needs against a database it
creates and drops itself.

```
scripts/v6_32/run_browser_smoke.py   the runner (one command, end to end)
scripts/v6_32/README.md               this file
tests/browser/                        the Playwright package (own package.json)
tests/test_v6_32_browser_smoke.py     the Python pins for the package's shape
```

## Run it

```bash
source .venv/bin/activate
uv run python scripts/v6_32/run_browser_smoke.py
```

That single command:

1. refuses any database name that does not start with `v6_browser_`
   (`scripts/db_guard.require_disposable`, **before** it connects to anything),
2. creates the throwaway PostgreSQL database `v6_browser_smoke` and migrates it
   to the single Alembic head,
3. starts the API on a free loopback port against that database,
4. builds the SPA with `VITE_BACKEND_URL` pointing at that API — the frontend
   bakes the backend origin in at build time (`frontend/src/utils/api.ts`) —
   and serves the built `frontend/dist` with `vite preview`, which provides the
   SPA history fallback the router needs,
5. runs the Playwright suite with `BASE_URL` and `API_URL` exported,
6. stops both servers and **drops the database**, whether the suite passed or
   failed.

Useful flags:

| flag | what it does |
|---|---|
| `--install-browser` | download Playwright's Chromium when it is missing |
| `--keep` | keep the throwaway database for debugging (drop it yourself after) |

The database name can be changed with `V6_32_DB`, and the PostgreSQL server
with `V6_32_DATABASE_URL` or `DATABASE_URL` (otherwise `.env` is read). The
name is still refused unless it starts with `v6_browser_`.

## What it needs

* **Node** (the repository's `.nvmrc` pins v24.19.0) and **npm**.
* **The browser package's dependencies**: `cd tests/browser && npm ci`.
* **Playwright's Chromium**: `cd tests/browser && npm run install-browser`
  (the runner does this for you with `--install-browser`; otherwise it stops
  with the exact command and exits 2 — a missing prerequisite is never
  reported as a test failure).
* **A local PostgreSQL** with the `vector` extension available (the same
  server the migrations need; the CI job uses `pgvector/pgvector:pg16`).
* The frontend's own dependencies (`cd frontend && npm ci`) — the runner
  installs them when they are missing.

## What it does **not** need

* **No LLM or embedding provider.** The runner starts the API with no
  credential and with the provider pointed at a closed loopback port, so a
  provider call fails fast and in a controlled way. The suite never asserts on
  a model answer: the chat path is checked for *answering* (a well-formed
  response or a controlled provider error), never for its content.
* **No SMTP.** Nothing sends mail.
* **No Stripe.** Billing stays off (`BILLING_ENABLED=false`).
* **No Redis.** The rate limiter's in-process `memory` backend is the default
  and is enough for a smoke run.
* **No public internet.** The browser aborts every request that does not go to
  the SPA origin or the API origin.

## The journeys

Every spec runs twice — a desktop viewport (1440x900) and a mobile one
(390x844) — so one command covers both sizes.

| spec | journey |
|---|---|
| `specs/public-shell.spec.ts` | `/` and `/pricing` render with the public nav and footer, and no console chrome |
| `specs/auth.spec.ts` | register a new company through the form and land signed in on `/app`; sign in again; an anonymous visitor is sent to `/login` and returned to the deep link `/app/websites` |
| `specs/chat-widget.spec.ts` | the hosted chat page `/chat/{website_id}` renders with the assistant's name; the embeddable widget boots and renders its bubble; the chat request path answers without a live provider; the widget shows a reply |
| `specs/console.spec.ts` | `/app/settings` renders for the signed-in admin; `/platform` is not operator functionality — an anonymous visitor is sent to `/login` and a tenant admin sees the console's "not enabled" state |
| `specs/keyboard.spec.ts` | the landing page's first tab stop is the skip link; the login form's focus order is email → password → submit |

### Track B's Stripe journey is **not** here

This suite covers the core journey only. It has no billing, no Checkout, no
Billing Portal and no webhook, and it holds no Stripe credential — billing
stays off (`BILLING_ENABLED=false`), and the pricing page is asserted only in
the state the server publishes (an empty catalog shows the "being finalised"
notice; no price is ever invented).

The commercial journey belongs to its own gated run: `scripts/gate_v5_5g`
drives it against a local Stripe fixture, and Track B's live rehearsal is
gate **V6-6G**. Both need merchant credentials this suite must never have, so
adding a Stripe path here would blur the boundary D10 draws between the
provider-free checks and the commercial ones.

### Two deliberate choices

* **Per-visitor rate-limit buckets.** The registration and sign-in endpoints
  are limited per client IP (3 registrations an hour, 10 sign-ins a minute),
  and a browser suite creates more accounts than that. The API resolves the
  client address proxy-aware, so the suite gives every simulated visitor its
  own address. The limiter itself is covered by `tests/test_ratelimit.py`.
* **The embed fixture is served from the API's origin.** A page on a second
  loopback origin would have its cross-origin script load blocked by Chrome's
  Private Network Access — a browser policy about private address spaces, not
  about the widget. On one origin the widget boots exactly as it does on the
  hosted page; the widget's origin rules are covered on the server side by
  `tests/test_embed_origin.py`.

## Reading the output

The runner prints every URL it used, so a failure can be reproduced by hand:

```
>> API:  http://127.0.0.1:41235
>> SPA:  http://127.0.0.1:41236
>> database: postgresql+psycopg2://postgres:***@127.0.0.1:5432/v6_browser_smoke
```

Then the Playwright list reporter prints one line per spec, per viewport, and
a summary:

```
  28 passed (9.6s)
>> PASS: the browser acceptance smoke suite
```

* **Exit 0** — every spec passed.
* **Exit 1** — a spec failed, or a step (build, migration, server start)
  failed. The database is still dropped.
* **Exit 2** — the database name was refused, or a prerequisite is missing
  (Node, npm, Chromium). Nothing was run, so this is **not** a pass.

`BROWSER_DIAGNOSTICS=1` additionally prints the browser's console errors and
every 4xx/5xx response, which is useful when a spec fails. The suite expects
four of them, and none is a defect:

| response | why |
|---|---|
| `404 GET /api/platform/session` | the operator console is off, which is what the role-separation spec asserts |
| `404 GET /api/contacts/{session}` | the widget asks whether it has a saved contact; a first visit has none, so it shows the contact form |
| `405 HEAD /widget.js` | the browser's metadata probe of the script; the `GET` that follows is a 200 and the widget boots |
| `500 POST /api/chat` | the provider-free failure the chat spec allows |

The API's and the preview server's own logs are in
`tests/browser/run-logs/`. A failed run leaves a Playwright trace and a
screenshot per failing spec in `tests/browser/test-results/`.

## Running the suite against an existing deployment

The package takes both URLs from the environment, so the suite can also be
pointed at a staging host:

```bash
cd tests/browser
BASE_URL=https://staging.example.com \
API_URL=https://api.staging.example.com \
npx playwright test
```

That mode creates its accounts in the deployment's database, so it is only
appropriate for an isolated fixture.

## In CI

D10 records that the browser runs **on the same runner** as the other checks
(weekly and before a release), with no hosted browser service and no
production, Stripe, SMTP or provider secret. A job that matches that:

```yaml
  browser:
    runs-on: ubuntu-latest
    permissions:
      contents: read
    services:
      postgres:
        image: pgvector/pgvector:pg16
        env:
          POSTGRES_PASSWORD: postgres
        ports: ["5432:5432"]
        options: >-
          --health-cmd pg_isready --health-interval 10s
          --health-timeout 5s --health-retries 5
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v5
        with: { version: "0.11.13" }
      - uses: actions/setup-node@v4
        with: { node-version-file: ".nvmrc" }
      - run: uv sync --locked
      - run: npm ci
        working-directory: frontend
      - run: npm ci
        working-directory: tests/browser
      - run: npx playwright install --with-deps chromium
        working-directory: tests/browser
      - name: Browser acceptance smoke
        env:
          DATABASE_URL: postgresql+psycopg2://postgres:postgres@127.0.0.1:5432/postgres
        run: uv run python scripts/v6_32/run_browser_smoke.py
```
