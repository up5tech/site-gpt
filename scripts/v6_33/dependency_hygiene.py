#!/usr/bin/env python3
"""V6-33 — dependency and artifact hygiene for the Python and frontend trees.

D10 (approved 2026-11-29, `docs/preflight-v6.md` → Recorded decision D10, §4
**B**) chose a *weekly report* covering vulnerability advisories and licence
terms for both ecosystems, read by the operator named at signature, which
**never fails a build**. This module produces that report, and it is the
artifact V6-33's Done-when asks for: the build records the dependency versions
it uses, an SBOM is emitted for both ecosystems, and findings are triaged
against a documented severity ladder with a named exception owner.

Three rules shape everything here.

* **A check that did not run is never reported as a clean result.** Every check
  records `ran`, `not-run` or `degraded` together with the reason, and the
  report's `clean_claimed` is false whenever any check is missing. A weekly run
  that could not reach the advisory service says *unknown*, never *no
  vulnerabilities* — an unreviewed week must not look like a clean one.
* **Findings never fail the build.** The exit code is 0 whenever a report was
  written, however many findings it holds. A non-zero exit means the tool could
  not do its job — an unusable exception register, an unwritable output
  directory — not that a dependency has a finding.
* **No credential reaches the report.** Every subprocess runs with an
  environment stripped of secret-shaped variables, captured output is scrubbed
  with the repository's own redactor
  (`src/site_gpt/app/core/logging.py`), and the report is scrubbed again before
  it is written, so it is safe to upload as a CI artifact.

Usage:

    uv run python scripts/v6_33/dependency_hygiene.py --output artifacts/dependency-hygiene
    uv run python scripts/v6_33/dependency_hygiene.py --offline --output /tmp/hygiene

Artifacts written under `--output`:

    report.json             machine-readable summary
    report.md               the same summary for a human reader
    sbom/python.cdx.json    CycloneDX 1.5 SBOM of the locked Python tree
    sbom/frontend.cdx.json  CycloneDX 1.5 SBOM of the frontend tree

Exit codes: 0 a report was written, 2 the tool could not do its job.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = Path(__file__).resolve().parent

# --------------------------------------------------------------------------
# The commands that produce the artifacts. These strings are the contract the
# test module pins: they are the real commands, not a paraphrase of them.
# --------------------------------------------------------------------------

UV_SBOM_COMMAND = "uv export --format cyclonedx1.5 --preview-features sbom-export"
NPM_SBOM_COMMAND = "npm sbom --sbom-format cyclonedx"
UV_AUDIT_COMMAND = "uv audit"
NPM_AUDIT_COMMAND = "npm audit --json"

OSV_VULN_URL = "https://api.osv.dev/v1/vulns/{advisory_id}"

#: How long a single OSV request may take before the advisory keeps the
#: severity `unknown` rather than the run blocking on it.
OSV_TIMEOUT_SECONDS = 15.0
#: How many OSV requests run at once. OSV has no batch-by-id endpoint, so the
#: severity of each advisory is fetched one request at a time.
OSV_WORKERS = 8

#: Environment variables whose names look like a credential are removed from
#: every subprocess environment, so a tool that echoes its environment cannot
#: put a secret in a CI log.
SENSITIVE_ENV_MARKERS = (
    "KEY",
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "WEBHOOK",
    "SIGNATURE",
    "SESSION",
)

# --------------------------------------------------------------------------
# The severity ladder. D10 §4 B requires a severity rule and an owner but
# names no threshold, so these values are engineering judgement, recorded as
# such in `docs/dependency-hygiene-v6.md` and owned by the operator named at
# the D10 signature.
# --------------------------------------------------------------------------

SEVERITY_ORDER = ("critical", "high", "moderate", "low", "unknown")

SEVERITY_POLICY: dict[str, dict[str, str]] = {
    "critical": {
        "rank": "1",
        "triage_within": "24 hours",
        "resolve_within": "3 calendar days",
        "action": (
            "Treated as an incident, not a merge stop: the owner triages within "
            "24 hours and either upgrades the package or records an exception "
            "within 3 calendar days."
        ),
    },
    "high": {
        "rank": "2",
        "triage_within": "5 business days",
        "resolve_within": "14 calendar days",
        "action": (
            "Triaged within 5 business days and either upgraded or recorded as "
            "an exception within 14 calendar days."
        ),
    },
    "moderate": {
        "rank": "3",
        "triage_within": "the next weekly review (7 days)",
        "resolve_within": "30 calendar days",
        "action": (
            "Triaged at the next weekly review and either upgraded or recorded "
            "as an exception within 30 calendar days."
        ),
    },
    "low": {
        "rank": "4",
        "triage_within": "the next weekly review (7 days)",
        "resolve_within": "the next release cycle",
        "action": (
            "Triaged at the next weekly review and scheduled for the next "
            "release cycle; no fixed deadline beyond the weekly cadence."
        ),
    },
    "unknown": {
        "rank": "2",
        "triage_within": "5 business days",
        "resolve_within": "14 calendar days",
        "action": (
            "A finding whose severity could not be determined is handled as "
            "`high` until it is known, and is never dropped."
        ),
    },
}

#: The owner of every finding, every exception and every weekly review.
#: D10 names "the operator named at signature", which this repository records
#: as its owner — the single approver for every role.
SEVERITY_OWNER = "the operator named at the D10 signature (the repository owner)"

#: An exception may not live longer than this. A waiver with no end date is a
#: permanent waiver, which the policy does not allow.
MAX_EXCEPTION_DAYS = 90

# --------------------------------------------------------------------------
# The licence policy. Permissive licences are accepted without review; a
# copyleft, a restricted or an unrecognised licence is listed for review.
# --------------------------------------------------------------------------

PERMISSIVE_LICENCES = frozenset(
    {
        "0BSD",
        "Apache-2.0",
        "BSD",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "BlueOak-1.0.0",
        "CC-BY-4.0",
        "CC0-1.0",
        "CNRI-Python",
        "ISC",
        "MIT",
        "MIT-0",
        "MIT-CMU",
        "PSF-2.0",
        "PSFL",
        "Python-2.0",
        "Unlicense",
        "Zlib",
    }
)

RESTRICTED_LICENCES = frozenset(
    {
        "AGPL-3.0-only",
        "AGPL-3.0-or-later",
        "BUSL-1.1",
        "CC-BY-NC-4.0",
        "Elastic-2.0",
        "GPL-2.0-only",
        "GPL-2.0-or-later",
        "GPL-3.0-only",
        "GPL-3.0-or-later",
        "LGPL-2.1-only",
        "LGPL-2.1-or-later",
        "LGPL-3.0-only",
        "LGPL-3.0-or-later",
        "MPL-1.1",
        "MPL-2.0",
        "SSPL-1.0",
    }
)

CLASSIFIER_MAP = {
    "License :: OSI Approved :: MIT License": "MIT",
    "License :: OSI Approved :: BSD License": "BSD",
    "License :: OSI Approved :: Apache Software License": "Apache-2.0",
    "License :: OSI Approved :: ISC License (ISCL)": "ISC",
    "License :: OSI Approved :: Python Software Foundation License": "PSF-2.0",
    "License :: OSI Approved :: Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0",
    "License :: OSI Approved :: GNU General Public License v3 (GPLv3)": "GPL-3.0-only",
}

#: Legacy `License:` free text that names an SPDX identifier in another form.
LICENSE_TEXT_ALIASES = {
    "apache 2.0": "Apache-2.0",
    "apache license 2.0": "Apache-2.0",
    "apache license, version 2.0": "Apache-2.0",
    "apache-2.0": "Apache-2.0",
    "apache-2.0 and mit": "Apache-2.0 AND MIT",
    "bsd": "BSD",
    "bsd-2-clause": "BSD-2-Clause",
    "bsd-3-clause": "BSD-3-Clause",
    "isc": "ISC",
    "lgpl with exceptions": "LGPL-3.0-or-later",
    "mit": "MIT",
    "mit license": "MIT",
    "mit or apache-2.0": "MIT OR Apache-2.0",
    "modified bsd license": "BSD-3-Clause",
    "mpl-2.0": "MPL-2.0",
    "psf-2.0": "PSF-2.0",
    "psfl": "PSF-2.0",
    "the bsd 2-clause license": "BSD-2-Clause",
    "unlicense": "Unlicense",
}

MIT_TEXT_MARKER = "permission is hereby granted"

# --------------------------------------------------------------------------
# Redaction. The repository already has a redactor; this tool reuses it and
# falls back to a local equivalent when the package is not importable.
# --------------------------------------------------------------------------

_REDACTED = "[redacted]"

_FALLBACK_PATTERNS = (
    (re.compile(r"(?i)\b(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{6,}"), r"\1 " + _REDACTED),
    (re.compile(r"\bsk_(?:live|test)_[A-Za-z0-9]{6,}\b"), _REDACTED),
    (re.compile(r"\bwhsec_[A-Za-z0-9]{6,}\b"), _REDACTED),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{6,}\b"), _REDACTED),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), _REDACTED),
    (re.compile(r"(?i)\b(pass(?:word|wd)?|secret|token|api[_-]?key)\s*([=:])\s*\S+"), r"\1\2" + _REDACTED),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), _REDACTED),
)

#: The keys whose value is never written out, and the suffixes that make a key
#: sensitive. The repository's redactor owns this rule; the fallback mirrors
#: the part of it that matters to a report.
_FALLBACK_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "apikey",
        "accesskey",
        "privatekey",
        "credential",
        "credentials",
        "authorization",
        "cookie",
        "setcookie",
        "webhooksecret",
    }
)

_FALLBACK_SENSITIVE_SUFFIXES = (
    "password",
    "secret",
    "token",
    "apikey",
    "privatekey",
)


def _load_redactor() -> tuple[Any, frozenset[str], tuple[str, ...]]:
    """Return the repository's ``scrub_text`` and its sensitive-key rule.

    `src/site_gpt/app/core/logging.py` holds the redactor the rest of the
    project uses, so the report is scrubbed by the same rules as a log line.
    The fallback keeps the tool usable when it is run outside the project
    environment.
    """
    source = ROOT / "src"
    if source.is_dir() and str(source) not in sys.path:
        sys.path.insert(0, str(source))
    try:
        from site_gpt.app.core.logging import (  # noqa: PLC0415
            SENSITIVE_KEYS,
            SENSITIVE_SUFFIXES,
            scrub_text,
        )
    except Exception:  # noqa: BLE001 - the fallback is the point
        def fallback_scrub(value: str, *, limit: int = 300) -> str:
            scrubbed = value
            for pattern, replacement in _FALLBACK_PATTERNS:
                scrubbed = pattern.sub(replacement, scrubbed)
            if len(scrubbed) > limit:
                scrubbed = scrubbed[:limit] + f"… (+{len(scrubbed) - limit} chars)"
            return scrubbed

        return (
            fallback_scrub,
            _FALLBACK_SENSITIVE_KEYS,
            _FALLBACK_SENSITIVE_SUFFIXES,
        )
    return scrub_text, SENSITIVE_KEYS, SENSITIVE_SUFFIXES


SCRUB_TEXT, SENSITIVE_KEYS, SENSITIVE_SUFFIXES = _load_redactor()

#: Longest string a single report field may carry. The repository's own bound
#: is 300 characters; a report field is a title or a reason, so the bound is
#: relaxed a little to keep a full sentence readable.
REPORT_FIELD_LIMIT = 1000


def scrub(text: str) -> str:
    """Mask secrets and email addresses in free text, then bound its length."""
    return SCRUB_TEXT(text, limit=REPORT_FIELD_LIMIT)


def scrub_document(text: str) -> str:
    """Mask secrets and email addresses in a whole document.

    The repository's scrubber bounds a field's length, which is right for a
    log line and wrong for the Markdown summary — so the bound is lifted here
    and only the masking is kept.
    """
    return SCRUB_TEXT(text, limit=len(text) + 1)


def scrub_report(value: Any) -> Any:
    """Return the report with secret-shaped text and sensitive keys removed.

    The repository's redactor bounds every string at 300 characters, which is
    right for a log line and wrong for a report: the exception register's
    `reason` is the record of a decision, and a cut-short reason is a decision
    nobody can read. The masking and the sensitive-key rule are kept exactly as
    the repository defines them; only the bound is lifted, the same way
    `scrub_document` lifts it for the Markdown summary.
    """
    if isinstance(value, Mapping):
        return {
            str(key): _REDACTED if _is_sensitive_key(key) else scrub_report(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [scrub_report(item) for item in value]
    if isinstance(value, str):
        return SCRUB_TEXT(value, limit=len(value) + 1)
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    if isinstance(value, (bytes, bytearray)):
        return _REDACTED
    return f"<{type(value).__name__}>"


def _is_sensitive_key(key: Any) -> bool:
    """Whether a mapping key names a value that must never be written out."""
    normalised = re.sub(r"[^a-z0-9]", "", str(key).lower())
    if not normalised:
        return False
    if normalised in SENSITIVE_KEYS:
        return True
    return any(normalised.endswith(suffix) for suffix in SENSITIVE_SUFFIXES)


# --------------------------------------------------------------------------
# Subprocess helpers
# --------------------------------------------------------------------------


def clean_env() -> dict[str, str]:
    """The current environment without the variables that look like secrets."""
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if any(marker in upper for marker in SENSITIVE_ENV_MARKERS):
            continue
        env[key] = value
    return env


def run_command(
    command: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 600,
) -> subprocess.CompletedProcess:
    """Run a command with a scrubbed environment and capture its output."""
    return subprocess.run(
        command,
        cwd=str(cwd) if cwd else None,
        env=clean_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def say(message: str) -> None:
    print(f">> {message}", flush=True)


# --------------------------------------------------------------------------
# Severity helpers
# --------------------------------------------------------------------------


def normalise_severity(value: str | None) -> str:
    """Map a reported severity onto the ladder, or `unknown`."""
    if not value:
        return "unknown"
    lowered = str(value).strip().lower()
    if lowered in {"critical", "high", "moderate", "medium", "low", "unknown"}:
        return "moderate" if lowered == "medium" else lowered
    return "unknown"


def triage_level(severity: str) -> str:
    """The severity a finding is handled at; `unknown` is handled as `high`."""
    return "high" if severity == "unknown" else severity


# --------------------------------------------------------------------------
# SBOM
# --------------------------------------------------------------------------


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def build_python_sbom(output: Path) -> dict[str, Any]:
    """Emit the CycloneDX 1.5 SBOM of the locked Python tree with `uv export`."""
    command = UV_SBOM_COMMAND.split()
    finished = run_command(command, cwd=ROOT)
    if finished.returncode != 0:
        detail = scrub((finished.stderr or finished.stdout or "").strip())[:400]
        return {
            "id": "python-sbom",
            "ecosystem": "python",
            "status": "not-run",
            "reason": f"`{UV_SBOM_COMMAND}` failed with exit {finished.returncode}: {detail}",
            "command": UV_SBOM_COMMAND,
            "artifact": None,
        }
    try:
        document = json.loads(finished.stdout)
    except json.JSONDecodeError as error:
        return {
            "id": "python-sbom",
            "ecosystem": "python",
            "status": "not-run",
            "reason": f"`{UV_SBOM_COMMAND}` did not produce JSON: {scrub(str(error))}",
            "command": UV_SBOM_COMMAND,
            "artifact": None,
        }
    path = output / "sbom" / "python.cdx.json"
    _write_json(path, document)
    components = document.get("components", [])
    return {
        "id": "python-sbom",
        "ecosystem": "python",
        "status": "ran",
        "reason": None,
        "command": UV_SBOM_COMMAND,
        "artifact": path.name,
        "detail": {
            "spec_version": document.get("specVersion"),
            "components": len(components),
            "root_component": (document.get("metadata", {}).get("component", {}) or {}).get("name"),
        },
    }


def build_frontend_sbom(output: Path) -> dict[str, Any]:
    """Emit the CycloneDX 1.5 SBOM of the frontend tree with `npm sbom`."""
    frontend = ROOT / "frontend"
    if not (frontend / "package-lock.json").is_file():
        return {
            "id": "frontend-sbom",
            "ecosystem": "frontend",
            "status": "not-run",
            "reason": "frontend/package-lock.json is missing, so there is no tree to describe",
            "command": NPM_SBOM_COMMAND,
            "artifact": None,
        }
    finished = run_command(NPM_SBOM_COMMAND.split(), cwd=frontend)
    if finished.returncode != 0:
        detail = scrub((finished.stderr or finished.stdout or "").strip())[:400]
        return {
            "id": "frontend-sbom",
            "ecosystem": "frontend",
            "status": "not-run",
            "reason": f"`{NPM_SBOM_COMMAND}` failed with exit {finished.returncode}: {detail}",
            "command": NPM_SBOM_COMMAND,
            "artifact": None,
        }
    try:
        document = json.loads(finished.stdout)
    except json.JSONDecodeError as error:
        return {
            "id": "frontend-sbom",
            "ecosystem": "frontend",
            "status": "not-run",
            "reason": f"`{NPM_SBOM_COMMAND}` did not produce JSON: {scrub(str(error))}",
            "command": NPM_SBOM_COMMAND,
            "artifact": None,
        }
    path = output / "sbom" / "frontend.cdx.json"
    _write_json(path, document)
    components = document.get("components", [])
    with_licence = sum(1 for item in components if item.get("licenses"))
    return {
        "id": "frontend-sbom",
        "ecosystem": "frontend",
        "status": "ran",
        "reason": None,
        "command": NPM_SBOM_COMMAND,
        "artifact": path.name,
        "detail": {
            "spec_version": document.get("specVersion"),
            "components": len(components),
            "components_with_licence": with_licence,
            "root_component": (document.get("metadata", {}).get("component", {}) or {}).get("name"),
        },
    }


# --------------------------------------------------------------------------
# Advisories — Python (`uv audit`, with the severity read from OSV)
# --------------------------------------------------------------------------

AUDIT_PACKAGE = re.compile(
    r"^(\S+)\s+(\S+)\s+has\s+\d+\s+known\s+vulnerabilit(?:y|ies):"
)
AUDIT_ADVISORY = re.compile(r"^-\s+([A-Za-z0-9._-]+):\s*(.*)$")
# `uv audit` indents the detail lines under the advisory bullet, so the
# leading whitespace is part of the shape rather than an accident.
AUDIT_FIXED = re.compile(r"^\s+Fixed in:\s*(.*)$")
AUDIT_NO_FIX = re.compile(r"^\s+No fix versions available\s*$")
AUDIT_URL = re.compile(r"^\s+Advisory information:\s*(\S+)\s*$")
CVE_IN_URL = re.compile(r"(CVE-\d{4}-\d+)")


def parse_uv_audit(text: str) -> list[dict[str, Any]]:
    """Parse the `uv audit` report into one finding per advisory.

    `uv audit` prints a package header, then one bullet per advisory with its
    identifier, title, fixed version and advisory link. The same CVE is
    reported twice when it carries both a GHSA and a PYSEC identifier, so
    findings are keyed by package and CVE where the link names one.
    """
    findings: list[dict[str, Any]] = []
    package = version = None
    current: dict[str, Any] | None = None
    for line in text.splitlines():
        if line.startswith("Adverse statuses:"):
            break
        header = AUDIT_PACKAGE.match(line)
        if header:
            package, version = header.group(1), header.group(2)
            current = None
            continue
        bullet = AUDIT_ADVISORY.match(line)
        if bullet and package:
            current = {
                "package": package,
                "version": version,
                "advisory_ids": [bullet.group(1)],
                "title": bullet.group(2).strip(),
                "fixed_in": None,
                "url": None,
            }
            findings.append(current)
            continue
        if current is None:
            continue
        fixed = AUDIT_FIXED.match(line)
        if fixed:
            current["fixed_in"] = fixed.group(1).strip() or None
            continue
        if AUDIT_NO_FIX.match(line):
            current["fixed_in"] = None
            continue
        url = AUDIT_URL.match(line)
        if url:
            current["url"] = url.group(1)
    return findings


def _finding_key(finding: dict[str, Any], cve_by_id: dict[str, str | None]) -> tuple[str, str]:
    """The key a finding is merged on: its package and the CVE behind it."""
    for identifier in finding["advisory_ids"]:
        cve = cve_by_id.get(identifier)
        if cve:
            return finding["package"], cve
    url = finding.get("url") or ""
    match = CVE_IN_URL.search(url)
    return finding["package"], match.group(1) if match else (finding["advisory_ids"][0])


def _merge_duplicate_findings(
    findings: list[dict[str, Any]], cve_by_id: dict[str, str | None]
) -> list[dict[str, Any]]:
    """Fold the GHSA and PYSEC records of one CVE into a single finding.

    `uv audit` reports the same CVE twice when it carries both a GitHub and a
    PyPI advisory identifier, so the raw bullets are more than the number of
    distinct vulnerabilities.
    """
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for finding in findings:
        key = _finding_key(finding, cve_by_id)
        existing = merged.get(key)
        if existing is None:
            merged[key] = dict(finding)
            continue
        for identifier in finding["advisory_ids"]:
            if identifier not in existing["advisory_ids"]:
                existing["advisory_ids"].append(identifier)
        existing["url"] = existing.get("url") or finding.get("url")
        existing["fixed_in"] = existing.get("fixed_in") or finding.get("fixed_in")
    return list(merged.values())


def fetch_osv_record(advisory_id: str) -> dict[str, Any] | None:
    """The OSV record for one advisory id, or None when it cannot be read."""
    request = urllib.request.Request(
        OSV_VULN_URL.format(advisory_id=advisory_id),
        headers={"User-Agent": "site-gpt-v6-33/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=OSV_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None


def _record_severity(record: dict[str, Any] | None) -> str | None:
    """The severity an OSV record states, or None when it states none."""
    if not record:
        return None
    specific = record.get("database_specific") or {}
    severity = normalise_severity(specific.get("severity"))
    return None if severity == "unknown" else severity


def _record_cve(record: dict[str, Any] | None) -> str | None:
    """The CVE an OSV record aliases, or None."""
    if not record:
        return None
    for alias in record.get("aliases") or []:
        if str(alias).startswith("CVE-"):
            return str(alias)
    return None


def enrich_advisories(advisory_ids: set[str]) -> tuple[dict[str, str | None], dict[str, str | None]]:
    """Return (severity by advisory id, CVE by advisory id) read from OSV.

    A PyPI (`PYSEC-`) record usually carries no severity of its own; the
    GitHub (`GHSA-`) record for the same CVE does. The alias is followed once,
    so a finding is never left without a severity because of which identifier
    the audit happened to print.
    """
    severities: dict[str, str | None] = {}
    cves: dict[str, str | None] = {}
    if not advisory_ids:
        return severities, cves
    ordered = sorted(advisory_ids)
    with ThreadPoolExecutor(max_workers=OSV_WORKERS) as pool:
        records = list(pool.map(fetch_osv_record, ordered))
    cache = dict(zip(ordered, records))
    for identifier, record in cache.items():
        severities[identifier] = _record_severity(record)
        cves[identifier] = _record_cve(record)
    missing = [identifier for identifier in ordered if not severities.get(identifier)]
    if missing:
        aliases: dict[str, list[str]] = {}
        for identifier in missing:
            record = cache.get(identifier) or {}
            candidates = [
                str(alias)
                for alias in (record.get("aliases") or [])
                if str(alias).startswith("GHSA-")
            ]
            if candidates:
                aliases[identifier] = candidates[:1]
        wanted = {alias for values in aliases.values() for alias in values}
        if wanted:
            with ThreadPoolExecutor(max_workers=OSV_WORKERS) as pool:
                extra = list(pool.map(fetch_osv_record, sorted(wanted)))
            cache.update(dict(zip(sorted(wanted), extra)))
            for identifier, candidates in aliases.items():
                for alias in candidates:
                    severity = _record_severity(cache.get(alias))
                    if severity:
                        severities[identifier] = severity
                        break
    return severities, cves


def scan_python_advisories(*, offline: bool) -> dict[str, Any]:
    """Audit the locked Python tree with `uv audit`."""
    if offline:
        return {
            "id": "python-advisories",
            "ecosystem": "python",
            "status": "not-run",
            "reason": "offline mode was requested; `uv audit` needs the OSV service",
            "command": UV_AUDIT_COMMAND,
            "findings": [],
            "summary": {},
        }
    finished = run_command(UV_AUDIT_COMMAND.split(), cwd=ROOT)
    output = (finished.stdout or "") + (finished.stderr or "")
    if finished.returncode not in (0, 1):
        detail = scrub(output.strip())[:400]
        return {
            "id": "python-advisories",
            "ecosystem": "python",
            "status": "not-run",
            "reason": f"`{UV_AUDIT_COMMAND}` failed with exit {finished.returncode}: {detail}",
            "command": UV_AUDIT_COMMAND,
            "findings": [],
            "summary": {},
        }
    findings = parse_uv_audit(finished.stdout)
    candidate_ids = {
        identifier for finding in findings for identifier in finding["advisory_ids"]
    }
    for finding in findings:
        url = finding.get("url") or ""
        match = CVE_IN_URL.search(url)
        if match:
            candidate_ids.add(match.group(1))
    severities, cves = enrich_advisories(candidate_ids)
    findings = _merge_duplicate_findings(findings, cves)
    unresolved = 0
    for finding in findings:
        severity = None
        for identifier in finding["advisory_ids"]:
            severity = severities.get(identifier)
            if severity:
                break
        if severity is None:
            unresolved += 1
        finding["severity"] = severity or "unknown"
        finding["severity_source"] = "osv" if severity else "unresolved"
    summary = Counter(finding["severity"] for finding in findings)
    packages = sorted({finding["package"] for finding in findings})
    status = "ran"
    reason = None
    if unresolved:
        status = "degraded"
        reason = (
            f"{unresolved} of {len(findings)} advisories had no severity from OSV; "
            "they are handled as `high` and are never dropped"
        )
    return {
        "id": "python-advisories",
        "ecosystem": "python",
        "status": status,
        "reason": reason,
        "command": UV_AUDIT_COMMAND,
        "severity_source": "OSV (api.osv.dev) per advisory",
        "packages_affected": len(packages),
        "packages_with_advisories": len(packages),
        "summary": {level: summary.get(level, 0) for level in SEVERITY_ORDER},
        "findings": findings,
    }


# --------------------------------------------------------------------------
# Advisories — frontend (`npm audit --json`)
# --------------------------------------------------------------------------

GHSA_IN_URL = re.compile(r"(GHSA-[a-z0-9-]+)")


def scan_frontend_advisories(*, offline: bool) -> dict[str, Any]:
    """Audit the frontend tree with `npm audit --json`."""
    frontend = ROOT / "frontend"
    if offline:
        return {
            "id": "frontend-advisories",
            "ecosystem": "frontend",
            "status": "not-run",
            "reason": "offline mode was requested; `npm audit` needs the npm registry",
            "command": NPM_AUDIT_COMMAND,
            "findings": [],
            "summary": {},
        }
    if not (frontend / "package-lock.json").is_file():
        return {
            "id": "frontend-advisories",
            "ecosystem": "frontend",
            "status": "not-run",
            "reason": "frontend/package-lock.json is missing, so there is nothing to audit",
            "command": NPM_AUDIT_COMMAND,
            "findings": [],
            "summary": {},
        }
    finished = run_command(NPM_AUDIT_COMMAND.split(), cwd=frontend)
    if finished.returncode not in (0, 1):
        detail = scrub((finished.stderr or finished.stdout or "").strip())[:400]
        return {
            "id": "frontend-advisories",
            "ecosystem": "frontend",
            "status": "not-run",
            "reason": f"`{NPM_AUDIT_COMMAND}` failed with exit {finished.returncode}: {detail}",
            "command": NPM_AUDIT_COMMAND,
            "findings": [],
            "summary": {},
        }
    try:
        document = json.loads(finished.stdout or "{}")
    except json.JSONDecodeError as error:
        return {
            "id": "frontend-advisories",
            "ecosystem": "frontend",
            "status": "not-run",
            "reason": f"`{NPM_AUDIT_COMMAND}` did not produce JSON: {scrub(str(error))}",
            "command": NPM_AUDIT_COMMAND,
            "findings": [],
            "summary": {},
        }
    if document.get("error"):
        return {
            "id": "frontend-advisories",
            "ecosystem": "frontend",
            "status": "not-run",
            "reason": f"`{NPM_AUDIT_COMMAND}` returned an error: {scrub(str(document['error']))[:300]}",
            "command": NPM_AUDIT_COMMAND,
            "findings": [],
            "summary": {},
        }
    findings: list[dict[str, Any]] = []
    for name, entry in (document.get("vulnerabilities") or {}).items():
        for via in entry.get("via") or []:
            if not isinstance(via, dict):
                continue
            url = via.get("url") or ""
            match = GHSA_IN_URL.search(url)
            findings.append(
                {
                    "package": name,
                    "advisory_ids": [match.group(1)] if match else [],
                    "title": via.get("title"),
                    "severity": normalise_severity(via.get("severity") or entry.get("severity")),
                    "severity_source": "npm audit",
                    "url": url or None,
                    "range": via.get("range"),
                    "cvss_score": (via.get("cvss") or {}).get("score"),
                    "direct": bool(entry.get("isDirect")),
                    "fix_available": entry.get("fixAvailable"),
                }
            )
    summary = Counter(finding["severity"] for finding in findings)
    return {
        "id": "frontend-advisories",
        "ecosystem": "frontend",
        "status": "ran",
        "reason": None,
        "command": NPM_AUDIT_COMMAND,
        "severity_source": "npm audit",
        # npm counts the packages it flags; some of them carry their advisory
        # through a dependency rather than directly, so this is npm's own
        # number rather than the number of packages a finding names.
        "packages_affected": len(document.get("vulnerabilities") or {}),
        "packages_with_advisories": len({finding["package"] for finding in findings}),
        "summary": {level: summary.get(level, 0) for level in SEVERITY_ORDER},
        "findings": findings,
    }


# --------------------------------------------------------------------------
# Licences
# --------------------------------------------------------------------------


def _split_top_level(expression: str, keyword: str) -> list[str]:
    """Split a licence expression on a top-level AND or OR."""
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    index = 0
    while index < len(expression):
        char = expression[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if (
            depth == 0
            and expression.startswith(keyword, index)
            and (index == 0 or expression[index - 1].isspace())
            and (
                index + len(keyword) >= len(expression)
                or expression[index + len(keyword)].isspace()
                or expression[index + len(keyword)] == "("
            )
        ):
            parts.append("".join(current).strip())
            current = []
            index += len(keyword)
            continue
        current.append(char)
        index += 1
    parts.append("".join(current).strip())
    return [part for part in parts if part]


def licence_verdict(expression: str) -> tuple[bool, str]:
    """Whether a licence expression is acceptable, and why.

    SPDX semantics are followed: with `OR` one acceptable branch is enough,
    with `AND` every required licence has to be acceptable.
    """
    text = expression.strip()
    if not text or text.upper() == "UNKNOWN":
        return False, "no licence is recorded"
    branches = _split_top_level(text, "OR")
    if len(branches) > 1:
        results = [licence_verdict(branch) for branch in branches]
        if any(acceptable for acceptable, _ in results):
            return True, "one of the offered licences is acceptable"
        return False, "no branch of the OR expression is acceptable"
    parts = _split_top_level(text, "AND")
    if len(parts) > 1:
        results = [licence_verdict(part) for part in parts]
        if all(acceptable for acceptable, _ in results):
            return True, "every required licence is acceptable"
        return False, "a required licence needs review"
    base = re.sub(r"\s+WITH\s+.+$", "", text).strip().strip("()").strip()
    if base in PERMISSIVE_LICENCES:
        return True, "permissive licence"
    if base in RESTRICTED_LICENCES:
        return False, f"{base} is a copyleft or otherwise restricted licence"
    return False, f"{base!r} is not a recognised SPDX identifier"


def _normalise_python_licence(metadata: Any) -> tuple[str | None, str, str]:
    """Return (licence, source, raw) for one installed distribution."""
    expression = (metadata.get("License-Expression") or "").strip()
    if expression:
        return expression, "spdx-expression", expression
    legacy = (metadata.get("License") or "").strip()
    if legacy:
        collapsed = " ".join(legacy.split())
        alias = LICENSE_TEXT_ALIASES.get(collapsed.lower())
        if alias:
            return alias, "legacy-license-field", collapsed
        if MIT_TEXT_MARKER.lower() in legacy.lower():
            return "MIT", "detected-license-text", collapsed
        if len(legacy) > 200:
            return None, "unreadable-license-text", collapsed[:200]
        return legacy, "legacy-license-field", collapsed
    classifiers = [
        value
        for value in (metadata.get_all("Classifier") or [])
        if value.startswith("License ::")
    ]
    if classifiers:
        mapped = CLASSIFIER_MAP.get(classifiers[0])
        if mapped:
            return mapped, "classifier", classifiers[0]
        return classifiers[0], "classifier", classifiers[0]
    return None, "none", ""


def _normalise_package_name(name: str) -> str:
    """A package name in the form the lockfiles and the metadata agree on.

    PyPI treats `SQLAlchemy`, `sqlalchemy` and `sql_alchemy` as the same
    distribution, and the lockfile and the installed metadata do not always
    spell it the same way — so the comparison is made on the normalised name.
    """
    return re.sub(r"[-_.]+", "-", name.strip().lower())


def project_name() -> str | None:
    """The project's own name, read from `pyproject.toml`."""
    manifest = ROOT / "pyproject.toml"
    if not manifest.is_file():
        return None
    try:
        import tomllib  # noqa: PLC0415 - standard library since 3.11

        document = tomllib.loads(manifest.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - the manifest is not the report's subject
        return None
    name = (document.get("project") or {}).get("name")
    return str(name) if name else None


def python_licences() -> dict[str, Any]:
    """The licence of every installed Python distribution.

    `uv.lock` records no licence, so the set is read from the installed
    metadata of the locked versions — the same versions the SBOM names. The
    project itself is left out: it is not a dependency, and its own metadata
    is the repository's rather than a licence it was distributed under.
    """
    from importlib.metadata import distributions  # noqa: PLC0415

    own = (project_name() or "").lower()
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for distribution in distributions():
        metadata = distribution.metadata
        name = metadata["Name"]
        if not name:
            continue
        key = (name.lower(), distribution.version)
        if key in seen:
            continue
        seen.add(key)
        if own and name.lower() == own:
            continue
        licence, source, raw = _normalise_python_licence(metadata)
        acceptable, reason = licence_verdict(licence) if licence else (False, "no licence is recorded")
        entries.append(
            {
                "package": name,
                "version": distribution.version,
                "licence": licence,
                "licence_source": source,
                "licence_raw": raw,
                "acceptable": acceptable,
                "reason": reason,
            }
        )
    entries.sort(key=lambda item: (item["package"].lower(), item["version"]))
    return _licence_section(entries, "installed distribution metadata (importlib.metadata)")


def frontend_licences() -> dict[str, Any]:
    """The licence of every package in `frontend/package-lock.json`."""
    lockfile = ROOT / "frontend" / "package-lock.json"
    if not lockfile.is_file():
        return {
            "status": "not-run",
            "reason": "frontend/package-lock.json is missing",
            "packages": 0,
            "by_licence": {},
            "requires_review": [],
            "unknown": [],
            "source": None,
        }
    document = json.loads(lockfile.read_text(encoding="utf-8"))
    entries: list[dict[str, Any]] = []
    for path, meta in (document.get("packages") or {}).items():
        if not path:
            continue
        name = meta.get("name") or path.split("node_modules/")[-1]
        licence = (meta.get("license") or "").strip()
        acceptable, reason = licence_verdict(licence) if licence else (False, "no licence is recorded")
        entries.append(
            {
                "package": name,
                "version": meta.get("version"),
                "licence": licence or None,
                "licence_source": "package-lock.json" if licence else "none",
                "licence_raw": licence,
                "acceptable": acceptable,
                "reason": reason,
            }
        )
    entries.sort(key=lambda item: (item["package"].lower(), item["version"] or ""))
    return _licence_section(entries, "frontend/package-lock.json")


def _licence_section(entries: list[dict[str, Any]], source: str) -> dict[str, Any]:
    counts = Counter(entry["licence"] or "unknown" for entry in entries)
    return {
        "status": "ran",
        "reason": None,
        "packages": len(entries),
        "by_licence": dict(sorted(counts.items())),
        "requires_review": [entry for entry in entries if not entry["acceptable"]],
        "unknown": [entry for entry in entries if not entry["licence"]],
        "source": source,
        # Every entry, for the caller that cross-checks it against the SBOM.
        # It is dropped before the report is written.
        "entries": entries,
    }


# --------------------------------------------------------------------------
# Exceptions
# --------------------------------------------------------------------------

EXCEPTION_FIELDS = ("id", "package", "reason", "owner", "expires")


def load_exceptions(path: Path, *, today: date) -> dict[str, Any]:
    """Load and validate the exception register.

    An entry is only an accepted waiver when it carries a reason, an owner and
    an expiry date. An entry missing any of them is rejected rather than
    silently accepted, and an entry whose expiry has passed is reported as
    expired — it accepts nothing.
    """
    if not path.is_file():
        return {
            "file": str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path),
            "accepted": [],
            "expired": [],
            "invalid": [],
            "error": f"the exception register {path} does not exist",
        }
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        return {
            "file": str(path),
            "accepted": [],
            "expired": [],
            "invalid": [],
            "error": f"the exception register {path} is not valid JSON: {error}",
        }
    entries = document.get("exceptions")
    if not isinstance(entries, list):
        return {
            "file": str(path),
            "accepted": [],
            "expired": [],
            "invalid": [],
            "error": "the exception register must hold an `exceptions` list",
        }
    accepted: list[dict[str, Any]] = []
    expired: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            invalid.append({"index": index, "error": "an exception must be an object"})
            continue
        missing = [field for field in EXCEPTION_FIELDS if not str(entry.get(field) or "").strip()]
        if missing:
            invalid.append(
                {
                    "index": index,
                    "id": entry.get("id"),
                    "package": entry.get("package"),
                    "error": f"missing or empty: {', '.join(missing)}",
                }
            )
            continue
        try:
            expiry = date.fromisoformat(str(entry["expires"]).strip())
        except ValueError:
            invalid.append(
                {
                    "index": index,
                    "id": entry.get("id"),
                    "package": entry.get("package"),
                    "error": f"`expires` is not an ISO date: {entry['expires']!r}",
                }
            )
            continue
        if expiry < today:
            expired.append({**entry, "error": f"expired on {expiry.isoformat()}"})
            continue
        if (expiry - today).days > MAX_EXCEPTION_DAYS:
            invalid.append(
                {
                    "index": index,
                    "id": entry.get("id"),
                    "package": entry.get("package"),
                    "error": (
                        f"`expires` is {(expiry - today).days} days away, beyond the "
                        f"{MAX_EXCEPTION_DAYS}-day maximum; renew it instead"
                    ),
                }
            )
            continue
        accepted.append(entry)
    return {
        "file": str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path),
        "accepted": accepted,
        "expired": expired,
        "invalid": invalid,
        "error": None,
    }


