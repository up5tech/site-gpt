"""V3-02: one Redis access module — helpers stub the client, no live Redis."""

import asyncio
import importlib
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from site_gpt.app import models
from site_gpt.app.services import redis as redis_mod
from site_gpt.app.services.delivery import NUDGE_TYPE


class ImportTests(unittest.TestCase):
    def test_import_works_with_redis_down(self):
        # Construction must not connect: building the client issues no
        # command (no ping), so import never touches the network.
        with patch.object(redis_mod.aioredis, "Redis") as mock:
            client = redis_mod.create_client()
        self.assertIs(client, mock.return_value)
        mock.return_value.ping.assert_not_called()
        self.assertIsNotNone(redis_mod.redis_client)

    def test_create_client_uses_config(self):
        with patch.object(redis_mod.aioredis, "Redis") as mock:
            redis_mod.create_client()
        kwargs = mock.call_args.kwargs
        self.assertEqual(kwargs["decode_responses"], True)
        self.assertIn("host", kwargs)


class PingTests(unittest.TestCase):
    def _run(self, coro):
        return asyncio.run(coro)

    def test_ping_true(self):
        fake = MagicMock()
        fake.ping = AsyncMock(return_value=True)
        with patch.object(redis_mod, "redis_client", fake):
            self.assertTrue(self._run(redis_mod.ping()))

    def test_ping_false_on_error(self):
        fake = MagicMock()
        fake.ping = AsyncMock(side_effect=ConnectionError("down"))
        with patch.object(redis_mod, "redis_client", fake):
            self.assertFalse(self._run(redis_mod.ping()))


