"""Where uploaded bytes live (V6-40, D2).

One interface, two backends, one choice made at boot.

Until this module existed, `api/upload.py` wrote into `uploads/` under the
working directory and `services/retention.py` unlinked from the same place.
That is one host's disk: it is not shared between API replicas, it is not
replicated, and it is not what D2 approved. Object storage is the approved
target for uploaded bytes, so the application now addresses a *store* instead
of a directory, and the store is chosen once, at boot, by `STORAGE_BACKEND`:

* ``local`` — the bytes stay on this host, in `uploads/`. The development
  default and the rehearsal's stand-in for the bucket.
* ``s3`` — the bytes go to an S3-compatible endpoint (AWS S3, MinIO, rustFS,
  or any other implementation of the same API), addressed by key.

Both deploy units (the API and the worker) resolve the same store from the
same environment, so a write by one is a read by the other.

Three rules this module keeps:

* **The key is untrusted input.** It comes out of the database
  (`attachments.file_url`) or out of a request, so a key that would escape the
  store — an absolute path, a `..` segment, an empty name — is *refused*,
  never repaired. Repairing it would write somewhere the row does not point
  at, which is the failure the retention purge's traversal guard exists to
  prevent.
* **The key shape does not change.** `attachments.file_url` stays the flat,
  uuid-named object key it has always been (`<uuid4 hex><ext>`), so no
  migration is needed and every existing row keeps pointing at its bytes. In
  the local backend the key is the file name under `uploads/`; in the S3
  backend it is the object key under the configured prefix. Tenant scoping
  stays where it has always been — the attachment row, the company it belongs
  to, and a key that is a uuid and therefore unguessable — so the store holds
  no tenant-shaped keys and no key has to be rewritten.
* **A parser needs a path.** `services/parse.py` reads PDF/DOCX/PPTX from the
  filesystem, so `materialized()` hands the caller a real path: the file
  itself for the local backend, a temporary copy for the S3 backend, removed
  when the block ends.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, ContextManager, Iterator, Protocol

from site_gpt.app.core import config
from site_gpt.app.core.logging import log_event

# Where the local backend writes. Relative to the working directory, exactly
# where the bytes have always been — the same directory the API and the worker
# share as a volume in the rehearsal.
UPLOAD_ROOT = "uploads"

# The prefix every object is written under inside the bucket, so one bucket
# can hold the application's objects without colliding with anything else in
# it.
DEFAULT_KEY_PREFIX = "uploads"

# The accepted spellings of the backend name. `object-storage` and `minio` are
# aliases: the endpoint is S3-compatible either way.
LOCAL_BACKENDS = frozenset({"", "local", "file", "filesystem", "disk"})
S3_BACKENDS = frozenset({"s3", "object", "object-storage", "minio"})


class StorageError(RuntimeError):
    """The configured backend could not do what was asked."""


class UnsafeStorageKey(StorageError):
    """A key that would escape the store. Refused, never repaired."""


@dataclass(frozen=True)
class StoredObject:
    """What a write put down."""

    key: str
    size: int
    content_type: str | None = None
    etag: str | None = None


def safe_key(key: str) -> str:
    """The normalized key, or a refusal.

    A key is untrusted input, so the check is a refusal rather than a repair:
    silently rewriting `../secrets.txt` into `secrets.txt` would delete a file
    the caller never named. The normalized form drops empty and `.` segments,
    so `a//b` and `a/./b` are the same key and mean the same object.
    """
    if not isinstance(key, str) or not key.strip():
        raise UnsafeStorageKey("empty storage key refused")
    if key.startswith(("/", "\\")):
        raise UnsafeStorageKey(f"absolute storage key refused: {key!r}")
    parts = [
        part
        for part in key.replace("\\", "/").split("/")
        if part not in ("", ".")
    ]
    if any(part == ".." for part in parts):
        raise UnsafeStorageKey(f"storage key escapes the store: {key!r}")
    if not parts:
        raise UnsafeStorageKey("empty storage key refused")
    return "/".join(parts)


def _missing_object(exc: Exception) -> bool:
    """Whether an S3 error means "this object is not there"."""
    response = getattr(exc, "response", None) or {}
    error = response.get("Error") or {}
    code = str(error.get("Code") or "")
    status = str((response.get("ResponseMetadata") or {}).get("HTTPStatusCode") or "")
    return code in {"NoSuchKey", "NoSuchBucket", "404", "NotFound"} or status == "404"


class StorageBackend(Protocol):
    """What the application needs from a store of uploaded bytes."""

    name: str

    def save_file(
        self, key: str, source_path: str, *, content_type: str | None = None
    ) -> StoredObject: ...

    def save_bytes(
        self, key: str, data: bytes, *, content_type: str | None = None
    ) -> StoredObject: ...

    def delete(self, key: str) -> bool: ...

    def exists(self, key: str) -> bool: ...

    def display_path(self, key: str) -> str: ...

    def materialized(self, key: str) -> ContextManager[str]: ...


class LocalStorage:
    """The bytes on this host's disk, under `root`."""

    name = "local"

    def __init__(self, root: str = UPLOAD_ROOT):
        self.root = root

    def _path(self, key: str) -> str:
        """The file path for a key, after the traversal check."""
        safe = safe_key(key)
        root = os.path.normpath(self.root)
        path = os.path.normpath(os.path.join(root, safe))
        prefix = root if root.endswith(os.sep) else root + os.sep
        if not path.startswith(prefix):
            raise UnsafeStorageKey(f"storage key escapes {root!r}: {key!r}")
        return path

    def save_file(
        self, key: str, source_path: str, *, content_type: str | None = None
    ) -> StoredObject:
        dest = self._path(key)
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        try:
            os.replace(source_path, dest)
        except OSError:
            # A source on another filesystem (a temporary directory on another
            # mount) cannot be renamed into place: copy it and unlink it.
            shutil.move(source_path, dest)
        return StoredObject(
            key=safe_key(key),
            size=os.path.getsize(dest),
            content_type=content_type,
        )

    def save_bytes(
        self, key: str, data: bytes, *, content_type: str | None = None
    ) -> StoredObject:
        dest = self._path(key)
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        with open(dest, "wb") as handle:
            handle.write(data)
        return StoredObject(
            key=safe_key(key), size=len(data), content_type=content_type
        )

    def delete(self, key: str) -> bool:
        """Remove the bytes. A missing file is not a failure."""
        path = self._path(key)
        try:
            os.remove(path)
        except FileNotFoundError:
            return False
        return True

    def exists(self, key: str) -> bool:
        return os.path.exists(self._path(key))

    def display_path(self, key: str) -> str:
        """The path as the logs name it — relative, like the old `uploads/<key>`."""
        return os.path.join(self.root, safe_key(key))

    @contextmanager
    def materialized(self, key: str) -> Iterator[str]:
        """The bytes, at a path a parser can open. No copy: it is already there."""
        yield self._path(key)


