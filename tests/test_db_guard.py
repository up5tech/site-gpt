"""Unit tests for the disposable-database guard (V6-31).

The guard is what keeps a destructive gate from being pointed at `postgres`, a
development database or a production name: every script owns a prefix and
refuses anything else **before** connecting. These cases pin the helper and the
two refusal paths that run without a database server.
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import db_guard  # noqa: E402


class RequireDisposableTests(unittest.TestCase):
    def test_accepts_a_name_with_the_script_prefix(self):
        self.assertEqual(
            db_guard.require_disposable("v6_ci_migrations", "v6_ci_", "test"),
            "v6_ci_migrations",
        )
        self.assertEqual(
            db_guard.require_disposable("v3_gate_4g", "v3_gate", "test"),
            "v3_gate_4g",
        )

    def test_refuses_shared_and_production_names(self):
        for name in ("postgres", "template1", "site_gpt_db", "prod", ""):
            with self.subTest(name=name):
                with self.assertRaises(SystemExit) as caught:
                    db_guard.require_disposable(name, "v6_ci_", "test")
                self.assertEqual(caught.exception.code, 2)

    def test_refuses_a_similar_prefix(self):
        for name in ("v6_ci", "v6_cix", "xv6_ci_", "V6_CI_migrations"):
            with self.subTest(name=name):
                with self.assertRaises(SystemExit) as caught:
                    db_guard.require_disposable(name, "v6_ci_", "test")
                self.assertEqual(caught.exception.code, 2)


class UrlTests(unittest.TestCase):
    URL = "postgresql+psycopg2://ci:s3cret@127.0.0.1:5432/postgres"

    def test_redaction_hides_the_password_and_keeps_the_target(self):
        shown = db_guard.redact_url(self.URL)
        self.assertNotIn("s3cret", shown)
        self.assertIn("127.0.0.1", shown)
        self.assertIn("/postgres", shown)

    def test_scrub_removes_the_password_from_captured_output(self):
        text = db_guard.scrub(f"failed: {self.URL} (password s3cret)", self.URL)
        self.assertNotIn("s3cret", text)
        self.assertIn("failed", text)

    def test_with_database_swaps_only_the_name(self):
        swapped = db_guard.with_database(self.URL, "v6_ci_queue")
        self.assertTrue(swapped.endswith("/v6_ci_queue"))
        self.assertIn("postgresql+psycopg2://", swapped)
        self.assertIn("127.0.0.1:5432", swapped)

    def test_admin_url_targets_postgres_with_psycopg2(self):
        admin = db_guard.admin_url(self.URL)
        self.assertTrue(admin.endswith("/postgres"))
        self.assertTrue(admin.startswith("postgresql://"))


class RefusalBeforeConnectingTests(unittest.TestCase):
    """A destructive script refuses an unowned name without reaching a server."""

    def _run(self, command: list[str], extra: dict[str, str]):
        env = {**os.environ, **extra}
        env.pop("DATABASE_URL", None)
        return subprocess.run(
            command,
            cwd=ROOT,
            env={
                **env,
                "PYTHONPATH": f"{ROOT / 'scripts' / 'gate_v3_4g'}"
                f"{os.pathsep}{env.get('PYTHONPATH', '')}",
            },
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_ci_migration_script_refuses_a_foreign_database_name(self):
        finished = self._run(
            [sys.executable, "scripts/v6_31/ci_migrations.py"],
            {
                "V6_31_DATABASE_URL": (
                    "postgresql+psycopg2://ci:s3cret@127.0.0.1:1/postgres"
                ),
                "V6_31_DB": "postgres",
            },
        )
        output = finished.stdout + finished.stderr
        self.assertEqual(finished.returncode, 2, output)
        self.assertIn("refusing", output)
        self.assertNotIn("s3cret", output)

    def test_v3_gate_refuses_a_foreign_database_name(self):
        finished = self._run(
            [sys.executable, "-c", "import gate_env"], {"GATE_DB": "site_gpt_db"}
        )
        output = finished.stdout + finished.stderr
        self.assertEqual(finished.returncode, 2, output)
        self.assertIn("refusing", output)


if __name__ == "__main__":
    unittest.main()