def match_exception(
    finding: dict[str, Any], exceptions: dict[str, Any]
) -> dict[str, Any] | None:
    """The exception that accepts a finding, if one does."""
    package = str(finding.get("package") or "").lower()
    identifiers = {str(identifier).lower() for identifier in finding.get("advisory_ids") or []}
    url = str(finding.get("url") or "")
    for entry in exceptions.get("accepted", []):
        if str(entry.get("package") or "").lower() != package:
            continue
        identifier = str(entry.get("id") or "").lower()
        if identifier in identifiers or (identifier and identifier in url.lower()):
            return entry
    return None


# --------------------------------------------------------------------------
# Automatic upgrade automation
# --------------------------------------------------------------------------

AUTO_UPGRADE_FILES = (
    ".github/dependabot.yml",
    ".github/dependabot.yaml",
    ".github/renovate.json",
    ".github/renovate.json5",
    "renovate.json",
    "renovate.json5",
    ".renovaterc",
    ".renovaterc.json",
    ".bumpversion.toml",
    ".bumpversion.cfg",
    "bumpversion.toml",
    ".releaserc",
    ".releaserc.json",
)

AUTO_UPGRADE_MARKERS = ("auto-merge", "automerge", "auto-bump", "autobump")

#: Markers that make a configuration file merge an upgrade on its own. A
#: dependabot or renovate configuration that only opens pull requests is not
#: an automatic upgrade — a human still merges it.
AUTO_MERGE_SETTINGS = ("automerge", "auto_merge", "auto-merge", "autoupdate")


