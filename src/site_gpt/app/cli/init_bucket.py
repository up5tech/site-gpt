"""Create the upload bucket if it does not exist (V6-40).

The managed deployment creates its bucket through the provider's console or
API; the rehearsal (deploy/docker-compose.yml) has no provider console, so the
bucket is created here by a one-shot service that runs the same client the
application uses.

It is idempotent: an existing bucket is left alone, so a redeploy is a no-op.

Usage (inside the deployment, with the profile loaded):

    python -m site_gpt.app.cli.init_bucket

The exit code is 0 when the bucket exists afterwards and 1 when it does not,
so a compose `service_completed_successfully` dependency fails loudly instead
of letting the application start against a missing bucket.
"""

import logging
import os
import sys

from site_gpt.app.core.logging import log_event


def _client():
    """The S3 client the application itself would use for this profile."""
    import boto3

    endpoint = os.environ.get("OBJECT_STORAGE_ENDPOINT", "").strip()
    region = os.environ.get("OBJECT_STORAGE_REGION", "").strip()
    access_key = os.environ.get("OBJECT_STORAGE_ACCESS_KEY", "").strip()
    secret_key = os.environ.get("OBJECT_STORAGE_SECRET_KEY", "").strip()
    kwargs = {"region_name": region or None}
    if endpoint:
        kwargs["endpoint_url"] = endpoint
    if access_key and secret_key:
        kwargs["aws_access_key_id"] = access_key
        kwargs["aws_secret_access_key"] = secret_key
    return boto3.client("s3", **kwargs)


def _missing(exc: Exception) -> bool:
    response = getattr(exc, "response", None) or {}
    code = str((response.get("Error") or {}).get("Code") or "")
    status = str((response.get("ResponseMetadata") or {}).get("HTTPStatusCode") or "")
    return code in {"404", "NoSuchBucket", "NotFound"} or status == "404"


def main() -> int:
    bucket = os.environ.get("OBJECT_STORAGE_BUCKET", "").strip()
    if not bucket:
        log_event(
            "storage.bucket_init_failed",
            level=logging.ERROR,
            reason="OBJECT_STORAGE_BUCKET is not set",
        )
        print("OBJECT_STORAGE_BUCKET is not set", file=sys.stderr)
        return 1

    client = _client()
    try:
        client.head_bucket(Bucket=bucket)
    except Exception as exc:
        if not _missing(exc):
            log_event(
                "storage.bucket_init_failed",
                level=logging.ERROR,
                bucket=bucket,
                error_type=type(exc).__name__,
            )
            print(f"could not reach the bucket {bucket}: {exc}", file=sys.stderr)
            return 1
        try:
            client.create_bucket(Bucket=bucket)
        except Exception as exc:
            log_event(
                "storage.bucket_init_failed",
                level=logging.ERROR,
                bucket=bucket,
                error_type=type(exc).__name__,
            )
            print(f"could not create the bucket {bucket}: {exc}", file=sys.stderr)
            return 1
        log_event("storage.bucket_created", bucket=bucket)
        print(f"bucket {bucket} created")
        return 0

    log_event("storage.bucket_present", bucket=bucket)
    print(f"bucket {bucket} already exists")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
