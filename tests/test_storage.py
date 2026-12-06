"""V6-40: the object-storage adapter — the store the uploaded bytes live in.

Where this runs: the plain `unittest` suite
(`uv run python -m unittest discover -s tests`). It needs **no bucket, no
network and no database** — the bucket backend is driven against a fake client
that records the calls the adapter makes, so the contract (the key that is
written, the prefix, the temporary copy a parser reads) is pinned without a
provider.

What is pinned, and why:

* **the key is untrusted input.** A key that would escape the store — an
  absolute path, a `..` segment, an empty name — is refused, never repaired.
  The retention purge's traversal guard used to live in one function; it now
  lives in the store, so every backend inherits it.
* **the local backend keeps the old layout.** The bytes land in
  `uploads/<key>`, exactly where they have always been, so an existing
  deployment that has not selected a bucket keeps working unchanged.
* **the bucket backend writes under the configured prefix** and hands a
  parser a temporary copy that is removed when the block ends.
* **the factory is the only place the backend is chosen**, and it refuses a
  name it does not know instead of silently falling back to the local disk.
* **the production validator names the settings** a refused store needs, and
  never their values.
* **the upload route, the retention purge and the worker all go through the
  store**, so a deployment that selects a bucket needs no code change.
"""

import asyncio
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from site_gpt.app import models, worker
from site_gpt.app.api import upload as upload_api
from site_gpt.app.core import config
from site_gpt.app.db.base import Base
from site_gpt.app.db.session import get_db
from site_gpt.app.services import retention, storage
from site_gpt.app.services.storage import (
    LocalStorage,
    S3Storage,
    StorageError,
    UnsafeStorageKey,
    safe_key,
)


class FakeClientError(Exception):
    """The shape of a botocore ClientError, which is what the adapter reads."""

    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeS3Client:
    """The slice of the boto3 S3 client the adapter uses."""

    def __init__(self):
        self.objects: dict[tuple[str, str], bytes] = {}
        self.calls: list[tuple] = []

    def put_object(self, *, Bucket, Key, Body, ContentType=None):
        self.calls.append(("put_object", Bucket, Key))
        self.objects[(Bucket, Key)] = Body
        return {"ETag": '"fake-etag"'}

    def upload_file(self, filename, bucket, key, ExtraArgs=None):
        self.calls.append(("upload_file", bucket, key))
        with open(filename, "rb") as handle:
            self.objects[(bucket, key)] = handle.read()
        return None

    def delete_object(self, *, Bucket, Key):
        self.calls.append(("delete_object", Bucket, Key))
        self.objects.pop((Bucket, Key), None)
        return None

    def head_object(self, *, Bucket, Key):
        self.calls.append(("head_object", Bucket, Key))
        if (Bucket, Key) not in self.objects:
            raise FakeClientError("NoSuchKey")
        return {"ContentLength": len(self.objects[(Bucket, Key)])}

    def download_file(self, bucket, key, path):
        self.calls.append(("download_file", bucket, key))
        with open(path, "wb") as handle:
            handle.write(self.objects[(bucket, key)])


class FakeStore:
    """An in-memory store, so the wiring can be tested without a provider.

    It validates the key the way the real backends do, because that refusal
    is part of the contract the purge relies on.
    """

    name = "fake"

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.deleted: list[str] = []

    def save_file(self, key, source_path, *, content_type=None):
        with open(source_path, "rb") as handle:
            data = handle.read()
        return self.save_bytes(key, data, content_type=content_type)

    def save_bytes(self, key, data, *, content_type=None):
        self.objects[safe_key(key)] = data
        return storage.StoredObject(
            key=key, size=len(data), content_type=content_type
        )

    def delete(self, key):
        safe_key(key)
        self.deleted.append(key)
        return self.objects.pop(key, None) is not None

    def exists(self, key):
        safe_key(key)
        return key in self.objects

    def display_path(self, key):
        return f"fake://{safe_key(key)}"

    def materialized(self, key):
        store = self

        class _Block:
            def __enter__(self):
                self.directory = tempfile.TemporaryDirectory()
                self.path = os.path.join(
                    self.directory.name, os.path.basename(key)
                )
                with open(self.path, "wb") as handle:
                    handle.write(store.objects[key])
                return self.path

            def __exit__(self, *exc_info):
                self.directory.cleanup()
                return False

        return _Block()


