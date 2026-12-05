"""Unit tests for the V6-33 dependency and artifact hygiene tool.

The tool is the producer of the weekly dependency review D10 chose, so these
cases pin the parts of it that would otherwise drift silently:

* the two SBOM commands are the real ones — `uv export --format
  cyclonedx1.5` and `npm sbom --sbom-format cyclonedx`, not a paraphrase and
  not the `--sbom-type` flag that does not exist;
* a check that did not run is never reported as a clean result;
* the exception register accepts a finding only when it carries a reason, an
  owner and an expiry date;
* the report carries no credential-shaped value;
* the policy document records the SBOM decision, the retention decision, the
  severity ladder, the exception owner and expiry rule, and says that no
  automatic breaking upgrade is enabled.

Every case runs offline. The subprocess-driven ones use `--offline`, which
records the two network-dependent checks as not-run rather than reaching the
advisory service.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "v6_33"))
sys.path.insert(0, str(ROOT / "src"))

import dependency_hygiene as hygiene  # noqa: E402
from site_gpt.app.core.logging import redact, scrub_text  # noqa: E402

SCRIPT = ROOT / "scripts" / "v6_33" / "dependency_hygiene.py"
POLICY = ROOT / "docs" / "dependency-hygiene-v6.md"
REGISTER = ROOT / "scripts" / "v6_33" / "exceptions.json"

#: Credential shapes that must never appear in a report.
CREDENTIAL_SHAPES = (
    "sk_live_",
    "sk_test_",
    "whsec_",
    "xoxb-",
    "eyJ",
)


class SbomCommandTests(unittest.TestCase):
    """The SBOM commands are the real ones, and the script uses them."""

    def test_the_script_carries_the_real_uv_export_command(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("--format cyclonedx1.5", source)
        self.assertIn("uv export", source)
        self.assertEqual(
            hygiene.UV_SBOM_COMMAND.split()[:2], ["uv", "export"]
        )
        self.assertIn("--format", hygiene.UV_SBOM_COMMAND.split())
        self.assertIn("cyclonedx1.5", hygiene.UV_SBOM_COMMAND.split())

    def test_the_script_carries_the_real_npm_sbom_command(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("--sbom-format cyclonedx", source)
        self.assertEqual(hygiene.NPM_SBOM_COMMAND.split()[:2], ["npm", "sbom"])
        self.assertIn("--sbom-format", hygiene.NPM_SBOM_COMMAND.split())
        self.assertIn("cyclonedx", hygiene.NPM_SBOM_COMMAND.split())

    def test_the_nonexistent_sbom_type_flag_is_not_used(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("--sbom-type", source)

    def test_the_advisory_commands_are_the_real_ones(self):
        self.assertEqual(hygiene.UV_AUDIT_COMMAND, "uv audit")
        self.assertEqual(hygiene.NPM_AUDIT_COMMAND, "npm audit --json")


class DegradedPathTests(unittest.TestCase):
    """A check that did not run is never reported as a clean result."""

    def test_the_offline_run_records_the_network_checks_as_not_run(self):
        with tempfile.TemporaryDirectory() as directory:
            report = hygiene.build_report(
                output=Path(directory),
                exceptions_path=REGISTER,
                offline=True,
            )
        not_run = {entry["id"] for entry in report["not_run"]}
        self.assertIn("python-advisories", not_run)
        self.assertIn("frontend-advisories", not_run)
        for entry in report["not_run"]:
            self.assertTrue(entry["reason"], entry)

    def test_a_missing_check_means_no_clean_result_is_claimed(self):
        with tempfile.TemporaryDirectory() as directory:
            report = hygiene.build_report(
                output=Path(directory),
                exceptions_path=REGISTER,
                offline=True,
            )
        self.assertEqual(report["status"], "incomplete")
        self.assertFalse(report["clean_claimed"])

    def test_the_markdown_refuses_to_claim_a_clean_result(self):
        with tempfile.TemporaryDirectory() as directory:
            report = hygiene.build_report(
                output=Path(directory),
                exceptions_path=REGISTER,
                offline=True,
            )
        markdown = hygiene.render_markdown(report)
        self.assertIn("no clean result is claimed", markdown)
        self.assertIn("Checks that did not run", markdown)

    def test_the_written_markdown_is_the_whole_summary(self):
        # The repository's scrubber bounds a *field*; the summary is a whole
        # document, so it must not be cut short by that bound.
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--offline",
                    "--output",
                    directory,
                    "--exceptions",
                    str(REGISTER),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=300,
                check=True,
            )
            markdown = (Path(directory) / "report.md").read_text(encoding="utf-8")
        self.assertNotIn("… (+", markdown)
        for heading in (
            "# Dependency and artifact hygiene",
            "## Dependency versions",
            "## Advisories",
            "## Licences",
            "## Exceptions",
            "## Checks that did not run",
            "## Severity ladder",
            "## Artifacts",
        ):
            self.assertIn(heading, markdown)

    def test_the_script_carries_the_not_run_and_clean_claimed_paths(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('"not-run"', source)
        self.assertIn('"clean_claimed"', source)

    def test_the_offline_run_exits_zero_because_findings_never_fail_the_build(self):
        with tempfile.TemporaryDirectory() as directory:
            finished = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--offline",
                    "--output",
                    directory,
                    "--exceptions",
                    str(REGISTER),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=300,
            )
            report = json.loads((Path(directory) / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertFalse(report["clean_claimed"])
        self.assertTrue((report["not_run"]), report["not_run"])


class ExceptionRegisterTests(unittest.TestCase):
    """An accepted finding carries a reason, an owner and an expiry date."""

    TODAY = date(2026, 12, 5)

    def _register(self, entries: list[dict]) -> Path:
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False, encoding="utf-8"
        )
        with handle:
            json.dump({"schema_version": 1, "exceptions": entries}, handle)
        return Path(handle.name)

    def _complete(self, **overrides: str) -> dict:
        entry = {
            "id": "GHSA-xxxx-xxxx-xxxx",
            "ecosystem": "npm",
            "package": "example-package",
            "severity": "moderate",
            "reason": "the fix breaks the widget's backward compatibility",
            "owner": "the operator named at the D10 signature",
            "expires": (self.TODAY + timedelta(days=30)).isoformat(),
        }
        entry.update(overrides)
        return entry

    def test_a_complete_entry_is_accepted(self):
        path = self._register([self._complete()])
        result = hygiene.load_exceptions(path, today=self.TODAY)
        self.assertIsNone(result["error"])
        self.assertEqual(len(result["accepted"]), 1)
        self.assertEqual(result["invalid"], [])
        self.assertEqual(result["expired"], [])

    def test_an_entry_missing_a_reason_is_rejected(self):
        entry = self._complete()
        del entry["reason"]
        path = self._register([entry])
        result = hygiene.load_exceptions(path, today=self.TODAY)
        self.assertEqual(result["accepted"], [])
        self.assertEqual(len(result["invalid"]), 1)
        self.assertIn("reason", result["invalid"][0]["error"])

    def test_an_entry_missing_an_owner_is_rejected(self):
        entry = self._complete()
        del entry["owner"]
        path = self._register([entry])
        result = hygiene.load_exceptions(path, today=self.TODAY)
        self.assertEqual(result["accepted"], [])
        self.assertIn("owner", result["invalid"][0]["error"])

    def test_an_entry_missing_an_expiry_is_rejected(self):
        entry = self._complete()
        del entry["expires"]
        path = self._register([entry])
        result = hygiene.load_exceptions(path, today=self.TODAY)
        self.assertEqual(result["accepted"], [])
        self.assertIn("expires", result["invalid"][0]["error"])

    def test_an_expired_entry_accepts_nothing(self):
        path = self._register([self._complete(expires="2026-11-01")])
        result = hygiene.load_exceptions(path, today=self.TODAY)
        self.assertEqual(result["accepted"], [])
        self.assertEqual(len(result["expired"]), 1)
        finding = {"package": "example-package", "advisory_ids": ["GHSA-xxxx-xxxx-xxxx"]}
        self.assertIsNone(hygiene.match_exception(finding, result))

    def test_a_waiver_longer_than_the_maximum_is_rejected(self):
        path = self._register(
            [self._complete(expires=(self.TODAY + timedelta(days=200)).isoformat())]
        )
        result = hygiene.load_exceptions(path, today=self.TODAY)
        self.assertEqual(result["accepted"], [])
        self.assertIn("90-day maximum", result["invalid"][0]["error"])

    def test_an_accepted_entry_matches_its_finding(self):
        path = self._register([self._complete()])
        result = hygiene.load_exceptions(path, today=self.TODAY)
        finding = {"package": "example-package", "advisory_ids": ["GHSA-xxxx-xxxx-xxxx"]}
        matched = hygiene.match_exception(finding, result)
        self.assertIsNotNone(matched)
        self.assertEqual(matched["owner"], "the operator named at the D10 signature")

    def test_an_entry_does_not_match_another_package(self):
        path = self._register([self._complete()])
        result = hygiene.load_exceptions(path, today=self.TODAY)
        finding = {"package": "another-package", "advisory_ids": ["GHSA-xxxx-xxxx-xxxx"]}
        self.assertIsNone(hygiene.match_exception(finding, result))

    def test_an_unusable_register_is_an_error_not_a_silent_acceptance(self):
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False, encoding="utf-8"
        )
        with handle:
            handle.write("{not json")
        result = hygiene.load_exceptions(Path(handle.name), today=self.TODAY)
        self.assertIsNotNone(result["error"])
        self.assertEqual(result["accepted"], [])

    def test_the_committed_register_is_valid(self):
        result = hygiene.load_exceptions(REGISTER, today=self.TODAY)
        self.assertIsNone(result["error"])
        self.assertEqual(result["invalid"], [])
        self.assertEqual(result["expired"], [])

    def test_every_committed_exception_carries_a_reason_an_owner_and_an_expiry(self):
        result = hygiene.load_exceptions(REGISTER, today=self.TODAY)
        self.assertTrue(result["accepted"], "the register holds no live exception")
        for entry in result["accepted"]:
            for field in hygiene.EXCEPTION_FIELDS:
                self.assertTrue(
                    str(entry.get(field) or "").strip(),
                    f"{entry.get('package')} is missing {field}",
                )
            expiry = date.fromisoformat(entry["expires"])
            self.assertGreater(expiry, self.TODAY)
            self.assertLessEqual(
                (expiry - self.TODAY).days,
                hygiene.MAX_EXCEPTION_DAYS,
                "a waiver may not live longer than the maximum",
            )

    def test_the_committed_exception_names_a_real_advisory(self):
        """A waiver that names nothing is a waiver that accepts nothing."""
        result = hygiene.load_exceptions(REGISTER, today=self.TODAY)
        finding = {
            "package": "python-jose",
            "advisory_ids": ["GHSA-3qf3-8w2g-rqmx", "PYSEC-2026-4298"],
            "url": "https://nvd.nist.gov/vuln/detail/CVE-2026-85394",
        }
        self.assertIsNotNone(hygiene.match_exception(finding, result))


class ReportCredentialTests(unittest.TestCase):
    """The report carries no credential-shaped value."""

    def test_the_redactor_removes_a_credential_shaped_value(self):
        payload = {
            "note": "the key is sk_live_abcdef123456",
            "nested": {"password": "hunter2", "list": ["whsec_abcdef123456"]},
        }
        cleaned = hygiene.scrub_report(payload)
        serialised = json.dumps(cleaned)
        for shape in CREDENTIAL_SHAPES:
            self.assertNotIn(shape, serialised)
        self.assertNotIn("hunter2", serialised)

    def test_the_repository_redactor_agrees_with_the_report(self):
        payload = {"note": "bearer abcdef1234567890 and mail a@b.com"}
        cleaned = hygiene.scrub_report(payload)
        self.assertEqual(cleaned, redact(payload))

    def test_a_long_field_is_not_cut_short(self):
        """A report is a document, not a log line.

        The repository's redactor bounds a field at 300 characters. An
        exception's `reason` is the record of a decision, so a bound that cuts
        it short would hide the decision the register exists to keep.
        """
        reason = "because the vulnerable path is unreachable. " * 20
        cleaned = hygiene.scrub_report({"reason": reason})
        self.assertEqual(cleaned["reason"], reason)
        self.assertNotIn("… (+", cleaned["reason"])

    def test_a_sensitive_key_is_still_redacted_in_a_long_document(self):
        payload = {"password": "hunter2", "reason": "x" * 900}
        cleaned = hygiene.scrub_report(payload)
        self.assertEqual(cleaned["password"], "[redacted]")
        self.assertEqual(len(cleaned["reason"]), 900)

    def test_the_written_report_holds_no_credential_shaped_value(self):
        with tempfile.TemporaryDirectory() as directory:
            finished = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--offline",
                    "--output",
                    directory,
                    "--exceptions",
                    str(REGISTER),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=300,
            )
            self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
            written = (Path(directory) / "report.json").read_text(encoding="utf-8")
        for shape in CREDENTIAL_SHAPES:
            self.assertNotIn(shape, written)
        # The repository's own scrubber finds nothing to mask either.
        self.assertEqual(written, scrub_text(written, limit=len(written) + 1))

    def test_the_subprocess_environment_drops_secret_shaped_variables(self):
        import os

        os.environ["V6_33_TEST_TOKEN"] = "s3cret"
        try:
            environment = hygiene.clean_env()
        finally:
            del os.environ["V6_33_TEST_TOKEN"]
        self.assertNotIn("V6_33_TEST_TOKEN", environment)


class SeverityPolicyTests(unittest.TestCase):
    """The ladder the tool applies and the document records are the same."""

    def test_the_ladder_covers_every_severity(self):
        for level in ("critical", "high", "moderate", "low", "unknown"):
            self.assertIn(level, hygiene.SEVERITY_POLICY)
            self.assertIn("triage_within", hygiene.SEVERITY_POLICY[level])
            self.assertIn("resolve_within", hygiene.SEVERITY_POLICY[level])

    def test_an_unknown_severity_is_handled_as_high(self):
        self.assertEqual(hygiene.triage_level("unknown"), "high")
        self.assertEqual(hygiene.triage_level("moderate"), "moderate")

    def test_a_severity_the_tool_does_not_know_is_unknown(self):
        self.assertEqual(hygiene.normalise_severity("catastrophic"), "unknown")
        self.assertEqual(hygiene.normalise_severity(None), "unknown")
        self.assertEqual(hygiene.normalise_severity("medium"), "moderate")

    def test_the_policy_names_an_owner(self):
        self.assertIn("operator", hygiene.SEVERITY_OWNER)


class LicenceVerdictTests(unittest.TestCase):
    """A licence expression is judged by SPDX semantics."""

    def test_a_permissive_licence_is_acceptable(self):
        acceptable, _ = hygiene.licence_verdict("MIT")
        self.assertTrue(acceptable)
        acceptable, _ = hygiene.licence_verdict("Apache-2.0")
        self.assertTrue(acceptable)

    def test_one_acceptable_branch_of_an_or_is_enough(self):
        acceptable, _ = hygiene.licence_verdict("Apache-2.0 OR MIT")
        self.assertTrue(acceptable)
        acceptable, _ = hygiene.licence_verdict("MPL-1.1 OR GPL-2.0-only OR LGPL-2.1-or-later")
        self.assertFalse(acceptable)

    def test_every_branch_of_an_and_has_to_be_acceptable(self):
        acceptable, _ = hygiene.licence_verdict("MPL-2.0 AND (Apache-2.0 OR MIT)")
        self.assertFalse(acceptable)
        acceptable, _ = hygiene.licence_verdict("BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0")
        self.assertTrue(acceptable)

    def test_an_unknown_or_missing_licence_needs_review(self):
        acceptable, _ = hygiene.licence_verdict("")
        self.assertFalse(acceptable)
        acceptable, _ = hygiene.licence_verdict("UNKNOWN")
        self.assertFalse(acceptable)
        acceptable, _ = hygiene.licence_verdict("Some Licence Nobody Wrote Down")
        self.assertFalse(acceptable)


class AuditParserTests(unittest.TestCase):
    """The `uv audit` report is parsed into one finding per advisory."""

    SAMPLE = """Resolved 135 packages in 4ms