class EnqueueTests(unittest.TestCase):
    def _sqlite(self):
        engine = create_engine(
            "sqlite+pysqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        models.JobQueue.__table__.create(engine)
        session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        self.addCleanup(engine.dispose)
        return session

    def test_enqueue_writes_the_row_then_pushes_only_a_nudge(self):
        # V6-20 stage 3: the row is the job, `queue:jobs` only wakes the loop.
        fake = MagicMock()
        fake.lpush = AsyncMock()
        with patch.object(redis_mod, "redis_client", fake), patch.object(
            redis_mod, "enqueue_row", return_value=True
        ) as write_row:
            asyncio.run(redis_mod.enqueue_job({"type": "ingest", "website_id": "w1"}))

        write_row.assert_called_once_with({"type": "ingest", "website_id": "w1"})
        fake.lpush.assert_awaited_once()
        key, payload = fake.lpush.call_args.args
        self.assertEqual(key, "queue:jobs")
        self.assertEqual(json.loads(payload), {"type": NUDGE_TYPE})

    def test_a_suppressed_enqueue_pushes_no_nudge(self):
        fake = MagicMock()
        fake.lpush = AsyncMock()
        with patch.object(redis_mod, "redis_client", fake), patch.object(
            redis_mod, "enqueue_row", return_value=False
        ):
            asyncio.run(redis_mod.enqueue_job({"type": "ingest", "website_id": "w1"}))

        fake.lpush.assert_not_awaited()

    def test_a_failed_nudge_does_not_fail_the_enqueue(self):
        fake = MagicMock()
        fake.lpush = AsyncMock(side_effect=ConnectionError("redis down"))
        with patch.object(redis_mod, "redis_client", fake), patch.object(
            redis_mod, "enqueue_row", return_value=True
        ):
            # The row is durable; the nudge is only a latency hint.
            asyncio.run(redis_mod.enqueue_job({"type": "ingest", "website_id": "w1"}))

        fake.lpush.assert_awaited_once()

    def test_enqueue_row_writes_a_keyed_row_and_suppresses_a_live_one(self):
        session = self._sqlite()
        with patch.object(redis_mod, "SessionLocal", session):
            self.assertTrue(
                redis_mod.enqueue_row({"type": "ingest", "website_id": "w1"})
            )
            self.assertFalse(
                redis_mod.enqueue_row({"type": "ingest", "website_id": "w1"})
            )

        db = session()
        try:
            row = db.query(models.JobQueue).one()
            self.assertEqual(row.type, "ingest")
            self.assertEqual(row.natural_key, "website:w1")
            self.assertEqual(row.state, "queued")
            self.assertEqual(row.attempt, 0)
        finally:
            db.close()


class PublishSubscribeTests(unittest.TestCase):
    def test_publish_event_dict_serialises_json(self):
        fake = MagicMock()
        fake.publish = AsyncMock()
        with patch.object(redis_mod, "redis_client", fake):
            ok = asyncio.run(redis_mod.publish_event("inbox:1", {"id": "m1"}))
        self.assertTrue(ok)
        fake.publish.assert_awaited_once_with("inbox:1", json.dumps({"id": "m1"}))

    def test_publish_event_false_on_error(self):
        fake = MagicMock()
        fake.publish = AsyncMock(side_effect=ConnectionError("down"))
        with patch.object(redis_mod, "redis_client", fake):
            self.assertFalse(asyncio.run(redis_mod.publish_event("c", "x")))

    def test_subscribe_cleans_up_on_exit(self):
        pubsub = MagicMock()
        pubsub.subscribe = AsyncMock()
        pubsub.unsubscribe = AsyncMock()
        pubsub.aclose = AsyncMock()
        fake = MagicMock()
        fake.pubsub.return_value = pubsub

        async def go():
            with patch.object(redis_mod, "redis_client", fake):
                async with redis_mod.subscribe("chan") as ps:
                    self.assertIs(ps, pubsub)
            # exited cleanly -> unsubscribe + aclose ran
            pubsub.unsubscribe.assert_awaited_once_with("chan")
            pubsub.aclose.assert_awaited_once()

        asyncio.run(go())

    def test_subscribe_cleans_up_on_exception(self):
        pubsub = MagicMock()
        pubsub.subscribe = AsyncMock()
        pubsub.unsubscribe = AsyncMock()
        pubsub.aclose = AsyncMock()
        fake = MagicMock()
        fake.pubsub.return_value = pubsub

        async def go():
            with patch.object(redis_mod, "redis_client", fake):
                with self.assertRaises(ValueError):
                    async with redis_mod.subscribe("chan"):
                        raise ValueError("consumer gone")
            pubsub.unsubscribe.assert_awaited_once_with("chan")
            pubsub.aclose.assert_awaited_once()

        asyncio.run(go())


class IncrementTests(unittest.TestCase):
    def test_increment_sets_ttl_on_first_use(self):
        fake = MagicMock()
        fake.incr = AsyncMock(return_value=1)
        fake.expire = AsyncMock()
        with patch.object(redis_mod, "redis_client", fake):
            value = asyncio.run(redis_mod.increment("rl:x", 60))
        self.assertEqual(value, 1)
        fake.expire.assert_awaited_once_with("rl:x", 60)

    def test_increment_no_ttl_after_first(self):
        fake = MagicMock()
        fake.incr = AsyncMock(return_value=3)
        fake.expire = AsyncMock()
        with patch.object(redis_mod, "redis_client", fake):
            value = asyncio.run(redis_mod.increment("rl:x", 60))
        self.assertEqual(value, 3)
        fake.expire.assert_not_awaited()

    def test_increment_none_on_error(self):
        fake = MagicMock()
        fake.incr = AsyncMock(side_effect=ConnectionError("down"))
        with patch.object(redis_mod, "redis_client", fake):
            self.assertIsNone(asyncio.run(redis_mod.increment("rl:x", 60)))


class LeaseKeyTests(unittest.TestCase):
    """Presence leases are read with `SCAN`, never with the blocking `KEYS`."""

    def test_lease_keys_scans_the_pattern(self):
        seen = []
        wanted = ["inbox:presence:c:u:1", "inbox:presence:c:u:2"]

        async def pages():
            for key in wanted:
                yield key

        def scan_iter(match=None):
            seen.append(match)
            return pages()

        fake = MagicMock()
        fake.scan_iter = scan_iter
        fake.keys = AsyncMock()
        with patch.object(redis_mod, "redis_client", fake):
            keys = asyncio.run(redis_mod.lease_keys("inbox:presence:c:*"))

        self.assertEqual(keys, wanted)
        self.assertEqual(seen, ["inbox:presence:c:*"])
        # `KEYS` holds the server for the whole keyspace; presence must not use it.
        fake.keys.assert_not_awaited()

    def test_lease_keys_is_empty_on_error(self):
        async def failing():
            yield "inbox:presence:c:u:1"
            raise ConnectionError("down")

        fake = MagicMock()
        fake.scan_iter = lambda match=None: failing()
        with patch.object(redis_mod, "redis_client", fake):
            self.assertEqual(
                asyncio.run(redis_mod.lease_keys("inbox:presence:c:*")), []
            )


if __name__ == "__main__":
    unittest.main()
