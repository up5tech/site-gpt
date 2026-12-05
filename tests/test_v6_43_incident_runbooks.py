"""V6-41 and V6-43: the customer-facing and operator content must match the code.

V6-41 publishes a privacy notice, support details, subprocessors and retention
language; V6-43 writes the operator's incident, rollback and recovery runbooks.
Both are documents a customer or an operator will act on, so a sentence that
outruns the implementation is a defect, not a wording preference.

This module pins the parts that can be checked mechanically:

* the facts the content asserts are the facts the code and the recorded decisions
  hold (the support contact and its window, the retention defaults, the RPO/RTO
  figures, the audit and delivery retention windows);
* the content makes no claim the product cannot back (no certification, no
  second factor, no uptime guarantee, no price, no paid billing, no
  platform-console access for a tenant);
* every incident scenario the V6-43 bullet names has an entry, and each entry
  names a diagnosis command and a verification step;
* the runbook keeps the two rules that are easy to lose in an edit — no
  `alembic downgrade` as a rollback path, and the operator-grant and job-replay
  tools invoked the way the code requires;
* the sign-off and tabletop blocks stay **unsigned and unheld**, because the
  approval and the rehearsal are human acts.

It runs with no network, no database and no provider.
"""

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PRIVACY = REPO_ROOT / "docs" / "privacy-and-support-v6.md"
INCIDENT = REPO_ROOT / "docs" / "incident-runbook-v6.md"