Found 3 known vulnerabilities in 2 packages

Vulnerabilities:

aiohttp 3.13.5 has 2 known vulnerabilities:

- GHSA-24c4-3p7v-29cm: AIOHTTP: Base64 multipart parts bypass client_max_size

  Fixed in: 3.14.4

  Advisory information: https://nvd.nist.gov/vuln/detail/CVE-2026-128127

- PYSEC-2026-4175: AIOHTTP: Base64 multipart parts bypass client_max_size

  Fixed in: 3.14.4

  Advisory information: https://access.redhat.com/errata/RHSA-2026:30087

idna 3.14 has 1 known vulnerability:

- GHSA-abc-def-ghi: idna: something

  No fix versions available

  Advisory information: https://nvd.nist.gov/vuln/detail/CVE-2026-1

Adverse statuses:

- langchain-community is archived
"""

    def test_the_package_headers_and_the_advisories_are_read(self):
        findings = hygiene.parse_uv_audit(self.SAMPLE)
        self.assertEqual(len(findings), 3)
        self.assertEqual(findings[0]["package"], "aiohttp")
        self.assertEqual(findings[0]["version"], "3.13.5")
        self.assertEqual(findings[0]["advisory_ids"], ["GHSA-24c4-3p7v-29cm"])
        self.assertEqual(findings[0]["fixed_in"], "3.14.4")

    def test_a_missing_fix_is_read_as_no_fix(self):
        findings = hygiene.parse_uv_audit(self.SAMPLE)
        self.assertEqual(findings[-1]["fixed_in"], None)

    def test_the_adverse_status_section_is_not_read_as_a_finding(self):
        findings = hygiene.parse_uv_audit(self.SAMPLE)
        self.assertNotIn(
            "langchain-community", {finding["package"] for finding in findings}
        )


class AutomaticUpgradeTests(unittest.TestCase):
    """No automatic breaking upgrade is enabled, and the tool re-checks it."""

    def test_the_repository_has_no_merging_dependency_configuration(self):
        result = hygiene.scan_automatic_upgrades()
        self.assertFalse(result["automatic_upgrade_enabled"], result)
        self.assertEqual(result["merging_configurations"], [])
        self.assertEqual(result["workflow_markers"], [])

    def test_no_workflow_carries_an_auto_merge_step(self):
        workflows = ROOT / ".github" / "workflows"
        if not workflows.is_dir():
            self.skipTest("this checkout has no workflow directory")
        for path in sorted(workflows.glob("*.y*ml")):
            text = path.read_text(encoding="utf-8").lower()
            for marker in ("auto-merge", "automerge", "auto-bump"):
                self.assertNotIn(marker, text, f"{path.name} contains {marker}")


class PolicyDocumentTests(unittest.TestCase):
    """The written policy records the decisions V6-33 asks for."""

    @classmethod
    def setUpClass(cls):
        cls.text = POLICY.read_text(encoding="utf-8")
        cls.lower = cls.text.lower()

    def test_the_document_exists(self):
        self.assertTrue(POLICY.is_file())

    def test_the_sbom_decision_is_recorded(self):
        self.assertIn("uv export --format cyclonedx1.5", self.text)
        self.assertIn("npm sbom --sbom-format cyclonedx", self.text)
        self.assertIn("SBOM", self.text)
        self.assertIn("emitted", self.lower)

    def test_the_retention_decision_is_recorded(self):
        self.assertIn("90 days", self.text)
        self.assertIn("retention-days: 90", self.text)
        self.assertIn("retention", self.lower)

    def test_the_severity_ladder_is_recorded(self):
        for level in ("critical", "high", "moderate", "low"):
            self.assertIn(f"`{level}`", self.text)
        self.assertIn("severity ladder", self.lower)
        self.assertIn("24 hours", self.text)

    def test_the_exception_owner_and_expiry_rule_are_recorded(self):
        self.assertIn("exception", self.lower)
        self.assertIn("owner", self.lower)
        self.assertIn("expires", self.lower)
        self.assertIn("no permanent waivers", self.lower)
        self.assertIn("reason", self.lower)

    def test_the_document_names_the_owner_the_repository_records(self):
        self.assertIn("repository owner", self.lower)
        self.assertIn("single approver", self.lower)

    def test_the_document_states_that_no_automatic_breaking_upgrade_is_enabled(self):
        self.assertIn("auto-merge", self.lower)
        self.assertIn("auto-bump", self.lower)
        self.assertIn("no automatic breaking upgrade", self.lower)
        self.assertIn("dependabot", self.lower)
        self.assertIn("renovate", self.lower)

    def test_the_document_points_at_the_tool_and_the_register(self):
        self.assertIn("scripts/v6_33/dependency_hygiene.py", self.text)
        self.assertIn("scripts/v6_33/exceptions.json", self.text)

    def test_the_document_does_not_claim_a_gate_was_signed(self):
        self.assertIn("stays unticked", self.lower)


if __name__ == "__main__":
    unittest.main()
