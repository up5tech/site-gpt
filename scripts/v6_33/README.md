# V6-33 — dependency and artifact hygiene

The tool behind the weekly dependency review that
[Recorded decision D10](../../docs/preflight-v6.md#recorded-decision-d10) chose
(§4 **B**): vulnerability advisories and licence terms for the Python and the
frontend dependencies, read by the operator named at signature, **never failing
a build**.

The policy it implements is [`docs/dependency-hygiene-v6.md`](../../docs/dependency-hygiene-v6.md).

## Running it

```bash
uv run python scripts/v6_33/dependency_hygiene.py --output artifacts/dependency-hygiene
```

`--output` is required: the report is written outside the working tree so it is
never committed by accident. `--offline` skips the two checks that need the
network (`uv audit` and `npm audit`) and records them as **not-run** with the
reason, which is the honest state when the advisory service cannot be reached.

The script needs `uv` and `npm` on the path, the committed `uv.lock` and
`frontend/package-lock.json`, and an installed `frontend/node_modules` tree for
`npm sbom` to walk.

## What it writes

| Artifact | What it is |
|---|---|
| `report.json` | the machine-readable summary — counts, findings, licences, exceptions, and the checks that did not run |
| `report.md` | the same summary for a human reader |
| `sbom/python.cdx.json` | CycloneDX 1.5 SBOM of the locked Python tree (`uv export --format cyclonedx1.5`) |
| `sbom/frontend.cdx.json` | CycloneDX 1.5 SBOM of the frontend tree (`npm sbom --sbom-format cyclonedx`) |

## The rules it keeps

* **A check that did not run is never a clean result.** Every check records
  `ran`, `not-run` or `degraded` with its reason, and `report.json`'s
  `clean_claimed` is false whenever a check is missing. An unreviewed week
  never looks like a clean one.
* **Findings never fail the build.** The exit code is `0` whenever a report was
  written, however many findings it holds. Exit code `2` means the tool could
  not do its job — an unusable exception register or an unwritable output
  directory — not that a dependency has a finding.
* **No credential reaches the report.** Subprocesses run with the
  secret-shaped environment variables removed, captured output is scrubbed with
  the repository's own redactor (`src/site_gpt/app/core/logging.py`), and the
  report is scrubbed again before it is written, so it is safe to upload as a CI
  artifact.

## The exception register

[`exceptions.json`](exceptions.json) holds the accepted findings. An entry is
only a waiver when it carries all three of a reason, an owner and an expiry
date:

```json
{
  "schema_version": 1,
  "exceptions": [
    {
      "id": "GHSA-xxxx-xxxx-xxxx",
      "ecosystem": "npm",
      "package": "example-package",
      "severity": "moderate",
      "reason": "why the finding is accepted for now",
      "owner": "who accepted it",
      "expires": "2027-01-31"
    }
  ]
}
```

An entry missing any of `id`, `package`, `reason`, `owner` or `expires` is
rejected, an entry whose expiry has passed is reported as expired and accepts
nothing, and no entry may live longer than 90 days — a waiver with no end date
is a permanent waiver, which the policy does not allow.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | a report was written — findings or not |
| 2 | the exception register is unusable, or the output could not be written |
