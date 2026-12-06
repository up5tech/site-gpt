# `deploy/` — the V6 deployment configuration (V6-40)

The full runbook is **[`docs/deployment-v6.md`](../docs/deployment-v6.md)**. This
file only says what is here and which file belongs to which environment.

| Path | What it is |
|---|---|
| `Dockerfile` | One immutable image for both deploy units (API and worker) from the same commit. Python 3.13.13 (`.python-version`), `uv sync --locked` from the committed `uv.lock`, a non-root user, a `/health/live` health check. |
| `docker-compose.yml` | The **staging / local rehearsal** environment: PostgreSQL + pgvector, Redis, an S3-compatible **object store**, the API, the worker and an ingress, all on one host. Plain HTTP. |
| `docker-compose.production.yml` | The **production** environment: the same image by digest, no local database, Redis or object store (the managed ones instead), and an ingress that terminates TLS. |
| `nginx/ingress.conf` | The rehearsal ingress: forwards `Host`/`X-Forwarded-For`/`X-Forwarded-Proto`, keeps response buffering off for the three streaming routes, and caps the body at 20 MB. |
| `nginx/ingress.production.conf` | The production ingress: the same routing with TLS termination. The SPA is a CDN there, so it serves no static files. |
| `nginx/proxy-headers.inc` | The forwarded headers both ingresses include. |
| `env/staging.env.example`, `env/production.env.example` | The two profiles, with **placeholders only**. Copy one to `env/<name>.env`, fill it from the secret store, and never commit the copy. |

## The split

The staging and production configurations are separate files on purpose. One
configuration that "works in both" hides the difference between a rehearsal and
a deployment — the managed database, the digest-pinned artifact, TLS and the
real origins are not flags.

Both profiles run `APP_ENV=production`, so the API fails closed on an unsafe
setting in staging exactly as it does in production (V6-10, D4).

Both profiles also send the uploaded bytes to **object storage** through the
storage adapter (`src/site_gpt/app/services/storage.py`) — the rehearsal to its
local S3-compatible service, production to the managed bucket. There is no
upload volume in either file: a volume is one host's disk, which is not shared
between the API and the worker and is not what D2 approved.

## Quick start (staging rehearsal)

```bash
cp deploy/env/staging.env.example deploy/env/staging.env   # then fill it in
cd frontend && npm run build && cd ..                        # the SPA
docker compose -f deploy/docker-compose.yml up -d --build
docker compose -f deploy/docker-compose.yml run --rm api alembic upgrade head
curl -i http://localhost:8080/health/ready
```

The rehearsal's bucket is created by a one-shot service
(`python -m site_gpt.app.cli.init_bucket`) before the API starts, so the
profile's bucket name is all the operator has to supply.

## Never commit

`deploy/env/*.env` holds secret material and is excluded by
`deploy/env/.gitignore`. The committed examples carry placeholders only, and
`tests/test_v6_40_deployment.py` fails if a credential-shaped value ever
appears in one.

## One file outside `deploy/` is needed before the first build

The build context is the repository root, so a **root** `.dockerignore` is
required: without it the local `.env`, the virtualenv and `node_modules` are
handed to the Docker daemon on every build. A `.dockerignore` next to this
Dockerfile does not do it — that was measured on Docker 29.x / BuildKit, where
the context still carried `.env`. The exact file content is in
[`docs/deployment-v6.md`](../docs/deployment-v6.md) §4.
