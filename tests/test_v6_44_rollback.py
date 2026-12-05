"""Unit tests for the V6-44 rollback rehearsal.

The rehearsal is the only part of V6-44 that can be proved without a staging
environment, so the cases here pin the parts that would otherwise drift
silently:

* the database-name guard runs **before** any connection, and a foreign name is
  a refusal rather than a dropped database;
* the previous release is **derived** from the migration chain, never pinned to
  a commit constant that goes stale;
* a rollback is never an `alembic downgrade`;
* the policy page states the cohort ladder, the thresholds, the abort rules —
  and says plainly that the staging proof does not exist;
* the committed evidence says what it does not prove.

Every case runs offline and needs no server.
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "v6_44" / "rehearse_rollback.py"
POLICY = ROOT / "docs" / "rollout-v6.md"
EVIDENCE = ROOT / "scripts" / "v6_44" / "evidence" / "rollback-evidence.json"


class GuardTests(unittest.TestCase):
    """The rehearsal may only touch a database it created itself."""

    def test_the_script_guards_its_own_database_name(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('PREFIX = "v6_rollback_"', source)
        self.assertIn("require_disposable", source)

    def test_the_guard_runs_before_any_connection(self):
        source = SCRIPT.read_text(encoding="utf-8")
        guard = source.index("db_guard.require_disposable(DB_NAME")
        for later in (
            "db_guard.create_database(",
            "psycopg2.connect(",
            '"alembic", "upgrade", "head"',
        ):
            self.assertLess(
                guard,
                source.index(later),
                f"`{later}` must not be reached before the guard",
            )

    def test_a_foreign_database_name_is_refused(self):
        finished = subprocess.run(
            [sys.executable, str(SCRIPT), "--refuse-foreign-name"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(finished.returncode, 2)
        self.assertIn("does not start with", finished.stderr)

    def test_the_database_is_dropped_even_when_a_check_fails(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("finally:", source)
        self.assertIn("db_guard.drop_database", source)


class RollbackSemanticsTests(unittest.TestCase):
    """A rollback redeploys the previous artifact; it is not a downgrade."""

    def test_the_script_never_downgrades_the_schema(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("downgrade", source.replace("alembic downgrade", ""))

    def test_the_previous_release_is_derived_not_pinned(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("def previous_release(", source)
        self.assertIn("--diff-filter=A", source)
        # No hard-coded commit hash in the script.
        self.assertNotRegex(source, r"\b[0-9a-f]{40}\b")

    def test_the_policy_says_a_rollback_is_not_a_downgrade(self):
        text = POLICY.read_text(encoding="utf-8")
        self.assertIn("A rollback is not `alembic downgrade`", text)
        self.assertIn("fix the schema forward", text)


class PolicyTests(unittest.TestCase):
    """The rollout definition has to be complete to be worth writing down."""

    def test_the_policy_names_the_cohort_ladder(self):
        text = POLICY.read_text(encoding="utf-8")
        for stage in ("S0 — internal", "S1 — first cohort", "S2 — open registration"):
            self.assertIn(stage, text)

    def test_the_policy_names_the_success_and_abort_thresholds(self):
        text = POLICY.read_text(encoding="utf-8")
        self.assertIn("## 4. The success thresholds", text)
        self.assertIn("## 5. The abort thresholds", text)
        self.assertIn("One of these is enough", text)

    def test_the_policy_says_the_staging_proof_does_not_exist(self):
        text = POLICY.read_text(encoding="utf-8")
        self.assertIn("no managed staging environment", text.lower())
        self.assertIn("stays **unticked**", text)

    def test_the_policy_names_who_may_abort(self):
        text = POLICY.read_text(encoding="utf-8")
        self.assertIn("Who may abort", text)
        self.assertIn("operator named at the D10 signature", text)


class EvidenceTests(unittest.TestCase):
    """The committed evidence records what it did not prove."""

    def test_the_evidence_says_what_it_did_not_prove(self):
        self.assertTrue(EVIDENCE.is_file(), "the rehearsal's evidence is not committed")
        document = json.loads(EVIDENCE.read_text(encoding="utf-8"))
        self.assertIn("not_proved", document["scope"])
        self.assertIn("staging", document["scope"]["not_proved"])
        self.assertEqual(document["failed"], 0)

    def test_the_evidence_names_both_releases(self):
        self.assertTrue(EVIDENCE.is_file())
        document = json.loads(EVIDENCE.read_text(encoding="utf-8"))
        self.assertTrue(document["head_revision"])
        self.assertTrue(document["previous_release"]["sha"])
        self.assertNotEqual(
            document["head_revision"],
            document["previous_release"]["sha"],
            "the previous release must be a different commit",
        )


if __name__ == "__main__":
    unittest.main()