# The support facts D11 approved. Written out here rather than imported from a
# module, because the document is the claim and the test is the check.
SUPPORT_EMAIL = "tdhungit@gmail.com"
SUPPORT_HOURS = "09:00–17:00 ICT"
SUPPORT_ACK = "one business day"


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class PrivacyAndSupportContentTests(unittest.TestCase):
    """V6-41 — the publishable content and the facts behind it."""

    def setUp(self) -> None:
        self.text = read(PRIVACY)

    def test_support_contact_matches_d11(self) -> None:
        self.assertIn(SUPPORT_EMAIL, self.text)
        self.assertIn(SUPPORT_HOURS, self.text)
        self.assertIn(SUPPORT_ACK, self.text)
        # D11 promised no resolution commitment and no deputy; the copy must
        # not quietly drop either.
        self.assertIn("no resolution", self.text.lower())

    def test_objectives_and_retention_windows_are_stated(self) -> None:
        for needle in ("RPO 24h", "RTO 8h", "30 days", "one year"):
            self.assertIn(needle, self.text, f"missing {needle!r}")

    def test_retention_default_is_the_shipped_default(self) -> None:
        # `retention_days` ships as "0" — nothing is deleted on a timer unless
        # a tenant sets a policy. The notice must say so rather than implying a
        # default window that does not exist.
        self.assertIn('"retention_days"', self.text)
        self.assertRegex(self.text, r"default is `0`")

    def test_audit_and_delivery_retention_are_named(self) -> None:
        self.assertIn("AUDIT_RETENTION_DAYS", self.text)
        self.assertIn("DELIVERY_RETENTION_DAYS", self.text)

    def test_no_forbidden_claims(self) -> None:
        """The claims the product cannot back, as a scan of the published text.

        The document discusses these subjects in order to deny them, so the
        check runs against the **publishable sections only** (§1–§4). The
        section that lists what is *not* claimed (§5) is deliberately excluded
        — it names each forbidden claim in order to forbid it, and a rule that
        flagged its own prohibition table would be useless.
        """
        publishable = self.text.split("## 5. Claims this product does not make")[0]
        forbidden = (
            r"\bwe are (?:SOC ?2|ISO ?27001|HIPAA|GDPR)[- ]?(?:certified|compliant)\b",
            r"\b(?:SOC ?2 Type II|ISO ?27001) certified\b",
            r"\bGDPR[- ]compliant\b",
            r"\bHIPAA[- ]compliant\b",
            r"\buptime guarantee\b",
            r"\bguaranteed uptime\b",
            r"\bSLA of\b",
            r"\b\d{2,3}% uptime guaranteed\b",
            r"\bwe (?:offer|provide) multi[- ]factor authentication\b",
            r"\bMFA is (?:enabled|supported|available)\b",
            r"\bsingle sign[- ]on is available\b",
            r"\bstarting at \$",
            r"\bplans start at\b",
            r"\bsubscribe for \$",
        )
        for pattern in forbidden:
            with self.subTest(pattern=pattern):
                self.assertIsNone(
                    re.search(pattern, publishable, re.IGNORECASE),
                    f"a forbidden claim matches {pattern!r}",
                )

    def test_forbidden_claims_are_listed_as_not_claimed(self) -> None:
        """The §5 table must name the claims it forbids, so the denial is
        visible rather than implied."""
        table = self.text.split("## 5. Claims this product does not make")[1]
        for subject in ("certification", "second factor", "uptime", "price", "billing"):
            with self.subTest(subject=subject):
                self.assertIn(subject, table.lower())

    def test_no_price_or_paid_billing_claim(self) -> None:
        # Track A: the catalog is empty and billing is off (D1). The document
        # may say so, but must not quote a price or describe a checkout.
        self.assertNotRegex(self.text, r"\$\d")
        self.assertNotRegex(self.text, r"(?i)\bper month\b")
        self.assertNotRegex(self.text, r"(?i)\bfree trial\b")

    def test_track_b_is_marked_absent(self) -> None:
        # Stripe and the platform console are absent for this launch (D1/D5).
        self.assertRegex(self.text, r"(?i)stripe[^.\n]*\bno\b")
        self.assertRegex(self.text, r"(?i)platform console[^.\n]*\bno\b|PLATFORM_CONSOLE_ENABLED=false")

    def test_support_address_reaches_the_public_shell(self) -> None:
        """The address is an operator setting served to the public shell."""
        self.assertIn("GET /api/public/config", self.text)
        self.assertIn("support_contact_email", self.text)
        self.assertIn("PublicLayout", self.text)
        # The end-to-end check must be described, not just asserted.
        self.assertIn("mailto:", self.text)

    def test_privacy_owner_is_named(self) -> None:
        self.assertIn("privacy owner", self.text.lower())
        self.assertIn("Jacky", self.text)

    def test_backup_deletion_caveat_is_stated(self) -> None:
        # The difference between "deleted" and "no longer recoverable".
        self.assertRegex(self.text, r"(?i)backup")

    def test_sign_off_block_is_unsigned(self) -> None:
        """The approval is the owner's act; the table must stay open."""
        self.assertIn("Sign-off block", self.text)
        self.assertRegex(self.text, r"(?i)unsigned")
        # No filled-in approver date: every row's approver cell is an em dash.
        block = self.text.split("### Sign-off block")[1]
        for line in block.splitlines():
            if line.startswith("| ") and line.count("|") >= 5 and "---" not in line:
                cells = [cell.strip() for cell in line.strip("|").split("|")]
                if len(cells) >= 4 and cells[0] and cells[0] != "Item":
                    self.assertIn("—", cells[1], f"row {cells[0]!r} names an approver")

    def test_no_unapproved_vendor_is_named_as_a_subprocessor(self) -> None:
        """Only the providers the code actually talks to may be listed."""
        for provider in ("OpenAI", "SMTP", "Google Drive", "YouTube", "Notion"):
            self.assertIn(provider, self.text)
        # A subprocessor table that names nobody else.
        self.assertNotIn("Datadog", self.text)
        self.assertNotIn("Segment", self.text)


