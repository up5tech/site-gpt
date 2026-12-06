---
title: "Object-storage adapter: the store, the keys, and the rehearsal's bucket"
author: Jacky
date: 2026-12-06
branch: feat/v6
id: l-c7c8f756
scope: repo
status: active
src: agent
touches:
  - src/site_gpt/app/api/upload.py
  - src/site_gpt/app/services/retention.py
  - src/site_gpt/app/worker.py
  - deploy/docker-compose.yml
  - src/site_gpt/app/core/config.py
---

The uploaded bytes now live behind one adapter (src/site_gpt/app/services/storage.py) instead of a directory the API and the worker happened to share.

Three choices are worth remembering because the code does not explain them:

- The backend is chosen at boot, not per request (STORAGE_BACKEND=s3|local), and the production profile refuses the local one unless ALLOW_LOCAL_UPLOAD_STORAGE=true says the deployment stands in for the bucket. One host's disk is not shared between API replicas and is not what D2 approved, so a deployment that silently fell back to it would lose uploads on a redeploy. The setting names the exemption explicitly instead of hiding it in a code path.
- The keys stay the flat uuid names attachments.file_url has always held, so no migration was written and no row changed shape. A per-tenant prefix would have looked tidier but would have needed both a migration and a re-key of every existing upload, and tenant scoping already lives in the row and in a key nobody can guess.
- boto3 is imported lazily inside the client factory, so importing the application still works without it. That is the same discipline the optional parsers (pypdf, python-docx) follow, and it keeps a slim environment importable.

For the rehearsal's object store, this host's Docker registry refuses the MinIO images (pull access denied for minio/minio, quay.io/minio/minio and bitnami/minio) while rustfs/rustfs, adobe/s3mock and localstack/localstack are reachable - that was probed, not assumed. The rehearsal therefore stands up rustfs/rustfs, which speaks the S3 API, creates the bucket with the application's own client (python -m site_gpt.app.cli.init_bucket) and keeps the upload volume out of both compose files.
