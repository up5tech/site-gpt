"""V6-42: the backup and restore rehearsal's shape, pinned without a database.

The rehearsal itself is an explicit run against disposable infrastructure
(`bash scripts/v6_42/run.sh`); this module never needs one. It pins the things
that would otherwise only be true because somebody read the script once:

* the script refuses a database name that is not its own **before** it opens a
  connection, so pointing it at a shared or production-looking database is a
  refusal rather than a dropped database;
* the evidence it writes carries every field the Done-when asks for — recovery
  point and time, data integrity checks, per-table row counts, the
  upload-to-row consistency result, the RPO/RTO comparison and the owner;
* the operator runbook states the RPO/RTO figures, the 30-day retention, the
  encryption expectation, the restore-to-isolated-staging rule, the "backup
  success is not restore evidence" rule and what a deletion means inside a
  backup;
* the backup artifacts are encrypted with `openssl enc` and the passphrase
  comes from the environment, never from a command-line argument — a
  passphrase on argv is visible in the process list to every user on the host.

The recorded run's evidence is in `scripts/v6_42/evidence/` and is checked here
as well, so a report that lost a field fails here rather than at the gate.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "v6_42" / "rehearse.py"
RUNNER = ROOT / "scripts" / "v6_42" / "run.sh"
SCRIPT_README = ROOT / "scripts" / "v6_42" / "README.md"
RUNBOOK = ROOT / "docs" / "backup-restore-v6.md"
EVIDENCE_JSON = ROOT / "scripts" / "v6_42" / "evidence" / "restore-evidence.json"
EVIDENCE_MD = ROOT / "scripts" / "v6_42" / "evidence" / "restore-evidence.md"


def load_script():
    """The rehearsal module, imported without running it."""
    spec = importlib.util.spec_from_file_location("v6_42_rehearse", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    # The module has to be in `sys.modules` before it is executed: its
    # dataclasses resolve their own module namespace while they are built.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rehearse = load_script()


class DisposableNameGuardTests(unittest.TestCase):
    """The script may only touch the throwaway databases it creates."""

    def _run(self, extra: dict[str, str]) -> subprocess.CompletedProcess:
        env = {
            **os.environ,
            "V6_42_BACKUP_PASSPHRASE": "a-passphrase-for-the-test",
            **extra,
        }
        return subprocess.run(
            [sys.executable, str(SCRIPT)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_refuses_a_shared_database_name(self):
        finished = self._run({"V6_42_SOURCE_DB": "site_gpt_db"})
        output = finished.stdout + finished.stderr
        self.assertEqual(finished.returncode, 2, output)
        self.assertIn("refusing", output)
        self.assertIn("v6_backup_", output)

    def test_refuses_a_production_looking_name_for_the_restore_database(self):
        finished = self._run(
            {
                "V6_42_SOURCE_DB": "v6_backup_source",
                "V6_42_RESTORE_DB": "postgres",
            }
        )
        output = finished.stdout + finished.stderr
        self.assertEqual(finished.returncode, 2, output)
        self.assertIn("refusing", output)

    def test_refuses_before_it_tries_to_connect(self):
        """The refusal happens with an unreachable server, so no connection
        was made: a refusal that needed the database first would fail here."""
        finished = self._run(
            {
                "V6_42_SOURCE_DB": "not_a_disposable_name",
                "V6_42_DATABASE_URL": (
                    "postgresql+psycopg2://ci:s3cret@127.0.0.1:1/postgres"
                ),
            }
        )
        output = finished.stdout + finished.stderr
        self.assertEqual(finished.returncode, 2, output)
        self.assertIn("refusing", output)
        self.assertNotIn("s3cret", output)

    def test_the_guard_is_called_before_the_server_is_resolved(self):
        """Structural: the guard call precedes the connection setup."""
        tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
        main = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "main"
        )
        lines: dict[str, int] = {}
        for node in ast.walk(main):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"require_disposable", "load_base_url"}
            ):
                lines.setdefault(node.func.attr, node.lineno)
        self.assertIn("require_disposable", lines)
        self.assertIn("load_base_url", lines)
        self.assertLess(lines["require_disposable"], lines["load_base_url"])

    def test_the_guard_is_the_repository_guard_with_the_script_prefix(self):
        self.assertEqual(rehearse.PREFIX, "v6_backup_")
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("db_guard.require_disposable", source)


class EvidenceSchemaTests(unittest.TestCase):
    """The recorded evidence carries every field the Done-when asks for."""

    @classmethod
    def setUpClass(cls):
        cls.result = json.loads(EVIDENCE_JSON.read_text(encoding="utf-8"))

    def test_the_evidence_file_exists_and_passed(self):
        self.assertTrue(self.result.get("ok"), "the recorded rehearsal did not pass")
        self.assertEqual(self.result.get("schema"), "v6-42-restore-evidence/1")

    def test_the_owner_is_recorded(self):
        self.assertEqual(self.result.get("owner"), "Jacky")

    def test_the_recovery_point_and_both_durations_are_recorded(self):
        backup = self.result["backup"]
        restore = self.result["restore"]
        self.assertTrue(backup["recovery_point"])
        self.assertGreater(backup["duration_seconds"], 0)
        self.assertGreater(restore["duration_seconds"], 0)
        self.assertEqual(len(backup["artifacts"]), 2)

    def test_the_alembic_state_is_recorded(self):
        alembic = self.result["alembic"]
        self.assertTrue(alembic["head"])
        self.assertEqual(alembic["restored_version"], alembic["head"])
        self.assertTrue(alembic["matches"])
        self.assertTrue(alembic["upgrade_head_is_noop"])

    def test_the_row_counts_are_per_table(self):
        counts = self.result["row_counts"]
        self.assertTrue(counts["tables"])
        for row in counts["tables"]:
            self.assertIn("table", row)
            self.assertIn("source", row)
            self.assertIn("restored", row)
            self.assertTrue(row["match"], row)
        self.assertTrue(counts["all_match"])

    def test_the_upload_to_row_consistency_is_recorded_with_its_control(self):
        uploads = self.result["upload_consistency"]
        self.assertIn("missing_files", uploads)
        self.assertIn("orphan_files", uploads)
        self.assertTrue(uploads["consistent"])
        self.assertTrue(uploads["negative_control"]["detects_half_restore"])

    def test_the_rpo_and_rto_comparison_is_recorded(self):
        objectives = self.result["objectives"]
        self.assertEqual(objectives["rpo_hours"], 24)
        self.assertEqual(objectives["rto_hours"], 8)
        self.assertTrue(objectives["fits_rto"])
        self.assertGreater(objectives["rto_headroom_seconds"], 0)

    def test_the_retention_and_encryption_facts_are_recorded(self):
        self.assertEqual(self.result["retention"]["retention_days"], 30)
        self.assertIn("openssl", self.result["encryption"]["command"])
        self.assertFalse(self.result["encryption"]["passphrase_on_argv"])

    def test_the_markdown_report_lists_every_section(self):
        text = EVIDENCE_MD.read_text(encoding="utf-8")
        for heading in (
            "Recovery point and timings",
            "Alembic state",
            "Row counts (source → restored)",
            "Upload-to-row consistency",
            "RPO / RTO",
            "Encryption, retention and access",
            "Checks",
        ):
            self.assertIn(heading, text)

    def test_the_report_renderer_covers_the_same_fields(self):
        """Rendering the recorded result must not lose a section."""
        rendered = rehearse.render_markdown(self.result)
        for heading in (
            "Recovery point and timings",
            "Alembic state",
            "Row counts (source → restored)",
            "Upload-to-row consistency",
            "RPO / RTO",
        ):
            self.assertIn(heading, rendered)
        self.assertIn("Jacky", rendered)


class RunbookTests(unittest.TestCase):
    """The operator procedure states the things the task requires."""

    @classmethod
    def setUpClass(cls):
        cls.text = RUNBOOK.read_text(encoding="utf-8")

    def test_states_the_rpo_and_rto_figures(self):
        self.assertRegex(self.text, r"RPO[^\n]*24\s*(h|hour)")
        self.assertRegex(self.text, r"RTO[^\n]*8\s*(h|hour)")

    def test_states_the_thirty_day_retention_and_who_enforces_it(self):
        self.assertIn("30 days", self.text)
        self.assertRegex(self.text, r"(?i)lifecycle rule|backup schedule")
        self.assertRegex(self.text, r"(?i)not by the application|runs no backup scheduler")

    def test_states_the_encryption_expectation(self):
        self.assertRegex(self.text, r"(?i)encrypt")
        self.assertIn("openssl", self.text)
        self.assertRegex(self.text, r"(?i)at rest")

    def test_states_the_restore_to_isolated_staging_rule(self):
        self.assertRegex(self.text, r"(?i)isolated staging")
        self.assertRegex(
            self.text, r"(?i)never restore onto the database the team cares about"
        )

    def test_states_that_backup_success_is_not_restore_evidence(self):
        self.assertIn(
            "Backup success is not restore evidence",
            self.text,
        )

    def test_states_the_deletion_semantics_inside_backups(self):
        self.assertRegex(self.text, r"(?i)deleted data survives")
        self.assertRegex(self.text, r"(?i)within 30 days")
        self.assertRegex(self.text, r"(?i)re-applied")

    def test_states_what_is_backed_up(self):
        self.assertRegex(self.text, r"(?i)upload volume")
        self.assertRegex(self.text, r"(?i)database")

    def test_states_the_owner(self):
        self.assertIn("Jacky", self.text)

    def test_states_what_the_rehearsal_cannot_prove(self):
        self.assertRegex(self.text, r"(?i)cannot prove")


class EncryptionPathTests(unittest.TestCase):
    """The passphrase is in the environment, never on a command line."""

    def test_openssl_enc_is_the_encryption_tool(self):
        command = rehearse.openssl_command(decrypt=False)
        self.assertEqual(command[0], "openssl")
        self.assertEqual(command[1], "enc")
        self.assertIn("-aes-256-cbc", command)
        self.assertIn("-pbkdf2", command)
        self.assertIn("-salt", command)

    def test_the_passphrase_is_passed_by_environment_name(self):
        command = rehearse.openssl_command(decrypt=False)
        self.assertIn("env:V6_42_BACKUP_PASSPHRASE", command)
        self.assertNotIn("-k", command)
        self.assertNotIn("pass:", " ".join(command).replace("env:", ""))

    def test_no_passphrase_is_ever_built_into_an_argument(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("-pass pass:", source)
        self.assertNotIn("-k ", source)
        self.assertIn('f"env:{PASSPHRASE_VAR}"', source)

    def test_the_decrypt_command_is_the_same_cipher(self):
        encrypt = rehearse.openssl_command(decrypt=False)
        decrypt = rehearse.openssl_command(decrypt=True)
        self.assertIn("-d", decrypt)
        self.assertEqual(
            sorted(part for part in encrypt if part.startswith("-")),
            sorted(part for part in decrypt if part.startswith("-") and part != "-d"),
        )


class RetentionSweepTests(unittest.TestCase):
    """The 30-day expiry expires what it should and keeps what it should."""

    def test_an_artifact_older_than_the_cutoff_is_expired(self):
        import tempfile
        from datetime import UTC, datetime

        with tempfile.TemporaryDirectory() as name:
            store = Path(name)
            old = store / "synthetic-20200101T000000Z.enc"
            new = store / "synthetic-20990101T000000Z.enc"
            old.write_bytes(b"old")
            new.write_bytes(b"new")
            result = rehearse.apply_retention(store, 30, datetime.now(UTC))
            self.assertIn(old.name, result["expired"])
            self.assertIn(new.name, result["kept"])
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())

    def test_the_artifact_timestamp_is_read_from_the_name(self):
        from datetime import UTC

        stamp = rehearse.artifact_stamp("database-20261205T074500Z.enc")
        self.assertIsNotNone(stamp)
        self.assertEqual(stamp.year, 2026)
        self.assertEqual(stamp.tzinfo, UTC)


class RunnerTests(unittest.TestCase):
    """The wrapper refuses to run without the passphrase."""

    def test_the_runner_refuses_without_the_passphrase(self):
        env = {**os.environ}
        env.pop("V6_42_BACKUP_PASSPHRASE", None)
        finished = subprocess.run(
            ["bash", str(RUNNER)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        output = finished.stdout + finished.stderr
        self.assertEqual(finished.returncode, 2, output)
        self.assertIn("V6_42_BACKUP_PASSPHRASE", output)

    def test_the_readme_names_the_same_tools_and_prefix(self):
        text = SCRIPT_README.read_text(encoding="utf-8")
        self.assertIn("v6_backup_", text)
        self.assertIn("openssl", text)
        self.assertIn("postgres:16-alpine", text)


if __name__ == "__main__":
    unittest.main()