class S3Storage:
    """The bytes in an S3-compatible bucket."""

    name = "s3"

    def __init__(
        self,
        *,
        bucket: str,
        prefix: str = DEFAULT_KEY_PREFIX,
        region: str | None = None,
        endpoint_url: str | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
        client: Any | None = None,
    ):
        self.bucket = bucket
        self.prefix = (prefix or "").strip("/")
        self.region = region or None
        self.endpoint_url = endpoint_url or None
        self.access_key = access_key or None
        self.secret_key = secret_key or None
        self._client = client

    @property
    def client(self) -> Any:
        """The boto3 client, built on first use.

        `boto3` is imported here, not at module level, so importing the
        application never depends on it — the same discipline the optional
        parsers follow. A deployment that selects this backend without the
        package installed gets one clear error instead of an ImportError at
        startup.
        """
        if self._client is None:
            self._client = self._build_client()
        return self._client

    def _build_client(self) -> Any:
        try:
            import boto3
        except ImportError as exc:  # pragma: no cover - depends on the install
            raise StorageError(
                "STORAGE_BACKEND=s3 needs the boto3 package, which is not "
                "installed in this environment."
            ) from exc
        kwargs: dict[str, Any] = {}
        if self.region:
            kwargs["region_name"] = self.region
        if self.endpoint_url:
            kwargs["endpoint_url"] = self.endpoint_url
        if self.access_key and self.secret_key:
            kwargs["aws_access_key_id"] = self.access_key
            kwargs["aws_secret_access_key"] = self.secret_key
        return boto3.client("s3", **kwargs)

    def object_key(self, key: str) -> str:
        """The key inside the bucket, under the configured prefix."""
        safe = safe_key(key)
        return f"{self.prefix}/{safe}" if self.prefix else safe

    def save_file(
        self, key: str, source_path: str, *, content_type: str | None = None
    ) -> StoredObject:
        extra = {"ContentType": content_type} if content_type else None
        try:
            self.client.upload_file(
                source_path, self.bucket, self.object_key(key), ExtraArgs=extra
            )
        except Exception as exc:
            raise StorageError(f"could not write {key!r} to the bucket") from exc
        return StoredObject(
            key=safe_key(key),
            size=os.path.getsize(source_path),
            content_type=content_type,
        )

    def save_bytes(
        self, key: str, data: bytes, *, content_type: str | None = None
    ) -> StoredObject:
        kwargs: dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": self.object_key(key),
            "Body": data,
        }
        if content_type:
            kwargs["ContentType"] = content_type
        try:
            self.client.put_object(**kwargs)
        except Exception as exc:
            raise StorageError(f"could not write {key!r} to the bucket") from exc
        return StoredObject(
            key=safe_key(key), size=len(data), content_type=content_type
        )

    def delete(self, key: str) -> bool:
        """Remove the object. Deleting a missing object is not a failure."""
        try:
            self.client.delete_object(
                Bucket=self.bucket, Key=self.object_key(key)
            )
        except Exception as exc:
            if _missing_object(exc):
                return False
            raise StorageError(f"could not delete {key!r} from the bucket") from exc
        return True

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(
                Bucket=self.bucket, Key=self.object_key(key)
            )
        except Exception as exc:
            if _missing_object(exc):
                return False
            raise StorageError(f"could not stat {key!r} in the bucket") from exc
        return True

    def display_path(self, key: str) -> str:
        return f"s3://{self.bucket}/{self.object_key(key)}"

    @contextmanager
    def materialized(self, key: str) -> Iterator[str]:
        """A temporary local copy of the object, removed when the block ends."""
        full = self.object_key(key)
        with tempfile.TemporaryDirectory(prefix="site-gpt-storage-") as tmp:
            dest = os.path.join(tmp, os.path.basename(full))
            try:
                self.client.download_file(self.bucket, full, dest)
            except Exception as exc:
                raise StorageError(f"could not read {key!r} from the bucket") from exc
            yield dest


