"""V6-50: the local pre-flight's shape, pinned without running it.

The pre-flight (`scripts/v6_50/run_preflight.py`) stands up a disposable stack
and drives the rehearsal's machine steps against it, so the checklist's
expected results are executable rather than merely written down. This module
pins the parts that would otherwise only be true because somebody read the
script once:

* the pre-flight may only touch a database it created itself, and the guard
  runs **before** any connection;
* it uses its **own** Redis database and refuses to run when that database
  already holds keys, so it cannot disturb the host's data;
* the stand-in provider answers the two endpoints the application uses, with
  the application's vector dimension, and it is clearly labelled a stand-in;
* the rehearsal it drives runs in the pre-flight mode, where the four operator
  steps are **deferred** rather than attested;
* the pre-flight restores the committed evidence of the rollback rehearsal it
  runs, so it changes no file in the repository.

Every case runs offline and needs no server.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "v6_50" / "run_preflight.py"
PROVIDER = ROOT / "scripts" / "v6_50" / "fake_provider.py"
REHEARSAL = ROOT / "scripts" / "v6_50" / "rehearse_staging.py"
CHECKLIST = ROOT / "docs" / "staging-rehearsal-v6.md"
README = ROOT / "scripts" / "v6_50" / "README.md"


def load(path: Path, name: str):
    """A module, imported without running it."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


provider = load(PROVIDER, "v6_50_fake_provider")
preflight = load(SCRIPT, "v6_50_run_preflight")
rehearse = load(REHEARSAL, "v6_50_rehearse")


class GuardTests(unittest.TestCase):
    """The pre-flight only touches what it created."""

    def test_the_script_guards_its_own_database_name(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('PREFIX = "v6_50_"', source)
        self.assertIn("db_guard.require_disposable(DB_NAME", source)

    def test_the_guard_runs_before_any_connection(self):
        source = SCRIPT.read_text(encoding="utf-8")
        guard = source.index("db_guard.require_disposable(DB_NAME")
        for later in (
            "db_guard.create_database(",
            "db_guard.load_base_url(",
            "db_guard.with_database(",
        ):
            self.assertLess(
                guard,
                source.index(later),
                f"`{later}` must not be reached before the guard",
            )

    def test_the_script_refuses_a_redis_database_that_is_not_empty(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("client.dbsize()", source)
        self.assertIn("already holds", source)

    def test_the_script_uses_its_own_redis_database(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("REDIS_DB", source)
        self.assertIn("client.flushdb()", source)

    def test_the_rehearsals_it_runs_use_that_database_too(self):
        source = SCRIPT.read_text(encoding="utf-8")
        # The restore and rollback rehearsals start their own API instances;
        # without the database they would write to the host's default one.
        for marker in ("V6_42_DATABASE_URL", "V6_44_DATABASE_URL"):
            block = source[source.index(marker) : source.index(marker) + 400]
            self.assertIn('"REDIS_DB": str(REDIS_DB)', block, marker)

    def test_the_script_restores_the_committed_rollback_evidence(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("git", source)
        self.assertIn("checkout", source)
        self.assertIn("scripts/v6_44/evidence/", source)


class StandInProviderTests(unittest.TestCase):
    """The stand-in answers the two endpoints the application uses."""

    def setUp(self):
        self.server, _ = provider.serve(0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def tearDown(self):
        self.server.shutdown()

    def _post(self, path: str, payload: dict) -> dict:
        request = urllib.request.Request(
            f"{self.base}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))

    def test_the_embeddings_answer_carries_the_applications_dimension(self):
        payload = self._post("/embeddings", {"input": ["a text"], "model": "x"})
        self.assertEqual(len(payload["data"]), 1)
        self.assertEqual(len(payload["data"][0]["embedding"]), provider.DIMENSIONS)

    def test_the_embeddings_answer_covers_every_input(self):
        payload = self._post("/embeddings", {"input": ["one", "two", "three"]})
        self.assertEqual(len(payload["data"]), 3)
        self.assertEqual([item["index"] for item in payload["data"]], [0, 1, 2])

    def test_two_texts_get_vectors_that_are_close_to_each_other(self):
        payload = self._post("/embeddings", {"input": ["one", "two"]})
        first = payload["data"][0]["embedding"]
        second = payload["data"][1]["embedding"]
        dot = sum(a * b for a, b in zip(first, second))
        self.assertGreater(dot, 0.99)

    def test_the_chat_answer_quotes_the_retrieved_context(self):
        payload = self._post(
            "/chat/completions",
            {
                "model": "x",
                "messages": [
                    {"role": "system", "content": "you are a support bot"},
                    {
                        "role": "user",
                        "content": "Context:\nthe crawled page says hello\n\nQuestion: what?",
                    },
                ],
            },
        )
        answer = payload["choices"][0]["message"]["content"]
        self.assertIn("the crawled page says hello", answer)

    def test_the_provider_is_labelled_a_stand_in(self):
        source = PROVIDER.read_text(encoding="utf-8")
        self.assertIn("stand-in", source)
        self.assertIn("proves the plumbing", source)


class ModeTests(unittest.TestCase):
    """The pre-flight drives the rehearsal in its pre-flight mode."""

    def test_the_preflight_calls_the_rehearsal_in_preflight_mode(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('"--pre-flight"', source)
        self.assertIn("rehearse_staging.py", source)

    def test_the_preflight_never_attests_the_operator_steps(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("operator_evidence", source.lower())

    def test_the_preflight_keeps_the_rehearsals_own_evidence(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("preflight-harness.json", source)
        self.assertIn("preflight-harness.md", source)

    def test_the_checklist_page_states_the_preflight_is_not_staging_evidence(self):
        text = CHECKLIST.read_text(encoding="utf-8")
        self.assertIn("pre-flight", text)
        self.assertIn("not staging evidence", text)


class ReadmeTests(unittest.TestCase):
    """The README documents the pre-flight and what it is not."""

    def test_the_readme_documents_the_preflight_command(self):
        text = README.read_text(encoding="utf-8")
        self.assertIn("run_preflight.py", text)
        self.assertIn("--pre-flight", text)

    def test_the_readme_says_the_preflight_is_not_staging_evidence(self):
        text = README.read_text(encoding="utf-8")
        self.assertIn("not staging evidence", text)


if __name__ == "__main__":
    unittest.main()