def scan_automatic_upgrades() -> dict[str, Any]:
    """Evidence that no automatic dependency upgrade is enabled.

    The policy is that no upgrade lands without a human reading it, so the
    report states which configuration files exist, whether any of them merges
    on its own, and whether any workflow carries an auto-merge step.
    """
    found: list[str] = []
    merging: list[str] = []
    markers: list[str] = []
    for relative in AUTO_UPGRADE_FILES:
        path = ROOT / relative
        if not path.is_file():
            continue
        found.append(relative)
        text = path.read_text(encoding="utf-8").lower()
        for setting in AUTO_MERGE_SETTINGS:
            if setting in text:
                merging.append(f"{relative}: {setting}")
                break
    workflows = ROOT / ".github" / "workflows"
    if workflows.is_dir():
        for path in sorted(workflows.glob("*.y*ml")):
            text = path.read_text(encoding="utf-8").lower()
            for marker in AUTO_UPGRADE_MARKERS:
                if marker in text:
                    markers.append(f"{path.relative_to(ROOT).as_posix()}: {marker}")
    return {
        "id": "automatic-upgrades",
        "ecosystem": "both",
        "status": "ran",
        "reason": None,
        "command": None,
        "configuration_files": found,
        "merging_configurations": merging,
        "workflow_markers": markers,
        "automatic_upgrade_enabled": bool(merging or markers),
    }


