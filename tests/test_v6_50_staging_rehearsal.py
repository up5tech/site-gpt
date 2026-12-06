"""V6-50: the staging rehearsal's shape, pinned without a staging environment.

The rehearsal itself is an explicit run against a managed staging deployment
that does not exist yet, so this module never needs one. It pins the things
that would otherwise only be true because somebody read the script once:

* the checklist is complete and stable — the plan's journey items are each a
  step, and the four steps only a person can observe are declared as such
  rather than being quietly dropped;
* the run **refuses** without an explicit staging confirmation, without an API
  origin and on a non-reserved email domain, so it cannot be pointed at
  production by accident and cannot reach a real inbox;
* a step that could not run is **blocked**, never a pass, and the verdict
  follows the steps rather than the runner's mood;
* the billing rule holds: a Track A rehearsal that finds billing **enabled**
  fails and makes no call that could reach Stripe;
* the operator's record is an *attestation*: a missing entry is blocked, a
  `fail` entry is a failure, and the report labels it as attested;
* the evidence carries no credential — not the bearer token, not the account
  password, not the operator token — and no card field exists in the script;
* the checklist page states that the run has not happened and leaves its
  sign-off block unsigned.

Every case runs offline and needs no server.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "v6_50" / "rehearse_staging.py"
README = ROOT / "scripts" / "v6_50" / "README.md"
EXAMPLE = ROOT / "scripts" / "v6_50" / "operator_evidence.example.json"
CHECKLIST = ROOT / "docs" / "staging-rehearsal-v6.md"


def load_script():
    """The rehearsal module, imported without running it."""
    spec = importlib.util.spec_from_file_location("v6_50_rehearse", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    # The module has to be in `sys.modules` before it is executed: its
    # dataclasses resolve their own module namespace while they are built.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rehearse = load_script()


class FakeClient:
    """A client that answers from a table and records every request."""

    def __init__(self, answers: dict[str, tuple[int, str]] | None = None):
        self.answers = answers or {}
        self.calls: list[tuple[str, str, object]] = []

    def request(self, method, path, *, body=None, headers=None, timeout=None):
        self.calls.append((method, path, body))
        for (wanted_method, wanted_path), (status, payload) in self.answers.items():
            if wanted_method == method and path.startswith(wanted_path):
                return rehearse.Response(
                    status, {"Content-Type": "application/json"}, payload
                )
        return rehearse.Response(404, {"Content-Type": "application/json"}, "{}")


def make_config(**overrides):
    """A configuration for the tests; nothing here reaches the network."""
    defaults = {
        "api_url": "https://staging.example.test",
        "base_url": "https://staging.example.test",
        "ops_token": "ops-token-value",
        "track": "A",
        "email_domain": "rehearsal.example.test",
        "site_url": "https://rehearsal.example.test",
        "password": "Rehearsal-Password-1",
        "company_name": "Rehearsal Co",
        "operator_evidence_path": None,
        # The tests never wait for a real crawl; a few seconds is enough to
        # prove the wait happened.
        "content_timeout": 3.0,
    }
    defaults.update(overrides)
    return rehearse.Config(**defaults)


def make_rehearsal(client=None, **state):
    """A rehearsal whose every origin is answered by a fake client."""
    fake = client if client is not None else FakeClient()
    rehearsal = rehearse.Rehearsal(
        config=make_config(),
        client=fake,
        client_factory=lambda _url: fake,
    )
    rehearsal.state.update(state)
    return rehearsal


class ChecklistTests(unittest.TestCase):
    """The checklist covers the plan's journey and declares its own limits."""

    def test_every_plan_step_is_present(self):
        ids = {step.id for step in rehearse.STEPS}
        for expected in (
            "environment-identity",
            "health-live",
            "health-ready",
            "health-contract",
            "public-config",
            "public-shell",
            "register",
            "login",
            "tenant-current",
            "website-create",
            "settings-roundtrip",
            "ingest-accepted",
            "chat-answer",
            "widget-asset",
            "widget-config",
            "session-token",
            "privacy-export",
            "retention-preview",
            "privacy-erasure",
            "ops-status",
            "billing-off",
            "platform-off",
        ):
            self.assertIn(expected, ids)

    def test_the_four_manual_steps_are_declared_as_operator_steps(self):
        operator = [step.id for step in rehearse.STEPS if step.kind == "operator"]
        self.assertEqual(list(rehearse.OPERATOR_STEP_IDS), operator)
        self.assertEqual(
            sorted(operator),
            sorted(
                ["worker-restart-retry", "alerting-injection", "restore", "rollback"]
            ),
        )

    def test_the_step_ids_are_unique(self):
        ids = [step.id for step in rehearse.STEPS]
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_step_states_an_expected_result(self):
        for step in rehearse.STEPS:
            self.assertTrue(step.expected.strip(), f"{step.id} has no expected result")
            self.assertTrue(step.title.strip(), f"{step.id} has no title")

    def test_every_machine_step_is_callable(self):
        for step in rehearse.STEPS:
            if step.kind == "machine":
                self.assertIsNotNone(step.run, f"{step.id} has no runner")


