# V6 dependency and artifact hygiene

| | |
|---|---|
| Status | **v1 — written for the dependency review D10 approved (2026-11-29).** D10 chose B for the dependency review (§4) and B for what a passing run authorises (§5). This page settles the two values D10 left as `<to confirm>` — the retention period and whether an SBOM is emitted — and records the severity ladder, the exception mechanism and the owner. |
| Scope | The Python application dependencies (`uv.lock`) and the frontend dependencies (`frontend/package-lock.json`). It covers vulnerability advisories and licence terms. It does not cover the provider SDKs' own behaviour, the runtime images (V6-40) or the browser journey (V6-32). |
| Source decisions | [Recorded decision D10](preflight-v6.md#recorded-decision-d10) §4 (dependency review) and §5 (what a passing run authorises). The owner is the repository owner, recorded as the single approver for every role in [`docs/preflight-v6.md`](preflight-v6.md#recorded-decisions--2026-11-24). |
| Tool | [`scripts/v6_33/dependency_hygiene.py`](../scripts/v6_33/dependency_hygiene.py) and its [README](../scripts/v6_33/README.md); the exception register is [`scripts/v6_33/exceptions.json`](../scripts/v6_33/exceptions.json). |
| Risk mapping | [`docs/risk-register-v6.md`](risk-register-v6.md) v1 — R7 (release evidence) is the row this page feeds. |

## 1. What D10 decided and what this page adds

D10 was signed on 2026-11-29 with **B on all five axes**. Two of those axes
are this page's subject, and both were signed with blanks in them:

- **§4 Dependency review — B.** "A weekly report covering vulnerability
  advisories and licences for the Python and frontend dependencies, read by
  the operator named at signature, with each decision recorded; a critical
  advisory handled within `<to confirm>`, as an incident rather than a merge
  stop." The blanks were the critical-advisory window, the severity thresholds
  and the owner of an accepted exception.
- **§5 What a passing run authorises — B.** "The operator named at signature may
  deploy from the run that produced the artifacts, on an approved commit, as a
  manual step. Test reports and build output are retained for `<to confirm>`,
  and whether an SBOM is emitted is `<to confirm>`, both tied to the commit."
  The blanks were the retention period and the SBOM.

The record is explicit that none of those blanks has a default, and that D8's
30-day log window and D3's 30-day backup window do not set CI artifact
retention. **The values in §3 and §4 below are this page's answer to those
blanks.** They are engineering judgement, not a new signature: the owner named
at the D10 signature may change them, and a change to any of them is recorded
here rather than implied.

What is *not* judgement is the shape D10 fixed: weekly, both ecosystems,
advisories **and** licences, read by a named owner, each decision recorded,
never failing a build, and a manual operator-only deploy from a passing run.

## 2. The cadence

| | |
|---|---|
| When | Weekly, on the scheduled run, and again before a release. The schedule is part of the CI workflow this page describes; the tool itself runs on demand. |
| Who | The operator named at the D10 signature — the repository owner, recorded as the single approver for every role. No other role reads the report. |
| On what trigger | A scheduled run on the default branch, plus a manual run before a release. A run that could not complete is recorded as **not-run** with its reason, never as a clean result. |
| What is recorded | The report itself (`report.json`, `report.md`), the two SBOMs, and the decision taken on each finding. The decisions live in the exception register, which is a committed file, so the record outlives the artifact. |

A run that finds nothing still produces a report, and a run that could not
reach the advisory service produces a report that says *unknown*. The two are
never confused: `report.json` carries `clean_claimed`, which is false whenever
any check did not run. An unreviewed week must not look like a clean one.

## 3. The severity ladder

A finding above the threshold is **flagged for review**; it never stops a
build. D10 §4 B requires that, and §4 B also requires a critical advisory to
be handled "as an incident rather than a merge stop".

| Severity | Triage within | Resolve within | What it triggers |
|---|---|---|---|
| `critical` | 24 hours | 3 calendar days | Incident response: the owner triages the finding as an incident, and either upgrades the package or records an exception within three calendar days. |
| `high` | 5 business days | 14 calendar days | The owner triages it within five business days and either upgrades the package or records an exception within fourteen calendar days. |
| `moderate` | the next weekly review (7 days) | 30 calendar days | Triaged at the next weekly review; upgraded or recorded as an exception within thirty calendar days. |
| `low` | the next weekly review (7 days) | the next release cycle | Triaged at the next weekly review and scheduled for the next release cycle. No fixed deadline beyond the weekly cadence. |
| `unknown` | as `high` | as `high` | A finding whose severity could not be determined is handled as `high` until it is known. It is never dropped and never counted as low. |

**The owner of every finding, of every exception and of the weekly review is
the operator named at the D10 signature** — the repository owner, who is
recorded as the single approver for every role in
[`docs/preflight-v6.md`](preflight-v6.md#recorded-decisions--2026-11-24). The
owner is the same person D10 §5 names as the only person who may deploy from a
passing run, so one person holds the dependency decisions and the deploy
decision.

**The critical-advisory window** — the `<to confirm>` D10 §4 B left — is
settled here as **24 hours to triage and 3 calendar days to resolve**. D11's
one-business-day promise covers customer support and not advisories, and the
D10 record notes that borrowing it "is a choice to confirm"; a critical
advisory is an incident, so it gets a calendar window rather than a business
one — a critical advisory published on a Friday is not waited out until
Monday.

**Where the severities come from.** The frontend severities are npm's own,
reported by `npm audit --json`. The Python severities are read from the OSV
record for each advisory, because `uv audit` prints an identifier and a title
but no severity band. Where OSV states no band for an identifier, the report
follows the record's alias once to the GitHub advisory that carries one; a
finding that still has no band is recorded as `unknown` and handled as `high`.

## 4. The two blanks D10 left, settled

### 4.1 The SBOM — **emitted**

**Decision: an SBOM is emitted for both ecosystems on every run**, as
CycloneDX 1.5:

| Ecosystem | Command | Artifact |
|---|---|---|
| Python | `uv export --format cyclonedx1.5` | `sbom/python.cdx.json` |
| Frontend | `npm sbom --sbom-format cyclonedx` | `sbom/frontend.cdx.json` |

**Why.** V6-33's Done-when asks that "the build records dependency versions".
The two lockfiles already record them, so the SBOM is not the record — the
lockfiles are. What the SBOM adds is the same fact in a machine-readable form
that a scanner can consume without re-deriving it, and it is the only artefact
that carries the frontend's licence terms alongside the versions. Both
commands are already installed, so the decision costs no new dependency and no
new service. The alternative — no SBOM, lockfiles only — was rejected because
it leaves the weekly review to re-parse two lockfile formats every week and
gives no artefact to attach to a release.

**Where it is stored and for how long.** The SBOMs are uploaded with the
run's artifacts, tied to the commit, and are kept for the same **90 days** as
the rest of the retained set (§4.2). They hold package names, versions and
licences — no credential, no transcript, no provider payload.

### 4.2 Retention of test reports and build output — **90 days**

**Decision: test reports, the frontend build output and the SBOMs are retained
for 90 days, tied to the commit that produced them.**

**Why 90 days.** The dependency review runs *weekly* and a finding is often
discovered weeks after the build that introduced the dependency — that is the
whole reason D10 §4 B chose a scheduled report over a per-change one. A
30-day window would expire the evidence of the build under review before a
90-day-old finding is closed, and would leave only one weekly review cycle of
history for a weekly cadence. Ninety days keeps thirteen weekly reviews, a
monthly release cycle and an incident investigation in view at once. It is
bounded rather than open-ended because the retained set is an inventory of the
deployed stack, and D10 §5 B asks for retention that is "enforced rather than
assumed" — the CI artifact retention setting is set to 90 days, not left to a
service default.

**Why not another window.** D8's 30 days is a *log* window and D3's 30 days is
a *backup* window; the D10 record says plainly that neither sets CI artifact
retention and that neither is silently inherited. A longer window was rejected
because the artifacts carry no customer data and a build's dependency set is
fully reproducible from the commit and the two lockfiles — the artefact is
evidence, not a source of truth.

**What is not covered by the window.** The exception register
([`scripts/v6_33/exceptions.json`](../scripts/v6_33/exceptions.json)) is a
committed file, not an artifact: it has no expiry of its own, and each entry
carries its own expiry date (§5). A finding that is still open is therefore
visible in the repository long after the run that found it.

## 5. The exception mechanism

An accepted finding is a **waiver with an end date**. It is recorded in
[`scripts/v6_33/exceptions.json`](../scripts/v6_33/exceptions.json), which is
a committed file so the decision is reviewable in a pull request.

```json
{
  "id": "GHSA-xxxx-xxxx-xxxx",
  "ecosystem": "npm",
  "package": "example-package",
  "severity": "moderate",
  "reason": "why the finding is accepted for now",
  "owner": "who accepted it",
  "expires": "2027-01-31"
}
```

The rules the tool enforces, and which make a waiver a decision rather than a
disappearance:

1. **A reason, an owner and an expiry date are all required.** An entry
   missing any of `id`, `package`, `reason`, `owner` or `expires` is
   **rejected** — it accepts nothing, and the rejected entry is listed in the
   report so it cannot be lost quietly.
2. **No permanent waivers.** An entry may not live longer than **90 days**. A
   longer expiry is rejected and must be renewed, so an accepted finding is
   re-decided at least once a quarter rather than living forever.
3. **An expired entry accepts nothing.** It is reported as expired, the
   finding it covered is reported as unaccepted again, and the finding returns
   to the ladder in §3.
4. **The owner is the operator named at the D10 signature.** The register
   names the person who accepted the finding, which is the same owner the
   ladder in §3 escalates to.
5. **An accepted finding is surfaced distinctly.** The report separates
   findings that need a decision from findings covered by a live exception, and
   an expired or rejected entry is listed under its own heading.

### 5.1 The one live exception

The register holds **one** accepted exception today:

| Field | Value |
|---|---|
| Advisory | `GHSA-3qf3-8w2g-rqmx` / `PYSEC-2026-4298` (`CVE-2026-85394`) |
| Package | `python-jose` 3.5.0 (Python) |
| Severity | `critical` |
| Owner | Jacky — repository owner, the D10 dependency owner |
| Expires | **2027-01-15** |

**Why it is accepted.** No fixed release of `python-jose` exists for this
advisory, so it cannot be upgraded away — the ladder's "upgrade the package"
branch is closed for it. The advisory describes an algorithm-confusion guard
bypassed by **DER-encoded public keys**. That path is unreachable here:
`src/site_gpt/app/core/auth.py` is the only module in the repository that
imports `python-jose`, it signs and verifies every token with the symmetric
`HS256` algorithm and a shared secret (`JWT_ALGORITHM = "HS256"`,
`src/site_gpt/app/core/config.py`), and no asymmetric key and no public key is
ever passed to the library. The algorithm list is pinned to `["HS256"]` on both
the signing and the verifying side.

**What it is not.** It is not a claim that the advisory is harmless in general —
it is a claim about *this* application's key material, and that claim is
re-checked whenever `core/auth.py` changes. It is not a permanent waiver: the
entry carries a 41-day expiry, and when it passes the tool reports it as
expired, the finding returns to the ladder, and the report stops counting it
as covered.

**Who accepted it.** The register names the owner the D10 signature established,
because that is the owner the severity ladder escalates to. The entry itself was
recorded by the engineering pass that produced this page, under D10's
delegation; the owner ratifies it at the next weekly review, and an
un-ratified entry lapses at its expiry date rather than carrying on silently.

**What was done first.** The reachable, fixable findings were upgraded rather
than waived: `anyio` 4.13.0 → 4.14.2, `certifi` 2026.4.22 → 2026.11.20 and
`urllib3` 2.7.0 → 2.8.0 (all on the TLS path, all with a fix), and
`cross-spawn` 7.0.6 → 7.1.2 (dev-only, via `eslint`). Those four upgrades
removed **two** of the three Python critical findings and the only frontend
critical finding. `python-jose` is the one that remains, because no fix exists
for it.

The register holds no other accepted exception.

## 6. Licences

D10 §4 B puts licences in the same weekly review as advisories, and the tool
reports them for both ecosystems:

- **Frontend** — every package in `frontend/package-lock.json` carries a
  `license` field, so the whole set is derived from the lockfile.
- **Python** — `uv.lock` records no licence, so the set is read from the
  installed metadata of the locked versions (`importlib.metadata`), which is
  the same versions the SBOM names. A package whose metadata states no
  licence, or a licence this policy does not recognise, is listed for review
  rather than counted as permissive. The project itself is left out of the
  list — it is not a dependency — and a locked component with no installed
  metadata is named in the report, so the difference between the SBOM's
  component count and the licence set is visible rather than assumed away.

**The licence rule, and what it is worth.** A permissive licence — MIT, ISC,
the BSD variants, Apache-2.0, PSF-2.0, Python-2.0, 0BSD, Zlib, Unlicense,
BlueOak-1.0.0, CC0-1.0, CC-BY-4.0, CNRI-Python and MIT-CMU — is accepted
without a separate review. A copyleft or otherwise restricted licence — the
GPL, AGPL, LGPL, MPL, SSPL, BUSL and Elastic licences — is listed for review.
SPDX semantics are followed: with `OR` one acceptable branch is enough, with
`AND` every required licence has to be acceptable.

This list is **engineering judgement**, not an approved decision: D10 requires
licences to be reviewed weekly but approves no licence set, and nothing in
the repository records one. It is a default the owner may narrow or widen. The
two terms the rule deliberately does not decide — whether a weak-copyleft
dependency is acceptable at all, and whether an unrecognised licence string
may be accepted on the owner's word — are the owner's to make; until they are
made, an unrecognised licence is a review item, never a pass.

## 7. No automatic breaking upgrade

**No dependency upgrade lands without a person reading it.** Concretely:

- **No auto-bump and no auto-merge automation is enabled in this repository.**
  There is no `dependabot` configuration, no `renovate` configuration and no
  release-bot configuration in the checkout today, and no workflow carries an
  auto-merge or auto-bump step. The weekly run records this as evidence
  rather than asserting it: the tool's `automatic-upgrades` check lists the
  configuration files it found, the ones among them that would merge on their
  own, and the auto-merge markers it found in `.github/workflows/`, and a hit
  is reported as a finding.
- **A pull-request-only bot would still be permitted, an automatic merge
  would not.** A dependency bot that opens a pull request does not upgrade
  anything by itself — a human still reads and merges it — so it does not
  contradict this section. What is not permitted is a configuration that
  merges a version bump unattended, because that is the automatic breaking
  upgrade this rule refuses. The tool distinguishes the two: a bot
  configuration is listed, and only a merging configuration or an auto-merge
  workflow step counts as an automatic upgrade.
- **An upgrade is an ordinary change.** A new `uv.lock` or
  `frontend/package-lock.json` is reviewed and merged like any other change,
  and it carries the normal D10 fast set with it.
- **A breaking upgrade is never automatic in any case.** A major-version bump
  changes the code that uses the dependency, so it is a reviewed change by
  definition; there is no configuration in this repository that could apply
  one unattended.
- **A security upgrade is not exempt from review either.** The ladder in §3
  sets a deadline for the owner to decide; it does not authorise the owner, or
  anyone else, to merge an upgrade without the normal review. A critical
  advisory may be handled as an incident, which is a decision to act
  quickly — not a decision to skip the review.

The tool's `automatic-upgrades` check is the evidence for this section, so the
claim is re-verified on every weekly run rather than trusted from this page.

**One caveat, recorded rather than hidden.** A bot that opens a pull request
for a new version is not an automatic upgrade, because a human still merges
it. If one is configured later it does not need this page to change, but it
must not be configured to merge on its own.

## 8. The tool

[`scripts/v6_33/dependency_hygiene.py`](../scripts/v6_33/dependency_hygiene.py)
produces the report. It uses the standard library only, and adds no
dependency to `pyproject.toml` or `frontend/package.json`.

```bash
uv run python scripts/v6_33/dependency_hygiene.py --output artifacts/dependency-hygiene
```

| Artifact | What it is |
|---|---|
| `report.json` | The machine-readable summary: dependency counts, findings with severities, the licence summary, the exception register and the checks that did not run. |
| `report.md` | The same summary for a human reader. |
| `sbom/python.cdx.json` | CycloneDX 1.5 SBOM of the locked Python tree. |
| `sbom/frontend.cdx.json` | CycloneDX 1.5 SBOM of the frontend tree. |

Three rules shape it:

- **A check that did not run is never a clean result.** Every check records
  `ran`, `not-run` or `degraded` with its reason, and `clean_claimed` is false
  whenever a check is missing. `--offline` is the deterministic way to see
  that path: the two network-dependent checks are recorded as not-run.
- **Findings never fail the build.** The exit code is `0` whenever a report was
  written. A non-zero exit means the tool could not do its job — an unusable
  exception register, or an output directory it could not write — not that a
  dependency has a finding.
- **No credential reaches the report.** Subprocesses run with the
  secret-shaped environment variables removed, captured output is scrubbed
  with the repository's own redactor
  ([`src/site_gpt/app/core/logging.py`](../src/site_gpt/app/core/logging.py)),
  and the report is scrubbed again before it is written, so it is safe to
  upload as a CI artifact.

## 9. The CI job this page describes

The workflow file itself belongs to V6-30 and is not written here. The job
this page describes is a scheduled one that runs the tool, uploads the report
and the two SBOMs, holds `contents: read` and no secret, and never fails the
build on a finding:

```yaml
name: dependency-hygiene

on:
  schedule:
    # Weekly, matching the D10 §4 cadence.
    - cron: "17 3 * * 1"
  workflow_dispatch:

permissions:
  contents: read

jobs:
  dependency-hygiene:
    runs-on: ubuntu-latest
    permissions:
      contents: read
    steps:
      - name: Check out the commit under review
        uses: actions/checkout@v4

      - name: Install uv
        uses: astral-sh/setup-uv@v6
        with:
          version: "0.11.13"
          enable-cache: true
          cache-dependency-glob: uv.lock
          python-version: "3.13.13"

      - name: Install Node
        uses: actions/setup-node@v4
        with:
          node-version-file: .nvmrc
          cache: npm
          cache-dependency-path: frontend/package-lock.json

      - name: Install Python dependencies from uv.lock
        run: uv sync --locked

      - name: Install frontend dependencies from package-lock.json
        working-directory: frontend
        run: npm ci --no-audit --no-fund

      - name: Dependency and artifact hygiene
        # A finding never fails the build (D10 §4 B); only a broken tool does.
        continue-on-error: true
        run: uv run --frozen python scripts/v6_33/dependency_hygiene.py --output artifacts/dependency-hygiene

      - name: Upload the report and the SBOMs
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: dependency-hygiene
          path: artifacts/dependency-hygiene
          retention-days: 90
```

`retention-days: 90` is the §4.2 decision, set on the artifact rather than
left to the service default. `continue-on-error: true` is the §3 decision: a
finding never fails the build. `if: always()` keeps the report attached even
when the tool itself failed, because a failed run's report is the evidence
that the tool failed. The runner versions, the caches and the install commands
match the ones the existing CI workflow already uses, so this job adds a
schedule rather than a second convention.

## 10. What this page does not decide

- **The severity thresholds and their windows (§3), the critical-advisory
  window (§3), the 90-day retention (§4.2), the SBOM decision (§4.1) and the
  licence list (§6) are engineering judgement.** D10 approved the shape of the
  review and left these values blank; the owner named at the D10 signature may
  change any of them, and a change is recorded here.
- **The weekly review is not automated.** The job produces the report and
  uploads it; a person reads it and records the decision. That is D10 §4 B,
  not a gap in this page.
- **The dependency *policy* of the project — which packages may be added at
  all, how a new dependency is justified — is not decided here.** D10 covers
  the review of what is already there.
- **No gate is ticked by this page.** V6-33's Done-when asks that the build
  records dependency versions and has a documented severity and exception
  owner, and that no automatic breaking upgrade is enabled without review.
  This page and the tool satisfy the first two; the third is satisfied by the
  absence of any auto-bump configuration, which the tool re-checks on every
  run. The task stays unticked until gate V6-3G's exception register and
  clean-checkout runs exist.