# The S3 client is expensive to build (it resolves credentials and parses
# service models), so one is kept per configuration. The local backend is
# cheap enough to build on every call.
_S3_INSTANCES: dict[tuple[Any, ...], S3Storage] = {}


def reset_storage_cache() -> None:
    """Forget the cached bucket clients. Used by the tests."""
    _S3_INSTANCES.clear()


def get_storage(local_root: str | None = None) -> StorageBackend:
    """The configured backend.

    `local_root` overrides the local directory. It exists because the
    retention purge names the directory it deletes from — the same place the
    bytes were written — and the two must not drift apart.
    """
    backend = str(getattr(config, "STORAGE_BACKEND", "local") or "local").strip().lower()
    if backend in LOCAL_BACKENDS:
        return LocalStorage(root=local_root or UPLOAD_ROOT)
    if backend in S3_BACKENDS:
        bucket = str(getattr(config, "OBJECT_STORAGE_BUCKET", "") or "")
        endpoint = str(getattr(config, "OBJECT_STORAGE_ENDPOINT", "") or "")
        region = str(getattr(config, "OBJECT_STORAGE_REGION", "") or "")
        prefix = str(
            getattr(config, "OBJECT_STORAGE_PREFIX", DEFAULT_KEY_PREFIX) or ""
        )
        access_key = str(getattr(config, "OBJECT_STORAGE_ACCESS_KEY", "") or "")
        secret_key = str(getattr(config, "OBJECT_STORAGE_SECRET_KEY", "") or "")
        cache_key = (bucket, endpoint, region, prefix, access_key, secret_key)
        cached = _S3_INSTANCES.get(cache_key)
        if cached is None:
            cached = S3Storage(
                bucket=bucket,
                prefix=prefix,
                region=region or None,
                endpoint_url=endpoint or None,
                access_key=access_key or None,
                secret_key=secret_key or None,
            )
            _S3_INSTANCES[cache_key] = cached
        return cached
    raise StorageError(f"unknown STORAGE_BACKEND {backend!r}")


def storage_summary() -> dict[str, Any]:
    """A short, secret-free description of the configured store.

    The endpoint and the bucket name are deployment facts, not secrets, and
    they are what an operator needs to see; the credentials never appear.
    """
    backend = str(getattr(config, "STORAGE_BACKEND", "local") or "local").strip().lower()
    if backend in S3_BACKENDS:
        return {
            "backend": "s3",
            "bucket": str(getattr(config, "OBJECT_STORAGE_BUCKET", "") or ""),
            "prefix": str(
                getattr(config, "OBJECT_STORAGE_PREFIX", DEFAULT_KEY_PREFIX) or ""
            ),
            "endpoint": str(getattr(config, "OBJECT_STORAGE_ENDPOINT", "") or ""),
        }
    return {
        "backend": "local",
        "root": UPLOAD_ROOT,
    }


def log_storage_configuration() -> None:
    """Write one boot-time line naming the store. No credentials, no keys."""
    summary = storage_summary()
    log_event("storage.configured", backend=summary.get("backend"), **{
        key: value
        for key, value in summary.items()
        if key != "backend"
    })