class SafeKeyTests(unittest.TestCase):
    """A key is untrusted input, so it is refused rather than repaired."""

    def test_a_key_that_would_escape_the_store_is_refused(self):
        for key in (
            "../secrets.txt",
            "../../etc/passwd",
            "nested/../../escape.txt",
            "/etc/passwd",
            "\\windows\\system32",
            "",
            "   ",
            ".",
            "..",
        ):
            with self.subTest(key=key):
                with self.assertRaises(UnsafeStorageKey):
                    safe_key(key)

    def test_a_normal_key_is_kept(self):
        self.assertEqual(safe_key("abc123.pdf"), "abc123.pdf")
        self.assertEqual(safe_key("nested/abc123.md"), "nested/abc123.md")

    def test_redundant_separators_are_normalized(self):
        # The same key must mean the same object however it is written.
        self.assertEqual(safe_key("a//b"), "a/b")
        self.assertEqual(safe_key("a/./b"), "a/b")


class LocalStorageTests(unittest.TestCase):
    """The bytes on this host's disk — the layout the repository always had."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = LocalStorage(root=self.tmp.name)

    def test_bytes_are_written_under_the_root(self):
        stored = self.store.save_bytes("abc123.txt", b"hello")

        self.assertEqual(stored.size, 5)
        path = os.path.join(self.tmp.name, "abc123.txt")
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), b"hello")

    def test_a_file_is_moved_into_the_store(self):
        source = os.path.join(self.tmp.name, "source.bin")
        with open(source, "wb") as handle:
            handle.write(b"payload")

        stored = self.store.save_file("abc123.bin", source)

        self.assertEqual(stored.size, 7)
        self.assertFalse(os.path.exists(source), "the source was not consumed")
        with open(os.path.join(self.tmp.name, "abc123.bin"), "rb") as handle:
            self.assertEqual(handle.read(), b"payload")

    def test_a_nested_key_creates_its_directory(self):
        self.store.save_bytes("nested/abc123.md", b"# title")

        self.assertTrue(
            os.path.exists(os.path.join(self.tmp.name, "nested", "abc123.md"))
        )

    def test_a_missing_object_is_not_a_failure(self):
        self.assertFalse(self.store.delete("gone.txt"))
        self.assertFalse(self.store.exists("gone.txt"))

    def test_an_object_is_deleted(self):
        self.store.save_bytes("abc123.txt", b"hello")

        self.assertTrue(self.store.delete("abc123.txt"))
        self.assertFalse(self.store.exists("abc123.txt"))

    def test_a_key_that_escapes_the_root_is_refused(self):
        with self.assertRaises(UnsafeStorageKey):
            self.store.save_bytes("../escape.txt", b"nope")
        with self.assertRaises(UnsafeStorageKey):
            self.store.delete("../escape.txt")

    def test_the_displayed_path_is_the_historical_one(self):
        # The logs name the path the way the repository always did.
        self.assertEqual(
            LocalStorage(root="uploads").display_path("abc123.pdf"),
            os.path.join("uploads", "abc123.pdf"),
        )

    def test_materialized_hands_over_the_real_file(self):
        self.store.save_bytes("abc123.txt", b"hello")

        with self.store.materialized("abc123.txt") as path:
            self.assertTrue(os.path.exists(path))
            with open(path, "rb") as handle:
                self.assertEqual(handle.read(), b"hello")


class S3StorageTests(unittest.TestCase):
    """The bucket backend, driven against a fake client."""

    def setUp(self):
        self.client = FakeS3Client()
        self.store = S3Storage(
            bucket="site-gpt",
            prefix="uploads",
            client=self.client,
        )

    def test_bytes_are_written_under_the_prefix(self):
        stored = self.store.save_bytes("abc123.txt", b"hello", content_type="text/plain")

        self.assertEqual(stored.size, 5)
        self.assertEqual(
            self.client.objects[("site-gpt", "uploads/abc123.txt")], b"hello"
        )
        self.assertIn(("put_object", "site-gpt", "uploads/abc123.txt"), self.client.calls)

    def test_a_file_is_uploaded_under_the_prefix(self):
        source = os.path.join(tempfile.gettempdir(), "site-gpt-upload-source.bin")
        with open(source, "wb") as handle:
            handle.write(b"payload")

        try:
            self.store.save_file("abc123.bin", source)
        finally:
            if os.path.exists(source):
                os.remove(source)

        self.assertEqual(
            self.client.objects[("site-gpt", "uploads/abc123.bin")], b"payload"
        )

    def test_an_object_is_deleted(self):
        self.store.save_bytes("abc123.txt", b"hello")

        self.assertTrue(self.store.delete("abc123.txt"))
        self.assertNotIn(("site-gpt", "uploads/abc123.txt"), self.client.objects)

    def test_a_missing_object_is_reported_as_missing(self):
        self.assertFalse(self.store.exists("gone.txt"))

    def test_an_existing_object_is_reported_as_present(self):
        self.store.save_bytes("abc123.txt", b"hello")

        self.assertTrue(self.store.exists("abc123.txt"))

    def test_materialized_hands_over_a_temporary_copy_that_is_removed(self):
        self.store.save_bytes("abc123.txt", b"hello")

        with self.store.materialized("abc123.txt") as path:
            self.assertTrue(os.path.exists(path))
            with open(path, "rb") as handle:
                self.assertEqual(handle.read(), b"hello")
            kept = path

        self.assertFalse(os.path.exists(kept), "the copy outlived the block")

    def test_a_key_that_escapes_the_bucket_is_refused(self):
        with self.assertRaises(UnsafeStorageKey):
            self.store.save_bytes("../escape.txt", b"nope")
        self.assertEqual(self.client.calls, [], "nothing was sent to the bucket")

    def test_the_displayed_path_names_the_bucket_and_the_key(self):
        self.assertEqual(
            self.store.display_path("abc123.pdf"),
            "s3://site-gpt/uploads/abc123.pdf",
        )

    def test_a_bucket_failure_is_reported_as_a_storage_error(self):
        class BrokenClient(FakeS3Client):
            def put_object(self, **kwargs):
                raise RuntimeError("network down")

        store = S3Storage(bucket="site-gpt", prefix="uploads", client=BrokenClient())
        with self.assertRaises(StorageError):
            store.save_bytes("abc123.txt", b"hello")


class StorageFactoryTests(unittest.TestCase):
    """The backend is chosen once, by name, and an unknown name is refused."""

    def setUp(self):
        storage.reset_storage_cache()
        self.addCleanup(storage.reset_storage_cache)

    def test_the_default_is_the_local_backend(self):
        with patch.object(config, "STORAGE_BACKEND", "local"):
            self.assertIsInstance(storage.get_storage(), LocalStorage)

    def test_the_s3_backend_is_built_from_the_configuration(self):
        with patch.object(config, "STORAGE_BACKEND", "s3"), patch.object(
            config, "OBJECT_STORAGE_BUCKET", "site-gpt"
        ), patch.object(config, "OBJECT_STORAGE_PREFIX", "uploads"), patch.object(
            config, "OBJECT_STORAGE_ENDPOINT", "http://storage:9000"
        ):
            store = storage.get_storage()

        self.assertIsInstance(store, S3Storage)
        self.assertEqual(store.bucket, "site-gpt")
        self.assertEqual(store.prefix, "uploads")
        self.assertEqual(store.endpoint_url, "http://storage:9000")

    def test_an_unknown_backend_is_refused_rather_than_defaulting(self):
        with patch.object(config, "STORAGE_BACKEND", "dropbox"):
            with self.assertRaises(StorageError):
                storage.get_storage()

    def test_the_bucket_client_is_built_once(self):
        with patch.object(config, "STORAGE_BACKEND", "s3"), patch.object(
            config, "OBJECT_STORAGE_BUCKET", "site-gpt"
        ):
            first = storage.get_storage()
            second = storage.get_storage()

        self.assertIs(first, second)

    def test_the_summary_names_the_store_without_any_credential(self):
        with patch.object(config, "STORAGE_BACKEND", "s3"), patch.object(
            config, "OBJECT_STORAGE_BUCKET", "site-gpt"
        ), patch.object(
            config, "OBJECT_STORAGE_SECRET_KEY", "super-secret"
        ):
            summary = storage.storage_summary()

        self.assertEqual(summary["backend"], "s3")
        self.assertEqual(summary["bucket"], "site-gpt")
        self.assertNotIn("super-secret", str(summary))


class StorageConfigTests(unittest.TestCase):
    """The production validator names the settings a refused store needs."""

    def test_the_local_backend_is_refused_in_production(self):
        self.assertEqual(
            config.storage_config_errors(
                {
                    "STORAGE_BACKEND": "local",
                    "ALLOW_LOCAL_UPLOAD_STORAGE": False,
                }
            ),
            ["STORAGE_BACKEND"],
        )

    def test_the_rehearsal_may_say_so_explicitly(self):
        self.assertEqual(
            config.storage_config_errors(
                {
                    "STORAGE_BACKEND": "local",
                    "ALLOW_LOCAL_UPLOAD_STORAGE": True,
                }
            ),
            [],
        )

    def test_a_bucket_without_a_bucket_name_is_refused(self):
        self.assertEqual(
            config.storage_config_errors(
                {
                    "STORAGE_BACKEND": "s3",
                    "OBJECT_STORAGE_BUCKET": "",
                    "OBJECT_STORAGE_ACCESS_KEY": "",
                    "OBJECT_STORAGE_SECRET_KEY": "",
                }
            ),
            ["OBJECT_STORAGE_BUCKET"],
        )

    def test_half_a_credential_pair_is_refused(self):
        self.assertEqual(
            config.storage_config_errors(
                {
                    "STORAGE_BACKEND": "s3",
                    "OBJECT_STORAGE_BUCKET": "site-gpt",
                    "OBJECT_STORAGE_ACCESS_KEY": "only-half",
                    "OBJECT_STORAGE_SECRET_KEY": "",
                }
            ),
            ["OBJECT_STORAGE_ACCESS_KEY", "OBJECT_STORAGE_SECRET_KEY"],
        )

    def test_a_complete_bucket_profile_is_accepted(self):
        self.assertEqual(
            config.storage_config_errors(
                {
                    "STORAGE_BACKEND": "s3",
                    "OBJECT_STORAGE_BUCKET": "site-gpt",
                    "OBJECT_STORAGE_ACCESS_KEY": "key",
                    "OBJECT_STORAGE_SECRET_KEY": "secret",
                }
            ),
            [],
        )

    def test_an_unknown_backend_is_refused(self):
        self.assertEqual(
            config.storage_config_errors({"STORAGE_BACKEND": "dropbox"}),
            ["STORAGE_BACKEND"],
        )

    def test_a_profile_that_does_not_describe_a_store_is_left_alone(self):
        # A partial profile is not a statement about the store.
        self.assertEqual(config.storage_config_errors({}), [])
        self.assertEqual(config.storage_config_errors({"JWT_SECRET_KEY": "x"}), [])

    def test_the_production_validator_includes_the_store(self):
        problems = config.production_config_errors(
            {
                "JWT_SECRET_KEY": "4f3c" * 16,
                "CORS_ORIGINS": "https://app.example.com",
                "SQL_ECHO": False,
                "RATE_LIMIT_BACKEND": "redis",
                "API_KEY_PEPPER": "pepper",
                "INTEGRATION_WEBHOOK_SECRET": "webhook",
                "TRUSTED_PROXY_IPS": ("203.0.113.10",),
                "DOCS_ENABLED": False,
                "STORAGE_BACKEND": "local",
                "ALLOW_LOCAL_UPLOAD_STORAGE": False,
            }
        )

        self.assertIn("STORAGE_BACKEND", problems)

    def test_the_refusal_names_settings_and_never_values(self):
        problems = config.storage_config_errors(
            {
                "STORAGE_BACKEND": "s3",
                "OBJECT_STORAGE_BUCKET": "",
                "OBJECT_STORAGE_ACCESS_KEY": "super-secret-key",
                "OBJECT_STORAGE_SECRET_KEY": "",
            }
        )

        for problem in problems:
            self.assertNotIn("super-secret-key", problem)
            self.assertNotIn("super", problem)


class UploadRouteStoreTests(unittest.TestCase):
    """The upload route writes into the configured store."""

    def setUp(self):
        self.store = FakeStore()
        app = FastAPI()
        app.include_router(upload_api.router, prefix="/api/uploads")
        self.db = MagicMock()
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[upload_api.get_admin_user] = lambda: MagicMock(
            id=uuid4(), role="admin"
        )
        self.client = TestClient(app)

    def test_an_upload_lands_in_the_store_and_the_row_points_at_it(self):
        with patch.object(storage, "get_storage", return_value=self.store):
            response = self.client.post(
                "/api/uploads/", files={"file": ("notes.txt", b"hello store")}
            )

        self.assertEqual(response.status_code, 200, response.text)
        key = response.json()["file_url"]
        self.assertEqual(self.store.objects[key], b"hello store")
        stored = self.db.add.call_args.args[0]
        self.assertEqual(stored.file_url, key)

    def test_a_refused_format_writes_nothing(self):
        with patch.object(storage, "get_storage", return_value=self.store):
            response = self.client.post(
                "/api/uploads/", files={"file": ("sheet.csv", b"a,b")}
            )

        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.store.objects, {})


class RetentionStoreTests(unittest.TestCase):
    """The purge removes the bytes through the store, whatever it is."""

    def test_the_purge_deletes_the_object_from_the_store(self):
        store = FakeStore()
        store.objects["abc123.pdf"] = b"bytes"

        with patch.object(storage, "get_storage", return_value=store):
            removed = retention._remove_upload_file("abc123.pdf")

        self.assertTrue(removed)
        self.assertEqual(store.objects, {})

    def test_a_key_outside_the_store_is_refused(self):
        store = FakeStore()
        store.objects["../secrets.txt"] = b"bytes"

        with patch.object(storage, "get_storage", return_value=store):
            with self.assertLogs("site_gpt.app", level="WARNING") as captured:
                removed = retention._remove_upload_file("../secrets.txt")

        self.assertFalse(removed)
        record = next(
            row
            for row in captured.records
            if row.getMessage() == "retention.refused_unsafe_key"
        )
        self.assertEqual(record.fields["file_url"], "../secrets.txt")
        self.assertEqual(store.objects, {"../secrets.txt": b"bytes"})

    def test_a_failing_store_is_logged_and_never_raises(self):
        class BrokenStore(FakeStore):
            def delete(self, key):
                raise StorageError("the bucket is unreachable")

        with patch.object(storage, "get_storage", return_value=BrokenStore()):
            with self.assertLogs("site_gpt.app", level="WARNING") as captured:
                removed = retention._remove_upload_file("abc123.pdf")

        self.assertFalse(removed)
        record = next(
            row
            for row in captured.records
            if row.getMessage() == "retention.file_delete_failed"
        )
        self.assertEqual(record.fields["error_type"], "StorageError")


TABLES = (
    models.Company.__table__,
    models.Website.__table__,
    models.ExtraDocument.__table__,
    models.Attachment.__table__,
    models.Embedding.__table__,
)


class WorkerStoreTests(unittest.TestCase):
    """The worker reads an attachment's bytes through the store."""

    def setUp(self):
        self.engine = create_engine(
            "sqlite+pysqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine, tables=TABLES)
        self.factory = sessionmaker(bind=self.engine)
        db = self.factory()
        company = models.Company(name="Acme")
        db.add(company)
        db.commit()
        website = models.Website(
            name="Site",
            url="https://example.test",
            site_map_url="https://example.test/sitemap.xml",
            company_id=company.id,
            status="active",
            ingest_status="completed",
        )
        db.add(website)
        db.commit()
        document = models.ExtraDocument(
            name="Handbook",
            content="the written part",
            website_id=website.id,
            company_id=company.id,
        )
        db.add(document)
        db.commit()
        attachment = models.Attachment(
            filename="notes.txt",
            status="uploaded",
            file_url="abc123.txt",
            file_size=11,
            file_type="text/plain",
            extra_document_id=document.id,
        )
        db.add(attachment)
        db.commit()
        self.website_id = website.id
        db.close()

        self.store = FakeStore()
        self.store.objects["abc123.txt"] = b"file text!"

    def tearDown(self):
        self.engine.dispose()

    def test_the_attachment_text_is_read_from_the_store(self):
        ingested = {}

        def fake_ingest(db, document_id, text):
            ingested["text"] = text

        with patch.object(worker, "SessionLocal", self.factory), patch.object(
            worker, "crawl_website", return_value=[]
        ), patch.object(
            worker, "ingest_extra_document", side_effect=fake_ingest
        ), patch.object(
            storage, "get_storage", return_value=self.store
        ):
            asyncio.run(worker.handle_ingest({"website_id": self.website_id}))

        self.assertIn("file text!", ingested.get("text", ""))
        self.assertIn("the written part", ingested.get("text", ""))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