class RefusalTests(unittest.TestCase):
    """The run refuses before it starts when the target is not staging."""

    def test_a_staging_confirmation_is_required(self):
        with self.assertRaises(rehearse.RehearsalRefusal):
            rehearse.require_staging_confirmation(None)
        with self.assertRaises(rehearse.RehearsalRefusal):
            rehearse.require_staging_confirmation("production")
        self.assertEqual(
            rehearse.require_staging_confirmation("staging"), "staging"
        )

    def test_a_real_email_domain_is_refused(self):
        with self.assertRaises(rehearse.RehearsalRefusal):
            rehearse.require_reserved_email_domain("acme.com")
        self.assertEqual(
            rehearse.require_reserved_email_domain("Rehearsal.Example.Test"),
            "rehearsal.example.test",
        )

    def test_the_script_exits_two_without_a_confirmation(self):
        finished = subprocess.run(
            [sys.executable, str(SCRIPT)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(finished.returncode, 2, finished.stdout + finished.stderr)
        self.assertIn("V6_50_CONFIRM", finished.stderr)

    def test_the_script_exits_two_without_an_api_url(self):
        finished = subprocess.run(
            [sys.executable, str(SCRIPT)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=120,
            env={"V6_50_CONFIRM": "staging", "PATH": "/usr/bin:/bin"},
        )
        self.assertEqual(finished.returncode, 2, finished.stdout + finished.stderr)
        self.assertIn("V6_50_API_URL", finished.stderr)

    def test_a_missing_operator_evidence_file_is_a_refusal(self):
        with self.assertRaises(rehearse.RehearsalRefusal):
            rehearse.load_operator_evidence("scripts/v6_50/does-not-exist.json")


class StepBehaviourTests(unittest.TestCase):
    """Each step reports a status; none of them raises."""

    def test_no_step_raises_against_a_hostile_environment(self):
        rehearsal = make_rehearsal()
        for step in rehearse.STEPS:
            if step.kind != "machine":
                continue
            status, observed, detail = step.run(rehearsal)
            self.assertIn(
                status,
                {rehearse.PASS, rehearse.FAIL, rehearse.WARN, rehearse.BLOCKED},
                f"{step.id} returned {status!r}",
            )
            self.assertTrue(observed, f"{step.id} observed nothing")

    def test_the_billing_step_fails_and_never_starts_a_checkout(self):
        client = FakeClient(
            {("GET", "/api/billing/status"): (200, '{"enabled": true}')}
        )
        rehearsal = make_rehearsal(client, token="a-token")
        step = next(s for s in rehearse.STEPS if s.id == "billing-off")
        status, observed, detail = step.run(rehearsal)
        self.assertEqual(status, rehearse.FAIL)
        self.assertIn("enabled", observed)
        posted = [path for method, path, _ in client.calls if method == "POST"]
        self.assertNotIn(
            "/api/billing/checkout",
            posted,
            "a checkout call would reach Stripe; the run must stop before it",
        )

    def test_the_billing_step_passes_when_billing_is_off(self):
        client = FakeClient(
            {
                ("GET", "/api/billing/status"): (200, '{"enabled": false}'),
                ("GET", "/api/billing/subscription"): (404, "{}"),
                ("POST", "/api/billing/checkout"): (404, "{}"),
            }
        )
        rehearsal = make_rehearsal(client, token="a-token")
        step = next(s for s in rehearse.STEPS if s.id == "billing-off")
        status, observed, _ = step.run(rehearsal)
        self.assertEqual(status, rehearse.PASS, observed)

    def test_the_platform_step_fails_when_a_route_answers(self):
        client = FakeClient({("GET", "/api/platform/session"): (200, "{}")})
        rehearsal = make_rehearsal(client)
        step = next(s for s in rehearse.STEPS if s.id == "platform-off")
        status, observed, _ = step.run(rehearsal)
        self.assertEqual(status, rehearse.FAIL)
        self.assertIn("/api/platform/session", observed)

    def test_a_missing_prerequisite_blocks_the_step_instead_of_failing_it(self):
        rehearsal = make_rehearsal()
        step = next(s for s in rehearse.STEPS if s.id == "website-create")
        status, observed, detail = step.run(rehearsal)
        self.assertEqual(status, rehearse.BLOCKED)
        self.assertIn("sign-in", detail)


class OperatorEvidenceTests(unittest.TestCase):
    """The operator's record is an attestation, never a machine-verified pass."""

    def _step(self):
        return next(s for s in rehearse.STEPS if s.id == "restore")

    def test_a_missing_entry_is_blocked(self):
        result = rehearse.operator_step_result(self._step(), {})
        self.assertEqual(result.status, rehearse.BLOCKED)

    def test_a_record_without_an_operator_is_blocked(self):
        evidence = {
            "steps": {"restore": {"status": "pass", "observed": "the restore ran"}}
        }
        result = rehearse.operator_step_result(self._step(), evidence)
        self.assertEqual(result.status, rehearse.BLOCKED)

    def test_a_record_without_an_observation_is_blocked(self):
        evidence = {
            "operator": "A Person",
            "steps": {"restore": {"status": "pass"}},
        }
        result = rehearse.operator_step_result(self._step(), evidence)
        self.assertEqual(result.status, rehearse.BLOCKED)

    def test_a_failed_record_is_a_failure(self):
        evidence = {
            "operator": "A Person",
            "steps": {"restore": {"status": "fail", "observed": "the row counts did not match"}},
        }
        result = rehearse.operator_step_result(self._step(), evidence)
        self.assertEqual(result.status, rehearse.FAIL)

    def test_a_good_record_is_attested_and_says_so(self):
        evidence = {
            "operator": "A Person",
            "steps": {
                "restore": {
                    "status": "pass",
                    "observed": "the restore recovered the day's point in 42 s",
                    "evidence": "ticket-1",
                }
            },
        }
        result = rehearse.operator_step_result(self._step(), evidence)
        self.assertEqual(result.status, rehearse.ATTESTED)
        self.assertIn("A Person", result.detail)
        self.assertIn("ticket-1", result.detail)

    def test_the_example_file_names_the_four_steps(self):
        payload = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        self.assertEqual(
            sorted(payload["steps"]), sorted(rehearse.OPERATOR_STEP_IDS)
        )


class VerdictTests(unittest.TestCase):
    """The verdict follows the recorded steps."""

    def _rehearsal_with(self, *statuses):
        rehearsal = make_rehearsal()
        for index, status in enumerate(statuses):
            rehearsal.record(
                rehearse.StepResult(
                    id=f"step-{index}",
                    title="t",
                    expected="e",
                    status=status,
                    observed="o",
                )
            )
        return rehearsal

    def test_a_failure_fails_the_verdict(self):
        verdict = self._rehearsal_with(rehearse.PASS, rehearse.FAIL).finish()
        self.assertEqual(verdict.status, rehearse.FAIL)
        self.assertIn("step-1", verdict.detail)

    def test_a_blocked_step_blocks_the_verdict(self):
        verdict = self._rehearsal_with(rehearse.PASS, rehearse.BLOCKED).finish()
        self.assertEqual(verdict.status, rehearse.BLOCKED)

    def test_only_a_clean_run_passes(self):
        verdict = self._rehearsal_with(
            rehearse.PASS, rehearse.ATTESTED, rehearse.WARN
        ).finish()
        self.assertEqual(verdict.status, rehearse.PASS)

    def test_a_warning_alone_does_not_block_the_verdict(self):
        verdict = self._rehearsal_with(rehearse.PASS, rehearse.WARN).finish()
        self.assertEqual(verdict.status, rehearse.PASS)


class ReportTests(unittest.TestCase):
    """The evidence document records the run and carries no credential."""

    def _report(self):
        rehearsal = make_rehearsal(
            token="the-bearer-token-value",
            company_name="Rehearsal Co",
            website_id="11111111-2222-3333-4444-555555555555",
        )
        rehearsal.record(
            rehearse.StepResult(
                id="register",
                title="Registration",
                expected="200",
                status=rehearse.PASS,
                observed="200",
            )
        )
        rehearsal.record(rehearsal.finish())
        return rehearse.build_report(rehearsal, {"operator": "A Person"})

    def test_the_report_carries_the_environment_and_the_operator(self):
        report = self._report()
        self.assertEqual(report["task"], "V6-50")
        self.assertEqual(report["environment"]["api_url"], "https://staging.example.test")
        self.assertEqual(report["environment"]["track"], "A")
        self.assertEqual(report["operator_evidence"]["operator"], "A Person")

    def test_the_report_carries_no_credential(self):
        report = self._report()
        serialized = json.dumps(report)
        self.assertNotIn("the-bearer-token-value", serialized)
        self.assertNotIn("Rehearsal-Password-1", serialized)
        self.assertNotIn("ops-token-value", serialized)

    def test_the_report_counts_every_step(self):
        report = self._report()
        # The verdict is the summary of the run, not a step of it: it is in the
        # document, but the counts describe the checklist.
        self.assertEqual(report["summary"]["total"], len(report["steps"]) - 1)
        self.assertEqual(report["steps"][-1]["id"], "verdict")
        self.assertIn(report["summary"]["verdict"], {"pass", "fail", "blocked"})

    def test_the_markdown_rendering_carries_no_credential(self):
        report = self._report()
        rendered = rehearse.render_markdown(report)
        self.assertNotIn("the-bearer-token-value", rendered)
        self.assertIn("V6-50 staging rehearsal", rendered)


class NoCardTests(unittest.TestCase):
    """The rehearsal has no card field and never sends one."""

    def test_the_script_has_no_card_field(self):
        source = SCRIPT.read_text(encoding="utf-8").lower()
        for field in ("card_number", "cardnumber", "cvc", "card number"):
            self.assertNotIn(field, source)

    def test_the_only_billing_write_is_the_checkout_probe(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("/api/billing/checkout", source)
        # The checkout call is guarded by the status read above it.
        self.assertLess(
            source.index("/api/billing/status"),
            source.index("/api/billing/checkout"),
            "the checkout call must come after the status read",
        )


class PreFlightModeTests(unittest.TestCase):
    """A pre-flight defers the operator steps; it never attests them."""

    def test_the_operator_steps_are_deferred_in_a_preflight(self):
        evidence = {
            "operator": "A Person",
            "steps": {
                "restore": {"status": "pass", "observed": "the restore ran"},
            },
        }
        step = next(s for s in rehearse.STEPS if s.id == "restore")
        result = rehearse.operator_step_result(step, evidence, preflight=True)
        self.assertEqual(result.status, rehearse.DEFERRED)
        self.assertIn("operator", result.detail)

    def test_a_deferred_step_does_not_block_the_verdict(self):
        rehearsal = make_rehearsal()
        rehearsal.record(
            rehearse.StepResult(
                id="restore",
                title="t",
                expected="e",
                status=rehearse.DEFERRED,
                observed="not exercised",
            )
        )
        verdict = rehearsal.finish()
        self.assertEqual(verdict.status, rehearse.PASS)

    def test_the_report_records_the_mode(self):
        rehearsal = make_rehearsal()
        rehearsal.record(
            rehearse.StepResult(
                id="register",
                title="t",
                expected="e",
                status=rehearse.PASS,
                observed="o",
            )
        )
        rehearsal.record(rehearsal.finish())
        report = rehearse.build_report(rehearsal, {})
        self.assertEqual(report["mode"], "staging")

    def test_a_preflight_report_says_it_is_not_staging_evidence(self):
        rehearsal = rehearse.Rehearsal(
            config=make_config(), client=FakeClient(), client_factory=lambda _u: FakeClient()
        )
        rehearsal.config.preflight = True
        rehearsal.record(
            rehearse.StepResult(
                id="register",
                title="t",
                expected="e",
                status=rehearse.PASS,
                observed="o",
            )
        )
        rehearsal.record(rehearsal.finish())
        report = rehearse.build_report(rehearsal, {})
        self.assertEqual(report["mode"], "pre-flight")
        rendered = rehearse.render_markdown(report)
        self.assertIn("not staging evidence", rendered)
        self.assertIn("deferred", rendered)


class ContentWaitTests(unittest.TestCase):
    """The chat step waits for the crawl to land before it asks."""

    def test_the_wait_returns_the_document_count_and_the_wait(self):
        class CountingClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def request(self, method, path, *, body=None, headers=None, timeout=None):
                if path.startswith("/api/documents/"):
                    self.calls += 1
                    total = 0 if self.calls < 3 else 2
                    return rehearse.Response(
                        200,
                        {"Content-Type": "application/json"},
                        json.dumps({"total": total, "items": []}),
                    )
                return super().request(
                    method, path, body=body, headers=headers, timeout=timeout
                )

        client = CountingClient()
        rehearsal = make_rehearsal(client, token="a-token")
        rehearsal.config.content_timeout = 30.0
        pages, waited = rehearse._wait_for_content(
            rehearsal, "11111111-1111-1111-1111-111111111111"
        )
        self.assertEqual(pages, 2)
        self.assertGreaterEqual(client.calls, 3)
        self.assertGreaterEqual(waited, 0.0)

    def test_the_wait_gives_up_when_no_document_lands(self):
        client = FakeClient()
        rehearsal = make_rehearsal(client, token="a-token")
        rehearsal.config.content_timeout = 0.0
        documents, waited = rehearse._wait_for_content(
            rehearsal, "11111111-1111-1111-1111-111111111111"
        )
        self.assertEqual(documents, 0)

    def test_the_chat_step_reports_the_landing(self):
        client = FakeClient(
            {
                ("POST", "/api/chat"): (
                    200,
                    json.dumps(
                        {"answer": "an answer", "sources": [{"url": "https://example.com"}]}
                    ),
                ),
                ("GET", "/api/documents/"): (
                    200,
                    json.dumps({"total": 1, "items": []}),
                ),
            }
        )
        rehearsal = make_rehearsal(
            client,
            token="a-token",
            website_id="11111111-1111-1111-1111-111111111111",
            session_id="v6-50-test",
            session_token="a-session-token",
        )
        step = next(s for s in rehearse.STEPS if s.id == "chat-answer")
        status, observed, _ = step.run(rehearsal)
        self.assertEqual(status, rehearse.PASS, observed)
        self.assertIn("1 document(s)", observed)
        self.assertIn("citation", observed)


class ChecklistPageTests(unittest.TestCase):
    """The page states the expected results and does not claim a run."""

    def test_the_page_lists_every_step(self):
        text = CHECKLIST.read_text(encoding="utf-8")
        for step in rehearse.STEPS:
            self.assertIn(step.id, text, f"{step.id} is missing from the checklist")

    def test_the_page_states_the_run_has_not_happened(self):
        text = CHECKLIST.read_text(encoding="utf-8")
        self.assertIn("has not happened", text)
        self.assertIn("unticked", text)

    def test_the_sign_off_block_is_unsigned(self):
        text = CHECKLIST.read_text(encoding="utf-8")
        self.assertIn("deliberately unsigned", text)
        self.assertIn("| Decision (GO / NO-GO) | — |", text)

    def test_the_page_states_the_three_rules(self):
        text = CHECKLIST.read_text(encoding="utf-8")
        self.assertIn("No customer data", text)
        self.assertIn("No live card", text)
        self.assertIn("Blocked is not passed", text)

    def test_the_readme_documents_the_environment_and_the_exit_codes(self):
        text = README.read_text(encoding="utf-8")
        self.assertIn("V6_50_CONFIRM", text)
        self.assertIn("V6_50_API_URL", text)
        self.assertIn("Exit codes", text)


if __name__ == "__main__":
    unittest.main()