# --------------------------------------------------------------------------
# The report
# --------------------------------------------------------------------------


def git_state() -> dict[str, Any]:
    """The commit this report describes."""
    state: dict[str, Any] = {"commit": None, "branch": None, "dirty": None}
    for key, command in (
        ("commit", ["git", "rev-parse", "HEAD"]),
        ("branch", ["git", "rev-parse", "--abbrev-ref", "HEAD"]),
        ("dirty", ["git", "status", "--porcelain"]),
    ):
        try:
            finished = run_command(command, cwd=ROOT, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        if finished.returncode != 0:
            continue
        value = finished.stdout.strip()
        if key == "dirty":
            state["dirty"] = bool(value)
        elif value:
            state[key] = value
    return state


def tool_versions() -> dict[str, Any]:
    """The versions of the tools that produced the artifacts."""
    versions: dict[str, Any] = {
        "python": sys.version.split()[0],
        "uv": None,
        "node": None,
        "npm": None,
    }
    for key, command in (
        ("uv", ["uv", "--version"]),
        ("node", ["node", "--version"]),
        ("npm", ["npm", "--version"]),
    ):
        try:
            finished = run_command(command, cwd=ROOT, timeout=60)
        except (OSError, subprocess.SubprocessError):
            continue
        if finished.returncode == 0:
            versions[key] = finished.stdout.strip()
    return versions


def lockfile_counts() -> dict[str, Any]:
    """The dependency counts the lockfiles record.

    The lockfiles are the source of truth for what the build uses, so the
    counts come from them rather than from an installed tree.
    """
    counts: dict[str, Any] = {"python": None, "frontend": None}
    python_lock = ROOT / "uv.lock"
    if python_lock.is_file():
        text = python_lock.read_text(encoding="utf-8")
        packages = re.findall(r'^\[\[package\]\]$', text, re.MULTILINE)
        counts["python"] = {
            "lockfile": "uv.lock",
            "entries": len(packages),
        }
    frontend_lock = ROOT / "frontend" / "package-lock.json"
    if frontend_lock.is_file():
        document = json.loads(frontend_lock.read_text(encoding="utf-8"))
        entries = [path for path in (document.get("packages") or {}) if path]
        unique = {
            (meta.get("name") or path.split("node_modules/")[-1], meta.get("version"))
            for path, meta in (document.get("packages") or {}).items()
            if path
        }
        counts["frontend"] = {
            "lockfile": "frontend/package-lock.json",
            "entries": len(entries),
            "unique_packages": len(unique),
        }
    return counts


def build_report(
    *,
    output: Path,
    exceptions_path: Path,
    offline: bool,
    today: date | None = None,
) -> dict[str, Any]:
    """Run every check and assemble the report."""
    today = today or datetime.now(timezone.utc).date()
    output.mkdir(parents=True, exist_ok=True)

    checks: list[dict[str, Any]] = []
    checks.append(build_python_sbom(output))
    checks.append(build_frontend_sbom(output))
    python_advisories = scan_python_advisories(offline=offline)
    checks.append(python_advisories)
    frontend_advisories = scan_frontend_advisories(offline=offline)
    checks.append(frontend_advisories)
    checks.append(scan_automatic_upgrades())

    python_lic = python_licences()
    frontend_lic = frontend_licences()

    # The lockfile is the source of truth and the SBOM describes it, while
    # the licences come from the installed metadata — so the two are compared
    # and the difference is recorded rather than hidden.
    sbom_path = output / "sbom" / "python.cdx.json"
    if sbom_path.is_file():
        document = json.loads(sbom_path.read_text(encoding="utf-8"))
        sbom_names = {
            str(component.get("name"))
            for component in document.get("components", [])
            if component.get("name")
        }
        licensed = {
            _normalise_package_name(entry["package"])
            for entry in python_lic.get("entries", [])
        }
        python_lic["sbom_components"] = len(sbom_names)
        python_lic["components_without_installed_metadata"] = sorted(
            name
            for name in sbom_names
            if _normalise_package_name(name) not in licensed
        )
    python_lic.pop("entries", None)
    frontend_lic.pop("entries", None)

    for name, section in (("python-licences", python_lic), ("frontend-licences", frontend_lic)):
        checks.append(
            {
                "id": name,
                "ecosystem": name.split("-")[0],
                "status": section["status"],
                "reason": section.get("reason"),
                "command": None,
                "detail": {"packages": section.get("packages"), "source": section.get("source")},
            }
        )

    exceptions = load_exceptions(exceptions_path, today=today)

    # Apply the exception register to each finding.
    for section in (python_advisories, frontend_advisories):
        for finding in section.get("findings", []):
            exception = match_exception(finding, exceptions)
            finding["exception"] = (
                {
                    "id": exception.get("id"),
                    "owner": exception.get("owner"),
                    "reason": exception.get("reason"),
                    "expires": exception.get("expires"),
                }
                if exception
                else None
            )
            finding["accepted"] = exception is not None
            finding["triage_severity"] = triage_level(finding["severity"])

    not_run = [
        {"id": check["id"], "reason": check.get("reason") or "no reason recorded"}
        for check in checks
        if check.get("status") != "ran"
    ]
    unaccepted = [
        finding
        for section in (python_advisories, frontend_advisories)
        for finding in section.get("findings", [])
        if not finding.get("accepted")
    ]
    counts = lockfile_counts()
    complete = not not_run and not exceptions.get("invalid") and not exceptions.get("error")

    if unaccepted:
        status = "findings"
    elif complete:
        status = "no-findings"
    else:
        status = "incomplete"

    report = {
        "schema_version": 1,
        "tool": {"name": "v6-33-dependency-hygiene", "version": "1.0.0"},
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "repo": git_state(),
        "runtimes": tool_versions(),
        "offline": offline,
        "status": status,
        "clean_claimed": status == "no-findings",
        "severity_owner": SEVERITY_OWNER,
        "severity_policy": SEVERITY_POLICY,
        "checks": checks,
        "not_run": not_run,
        "dependencies": {
            "python": {
                "lockfile": "uv.lock",
                "locked_packages": (counts.get("python") or {}).get("entries"),
                "sbom_components": (checks[0].get("detail") or {}).get("components"),
                "sbom": "sbom/python.cdx.json",
                "note": (
                    "uv.lock records the project itself beside its dependencies; "
                    "the SBOM lists the dependencies and names the project as its "
                    "root component."
                ),
            },
            "frontend": {
                "lockfile": "frontend/package-lock.json",
                "locked_packages": (counts.get("frontend") or {}).get("entries"),
                "locked_unique_packages": (counts.get("frontend") or {}).get("unique_packages"),
                "sbom_components": (checks[1].get("detail") or {}).get("components"),
                "sbom": "sbom/frontend.cdx.json",
                "note": (
                    "The lockfile records optional and peer packages that are not "
                    "installed on this platform; the SBOM describes the installed "
                    "tree, so the two counts differ by design."
                ),
            },
        },
        "advisories": {
            "python": {
                "status": python_advisories["status"],
                "reason": python_advisories.get("reason"),
                "command": python_advisories.get("command"),
                "severity_source": python_advisories.get("severity_source"),
                "packages_affected": python_advisories.get("packages_affected"),
                "summary": python_advisories.get("summary", {}),
                "findings": python_advisories.get("findings", []),
            },
            "frontend": {
                "status": frontend_advisories["status"],
                "reason": frontend_advisories.get("reason"),
                "command": frontend_advisories.get("command"),
                "severity_source": frontend_advisories.get("severity_source"),
                "packages_affected": frontend_advisories.get("packages_affected"),
                "summary": frontend_advisories.get("summary", {}),
                "findings": frontend_advisories.get("findings", []),
            },
        },
        "licences": {"python": python_lic, "frontend": frontend_lic},
        "exceptions": exceptions,
        "artifacts": [
            "report.json",
            "report.md",
            "sbom/python.cdx.json",
            "sbom/frontend.cdx.json",
        ],
    }
    return scrub_report(report)


# --------------------------------------------------------------------------
# The Markdown summary
# --------------------------------------------------------------------------

STATUS_HEADLINE = {
    "findings": "Findings are open — see the tables below.",
    "no-findings": "No findings, and every check ran.",
    "incomplete": "Incomplete — at least one check did not run, so no clean result is claimed.",
}


def _severity_table(summary: dict[str, int]) -> list[str]:
    lines = ["| Severity | Count | Triage within | Resolve within |", "|---|---|---|---|"]
    for level in SEVERITY_ORDER:
        policy = SEVERITY_POLICY[level]
        lines.append(
            f"| `{level}` | {summary.get(level, 0)} | {policy['triage_within']} "
            f"| {policy['resolve_within']} |"
        )
    return lines


def _fix_description(finding: dict[str, Any]) -> str:
    """What the report says about the fix for one finding.

    `uv audit` names the fixed version; `npm audit` reports whether a fix
    exists and, sometimes, which version carries it.
    """
    fixed = finding.get("fixed_in")
    if fixed:
        return str(fixed)
    available = finding.get("fix_available")
    if isinstance(available, dict):
        return f"{available.get('name')} {available.get('version')}".strip()
    if available is True:
        return "a fix is available"
    return "no fix recorded"


def render_markdown(report: dict[str, Any]) -> str:
    """The human-readable summary of a report."""
    lines: list[str] = []
    status = report["status"]
    lines.append("# Dependency and artifact hygiene")
    lines.append("")
    lines.append(f"**Status: {status}.** {STATUS_HEADLINE.get(status, '')}")
    lines.append("")
    lines.append(
        f"Generated {report['generated_at']} · commit `{report['repo'].get('commit') or 'unknown'}` "
        f"· branch `{report['repo'].get('branch') or 'unknown'}`"
    )
    lines.append("")
    if not report["clean_claimed"]:
        lines.append(
            "> This report does **not** claim a clean result. A check that did not run "
            "is listed under *Checks that did not run* with the reason it was skipped."
        )
        lines.append("")

    lines.append("## Dependency versions")
    lines.append("")
    lines.append("| Ecosystem | Lockfile | Locked packages | SBOM components | SBOM |")
    lines.append("|---|---|---|---|---|")
    for ecosystem in ("python", "frontend"):
        entry = report["dependencies"][ecosystem]
        lines.append(
            f"| {ecosystem} | `{entry['lockfile']}` | {entry.get('locked_packages')} "
            f"| {entry.get('sbom_components')} | `sbom/{Path(entry['sbom']).name}` |"
        )
    lines.append("")

    lines.append("## Advisories")
    lines.append("")
    for ecosystem in ("python", "frontend"):
        section = report["advisories"][ecosystem]
        lines.append(f"### {ecosystem}")
        lines.append("")
        if section["status"] != "ran":
            lines.append(f"**Not run.** {section.get('reason')}")
            lines.append("")
            continue
        lines.append(f"Command: `{section['command']}` · severity from {section.get('severity_source')}.")
        lines.append("")
        lines.extend(_severity_table(section.get("summary", {})))
        lines.append("")
        unaccepted = [item for item in section.get("findings", []) if not item.get("accepted")]
        accepted = [item for item in section.get("findings", []) if item.get("accepted")]
        lines.append(
            f"{len(unaccepted)} finding(s) need a decision; {len(accepted)} are covered by a "
            "recorded exception."
        )
        lines.append("")
        for item in unaccepted[:20]:
            identifier = ", ".join(item.get("advisory_ids") or []) or "—"
            fixed = _fix_description(item)
            lines.append(
                f"- `{item.get('package')}` · **{item.get('severity')}** · {identifier} — "
                f"{item.get('title') or 'no summary'} (fix: {fixed})"
            )
        if len(unaccepted) > 20:
            lines.append(f"- …and {len(unaccepted) - 20} more; `report.json` holds every finding.")
        lines.append("")

    lines.append("## Licences")
    lines.append("")
    lines.append("| Ecosystem | Packages | Licences found | Needs review | No licence |")
    lines.append("|---|---|---|---|---|")
    for ecosystem in ("python", "frontend"):
        section = report["licences"][ecosystem]
        lines.append(
            f"| {ecosystem} | {section.get('packages')} | {len(section.get('by_licence', {}))} "
            f"| {len(section.get('requires_review', []))} | {len(section.get('unknown', []))} |"
        )
    lines.append("")
    missing = report["licences"]["python"].get("components_without_installed_metadata") or []
    if missing:
        lines.append(
            f"{len(missing)} locked Python component(s) have no installed metadata, so "
            f"their licence is not in this report: {', '.join(f'`{name}`' for name in missing)}."
        )
        lines.append("")
    for ecosystem in ("python", "frontend"):
        section = report["licences"][ecosystem]
        review = section.get("requires_review", [])
        if not review:
            continue
        lines.append(f"### {ecosystem} — needs review")
        lines.append("")
        for item in review[:25]:
            lines.append(
                f"- `{item.get('package')}` {item.get('version') or ''} — "
                f"{item.get('licence') or 'no licence'} ({item.get('reason')})"
            )
        if len(review) > 25:
            lines.append(f"- …and {len(review) - 25} more; `report.json` holds every entry.")
        lines.append("")

    lines.append("## Exceptions")
    lines.append("")
    exceptions = report["exceptions"]
    lines.append(f"Register: `{exceptions.get('file')}`.")
    lines.append("")
    if exceptions.get("error"):
        lines.append(f"**The register could not be used:** {exceptions['error']}")
        lines.append("")
    lines.append(f"- accepted: {len(exceptions.get('accepted', []))}")
    lines.append(f"- expired: {len(exceptions.get('expired', []))}")
    lines.append(f"- rejected: {len(exceptions.get('invalid', []))}")
    lines.append("")
    for entry in exceptions.get("accepted", []):
        lines.append(
            f"- `{entry.get('id')}` · `{entry.get('package')}` · expires {entry.get('expires')} "
            f"· owner {entry.get('owner')} — {entry.get('reason')}"
        )
    for entry in exceptions.get("expired", []):
        lines.append(f"- **expired** `{entry.get('id')}` · `{entry.get('package')}` — {entry.get('error')}")
    for entry in exceptions.get("invalid", []):
        lines.append(f"- **rejected** `{entry.get('id')}` · `{entry.get('package')}` — {entry.get('error')}")
    lines.append("")

    lines.append("## Checks that did not run")
    lines.append("")
    if report["not_run"]:
        for entry in report["not_run"]:
            lines.append(f"- `{entry['id']}` — {entry['reason']}")
    else:
        lines.append("- none: every check ran.")
    lines.append("")

    lines.append("## Severity ladder")
    lines.append("")
    lines.append(f"Owner: {report['severity_owner']}.")
    lines.append("")
    for level in SEVERITY_ORDER:
        policy = SEVERITY_POLICY[level]
        lines.append(f"- **{level}** — {policy['action']}")
    lines.append("")

    lines.append("## Artifacts")
    lines.append("")
    for artifact in report["artifacts"]:
        lines.append(f"- `{artifact}`")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        required=True,
        help="the directory the report, the summaries and the SBOMs are written to",
    )
    parser.add_argument(
        "--exceptions",
        default=str(SCRIPT_DIR / "exceptions.json"),
        help="the exception register (default: scripts/v6_33/exceptions.json)",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="skip the checks that need the network and record them as not-run",
    )
    args = parser.parse_args(argv)

    output = Path(args.output).expanduser().resolve()
    exceptions_path = Path(args.exceptions).expanduser().resolve()

    say(f"output: {output}")
    say(f"exception register: {exceptions_path}")
    say("collecting dependency versions, advisories and licences")

    report = build_report(
        output=output,
        exceptions_path=exceptions_path,
        offline=args.offline,
    )

    _write_json(output / "report.json", report)
    markdown = render_markdown(report)
    (output / "report.md").write_text(scrub_document(markdown), encoding="utf-8")

    for check in report["checks"]:
        marker = "ok " if check.get("status") == "ran" else "-- "
        say(f"{marker}{check['id']}: {check.get('status')}"
            + (f" — {check.get('reason')}" if check.get("reason") else ""))
    say(f"status: {report['status']} (clean_claimed={report['clean_claimed']})")
    say(f"report: {output / 'report.json'} and {output / 'report.md'}")

    if report["exceptions"].get("error") or report["exceptions"].get("invalid"):
        say("the exception register is unusable; fix it before the next review")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