class IncidentRunbookTests(unittest.TestCase):
    """V6-43 — the operator's runbook covers what the plan asks for."""

    def setUp(self) -> None:
        self.text = read(INCIDENT)

    def test_every_named_scenario_has_an_entry(self) -> None:
        """The V6-43 bullet names these scenarios; each needs its own heading."""
        required = {
            "api outage": r"(?i)## .*api outage",
            "db outage": r"(?i)## .*database outage",
            "redis outage": r"(?i)## .*redis outage",
            "worker backlog": r"(?i)## .*worker backlog",
            "provider outage/cost anomaly": r"(?i)cost anomal",
            "credential compromise": r"(?i)credential compromise",
            "data incident": r"(?i)## .*data incident",
            "bad migration": r"(?i)bad migration",
            "upload issue": r"(?i)upload issue",
        }
        for label, pattern in required.items():
            with self.subTest(scenario=label):
                self.assertRegex(self.text, pattern)

    def test_each_scenario_names_diagnosis_and_verification(self) -> None:
        """Every scenario is diagnosis → action → verification → escalation.

        The runbook has nine incident scenarios (API, database, Redis, worker
        backlog, data, provider/cost, bad migration, upload, and the rollback
        section), so each marker appears at least eight times.
        """
        self.assertGreaterEqual(self.text.count("**Diagnosis.**"), 8)
        self.assertGreaterEqual(self.text.count("**Verification.**"), 8)
        self.assertGreaterEqual(self.text.count("**Action.**"), 8)
        self.assertGreaterEqual(self.text.count("**Escalation.**"), 6)

    def test_diagnosis_sections_carry_commands(self) -> None:
        """A diagnosis that is prose is not a diagnosis."""
        self.assertRegex(self.text, r"(?i)```bash[\s\S]*?curl")
        self.assertIn("ops_status.py", self.text)

    def test_rollback_rule_never_downgrades(self) -> None:
        self.assertRegex(self.text, r"(?i)alembic downgrade")
        self.assertRegex(self.text, r"(?i)not the rollback path|do not run `alembic downgrade`")

    def test_replay_tools_are_invoked_as_the_code_requires(self) -> None:
        """`--actor` is required for a job replay; `--reason` for a recipient."""
        self.assertRegex(self.text, r"jobs\.py replay[^\n]*--actor")
        # The recipient replay is written across a shell line continuation, so
        # the flag may sit on the following line.
        self.assertRegex(
            self.text,
            r"jobs\.py replay-recipient(?:[^\n]*\n[^\n]*)?--actor",
        )
        self.assertRegex(
            self.text,
            r"jobs\.py replay-recipient(?:[^\n]*\n[^\n]*)?--reason",
        )

    def test_operator_grant_is_revoked_out_of_band(self) -> None:
        self.assertIn("platform_owner.py revoke", self.text)
        self.assertRegex(self.text, r"(?i)out of band|no HTTP route")

    def test_stripe_incident_is_out_of_scope_for_track_a(self) -> None:
        self.assertRegex(self.text, r"(?i)stripe")
        self.assertRegex(self.text, r"(?i)out of scope for this launch")
        # It must not be walked as part of the Track A tabletop.
        self.assertRegex(
            self.text,
            r"(?i)must not be rehearsed\s+as part of the\s+Track A\s+tabletop",
        )

    def test_support_and_privacy_owners_are_named(self) -> None:
        self.assertIn(SUPPORT_EMAIL, self.text)
        self.assertIn(SUPPORT_HOURS, self.text)
        self.assertIn("Jacky", self.text)

    def test_rpo_rto_are_stated(self) -> None:
        self.assertIn("RPO", self.text)
        self.assertIn("RTO", self.text)
        self.assertIn("24h", self.text)
        self.assertIn("8h", self.text)

    def test_tabletop_has_not_been_held(self) -> None:
        """The task's Done-when needs a rehearsal; the document must not
        pretend one happened."""
        self.assertRegex(self.text, r"(?i)tabletop has NOT been held")
        self.assertRegex(self.text, r"(?i)written but untested by people")

    def test_operator_roles_are_mapped(self) -> None:
        """Who may disable flags, revoke credentials, restore and contact
        customers."""
        self.assertRegex(self.text, r"(?i)## .*who may do what")
        for action in ("Deploy", "Revoke an operator grant", "Restore from backup", "Contact a customer"):
            with self.subTest(action=action):
                self.assertIn(action, self.text)


class DocumentLinkageTests(unittest.TestCase):
    """Both documents must be reachable, or the link checker fails the repo."""

    def test_documents_exist(self) -> None:
        self.assertTrue(PRIVACY.is_file())
        self.assertTrue(INCIDENT.is_file())

    def test_cross_references_resolve(self) -> None:
        """Every relative link inside the two documents must resolve."""
        for document in (PRIVACY, INCIDENT):
            text = document.read_text(encoding="utf-8")
            for target in re.findall(r"\[[^\]]*\]\(([^)#]+)(?:#[^)]*)?\)", text):
                if target.startswith(("http://", "https://", "mailto:")):
                    continue
                resolved = (document.parent / target).resolve()
                with self.subTest(document=document.name, target=target):
                    self.assertTrue(
                        resolved.exists(),
                        f"{document.name} links to {target!r}, which does not exist",
                    )


if __name__ == "__main__":
    unittest.main()
