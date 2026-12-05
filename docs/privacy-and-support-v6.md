# V6 privacy, support and customer-facing readiness (Track A)

| | |
|---|---|
| Status | **Draft for owner sign-off (2026-12-05).** The *facts* below are approved by the recorded pre-flight decisions (D1, D3, D6, D7, D8, D11, D13). The **published wording is not yet approved** — see [§6](#6-what-still-needs-sign-off). V6-41 stays unticked until that sign-off exists. |
| Scope | **Track A only**: hosted core, `BILLING_ENABLED=false`, `PLATFORM_CONSOLE_ENABLED=false` (D1). Track B, Stripe and the platform console are out of scope; D12 is not applicable because Track B was not chosen. |
| Owner | **Jacky** — repository owner, recorded as the single approver for all roles (product, infrastructure, security, privacy, engineering, support) in [`docs/preflight-v6.md`](preflight-v6.md) → Recorded decisions. A single-person approval is recorded as such and is **not** independent review. |
| Launch cohort | Vietnam (D1). Public registration is open; an empty public plan catalog is accepted, so the pricing page shows its "being finalised" state. |
| What this document is | The publishable customer-facing content (privacy notice, support details, subprocessors, retention language) plus the internal facts each statement rests on, so a reviewer can check every sentence against the code or a decision. |
| What it is not | It is not legal advice, not a compliance attestation, and not evidence that the text has been approved. Nothing here creates a warranty, a service level or a certification. |

---

## 1. Privacy notice (publishable text)

> **What we collect.** When you use the Site GPT assistant on a website, we store the
> conversation: the questions a visitor asks, the answers the assistant returns, and —
> where the visitor chooses to leave it — a contact name and email address so a support
> team can follow up. On the tenant side we store the content you ingest (web pages,
> uploaded documents, and the documents you import from Google Drive, YouTube or Notion),
> along with your account, your company's settings and your API keys.
>
> **Why we collect it.** Conversation content exists so the assistant can answer from
> your own material and so you can review what was asked. Contact details exist so a
> reply can reach the person who asked. Your ingested content exists so the assistant
> has something to answer from.
>
> **Who can see it.** The tenant that owns the website whose content was used can see
> that conversation, its messages and any contact details in its own console. The
> operator of this deployment can see it only where a support request requires it, and
> that access is not separately logged today (a recorded residual — see
> [`docs/risk-register-v6.md`](risk-register-v6.md) → R10).
>
> **How long we keep it.** A tenant's own retention setting controls how long
> conversations, contacts, feedback, handoffs, digests and topic clusters are kept
> before they are deleted. Where a tenant has not set one, nothing is deleted on a
> timer. Administrative audit records are kept for one year. Backups are kept for 30
> days, so data deleted from the live database can still exist inside a backup until
> that backup expires.
>
> **If we have to restore from a backup.** A catastrophic recovery restores the most
> recent backup, which is at most 24 hours old. Data written in that window may be
> lost, and the restore itself is expected to complete within 8 hours. Neither figure
> is a guarantee for a specific incident, and neither replaces the retention
> controls above.
>
> **What you can ask for.** A tenant administrator can export the personal data held
> for their company, and can erase a conversation or a contact. Export and erasure are
> company-scoped: they never reach another tenant's data.
>
> **Who to contact.** The privacy owner for this deployment is Jacky, reachable at
> `tdhungit@gmail.com`.

**Where each sentence is grounded.** "Conversation content … contact name and email"
— `src/site_gpt/app/api/routes.py` (`chat_messages`, `contacts`). "Ingested content"
— `src/site_gpt/app/models.py` (`documents`, `extra_documents`, `attachments`).
"Export and erasure are company-scoped" — `src/site_gpt/app/api/privacy.py`; a
foreign `website_id` is a 404, not a 403. "Audit records are kept for one year" —
`AUDIT_RETENTION_DAYS` (default `365`) in `src/site_gpt/app/core/config.py`, enforced
by `services/audit.purge_expired`. "Backups are kept for 30 days" — D3/D7. The
restore figures are D3's recorded objectives: **RPO 24h** and **RTO 8h**, which are
operational objectives rather than a contractual commitment — see the claim table in
[§5](#5-claims-this-product-does-not-make).

## 2. Retention language (publishable table)

| What | How long | Where it is set and enforced |
|---|---|---|
| Conversations, contacts, feedback, handoffs, digests, topic clusters | The tenant's own `retention_days` policy. **The shipped default is `0` — meaning nothing is deleted on a timer** — and the tenant can change it in Settings → Privacy. | `api/setting.py` (`"retention_days": "0"`), `services/retention.py`, `worker.py`'s daily retention job. `POST /api/privacy/retention` previews the effect (`dry_run`) before it is applied. |
| Tenant admin audit records (who created a user, changed a setting, exported or erased data) | **1 year** | `AUDIT_RETENTION_DAYS` (default `365`), `services/audit.purge_expired` |
| Integration delivery rows (a lead copied out for a retry) | **30 days** after they settle | `DELIVERY_RETENTION_DAYS` (default `30`), `services/retention.py` |
| Digest recipient rows (an address plus the outcome of a send) | **30 days**; the address is cleared as soon as the send is confirmed | `DELIVERY_RETENTION_DAYS`, `services/digest.py`, `services/retention.py` |
| Application logs | **30 days** — a deployment-level setting, not an application one | D8. The application writes one redacted JSON event per line (`src/site_gpt/app/core/logging.py`); how long the platform keeps them is the operator's configuration. |
| Backups | **30 days** | D3/D7 — a managed-service lifecycle rule. The application does not run a backup scheduler. |

**Deletion and backups.** A row deleted from the live database by the retention job,
by an erasure request or by a tenant's purge **remains inside a backup until that
backup expires** (30 days). This is stated here rather than hidden because it is the
difference between "deleted" and "no longer recoverable by us".

## 3. Subprocessors and data flow (publishable text)

A tenant's data leaves this deployment only to the services below, and only to the
extent their own configuration uses them.

| Service | Purpose | Data it receives | Configured for this launch? |
|---|---|---|---|
| LLM provider (OpenAI or an OpenAI-compatible endpoint) | Produce the assistant's answer | The retrieved passages from the tenant's own content plus the conversation so far | Yes — the chat provider is selected by `LLM_AI` |
| Embedding provider (selected independently by `EMBEDDING_AI`) | Turn ingested content and questions into vectors for retrieval | The text being embedded | Yes — the embedding provider is selected by `EMBEDDING_AI` |
| SMTP/mail provider | Deliver the weekly digest and transactional mail | The recipient address, the company name and the digest body | Yes, if digests are enabled for a tenant |
| Google Drive | Import a document as a source | The file the tenant points at, using that tenant's own integration credential | Only if a tenant connects it |
| YouTube | Import captions as a source | The video's captions | Only if a tenant connects it |
| Notion | Import a page or database as a source | The page or database the tenant points at, using that tenant's own integration token | Only if a tenant connects it |
| Stripe | Payments | — | **No.** Billing is off for Track A (D1/D12), so no Stripe credential is present and no payment data is processed. |
| Platform operator console | Operator actions | — | **No.** `PLATFORM_CONSOLE_ENABLED=false` for Track A (D5). |

The source integrations are **supported by the code**, not necessarily **configured in
the deployment** — a tenant must connect one before that path carries anything, and a
deployment with no such credential cannot use it. The integration token belongs to the
tenant, is stored per company and is never returned by a read route.

**Support tooling.** The operator of this deployment has no separate support
dashboard: a support request is handled with the same database access the operator
role already has. That access is **not** written to the tenant audit log today — the
recorded residual in [`docs/risk-register-v6.md`](risk-register-v6.md) → R10.

## 4. Support details (publishable text)

> **Contact.** `tdhungit@gmail.com`.
> **Hours.** Monday to Friday, 09:00–17:00 ICT (UTC+7).
> **What to expect.** We acknowledge your message within **one business day**. We do
> **not** promise a resolution time, and there is no deputy contact for this
> deployment.
> **If your data is involved.** Write to the same address with "data request" in the
> subject. A tenant administrator can export or erase their own company's data from
> the console without waiting for a reply; a request from someone who is not an
> administrator of the company is handled by the privacy owner under the same terms.

**Grounding.** Every element of this section is D11, approved 2026-11-24: support
owner Jacky, `tdhungit@gmail.com`, Mon–Fri 09:00–17:00 ICT, acknowledgement within 1
business day, no resolution commitment, no deputy. The residual (no deputy, no
resolution commitment) is owned to **2027-02-28** in
[`docs/risk-register-v6.md`](risk-register-v6.md).

**How the support address reaches the page.** The address is an **operator setting**,
not a hard-coded constant:

1. The operator sets `support_contact_email` in the platform console
   (`services/platform_settings.py`, `PUBLIC_KEYS` — the only two keys
   `GET /api/public/config` may ever return).
2. `GET /api/public/config` answers anonymously with
   `{"status_message": "", "support_email": "…"}` (`api/public_config.py`,
   `schemas/platform.py::PublicConfig`).
3. `frontend/src/components/PublicLayout.tsx` renders the address in the public
   footer **only when it is non-empty** — an unset key simply hides the element.

**Operator check, end to end.** Set `support_contact_email` to `tdhungit@gmail.com`
in the platform console, then:

```bash
curl -sS https://<api-origin>/api/public/config
# {"status_message":"","support_email":"tdhungit@gmail.com"}
```

Open the public site (`/` or `/pricing`) and confirm the footer shows the address as
a `mailto:` link. Clear the setting and confirm the footer element disappears and
the endpoint returns an empty string. This is the end-to-end check V6-41 asks for; it
is a **manual operator step** on the deployed environment, because the platform
console is off by default and the setting is stored in the database.

## 5. Claims this product does not make

The following must not appear in the landing page, the pricing page, the console, an
email, a README or any other customer-facing text. Each is checked by a test, not by
a person remembering:

| Not claimed | Why | Pinned by |
|---|---|---|
| Any certification or compliance badge (SOC 2, ISO 27001, HIPAA, GDPR "compliant") | No compliance certification exists or is claimed. | `tests/test_identity_copy.py`, `tests/test_v6_43_incident_runbooks.py` |
| A second factor, MFA or SSO for tenant users | Deferred under D13 to 2027-02-28; a stolen password is currently a full takeover of that tenant. | `tests/test_identity_copy.py`, [`docs/risk-register-v6.md`](risk-register-v6.md) → R13 |
| An uptime guarantee or SLA | 99.5% monthly availability is an **operational objective** recorded in D3, not a contractual commitment. | `tests/test_v6_43_incident_runbooks.py` |
| A price or a plan | The public plan catalog is empty (D1); the pricing page shows its "being finalised" state. | `frontend/src/pages/Pricing.tsx` (renders only `GET /api/plans`) |
| Paid billing, subscriptions, a billing portal or a Stripe checkout | Billing is off for Track A (D1). | `api/billing.py` (404 while `BILLING_ENABLED=false`) |
| Operator-console or platform-owner access for tenants | The console is off (D5) and is not a tenant role. | `api/platform.py`, `tests/test_platform_owner.py` |
| That uploaded files are malware-scanned | There is no scanner (D6); uploads are admin-only and format-limited, and that residual is owned to 2027-02-28. | [`docs/risk-register-v6.md`](risk-register-v6.md) → R9 |

## 6. What still needs sign-off

The recorded decisions approved the **facts** — who the support owner is, what data
is processed, how long it is kept, what the launch scope is. They did not approve
**the sentences**. V6-41's Done-when is that "product/legal/privacy/support owners
approve the actual copy", so the following must be obtained before V6-41 is ticked:

1. **The privacy notice text** in [§1](#1-privacy-notice-publishable-text) — reviewed
   and approved as publishable wording.
2. **The retention table** in [§2](#2-retention-language-publishable-table) — in
   particular the statement that the shipped `retention_days` default is `0`, so
   nothing is deleted on a timer unless a tenant sets a policy.
3. **The subprocessor table** in [§3](#3-subprocessors-and-data-flow-publishable-text) —
   in particular which providers this deployment actually configures. The table lists
   what the code supports; the deployment's configured subset is an operator fact and
   must be confirmed against the real environment.
4. **The support text** in [§4](#4-support-details-publishable-text) — approved as
   publishable wording, including the explicit "no resolution commitment".
5. **The end-to-end support check** in [§4](#4-support-details-publishable-text) —
   performed on the deployed environment and its result pasted beside this section.

Until those five exist, the copy in §1–§4 is a **draft**: it is accurate against the
code and the decisions as of 2026-12-05, but it is not published copy, and no page
in the product links to it yet.

### Sign-off block — unsigned

| Item | Approver | Role | Date | Evidence |
|---|---|---|---|---|
| Privacy notice wording (§1) | — | Privacy owner | — | — |
| Retention table (§2) | — | Privacy owner | — | — |
| Subprocessor list and configured subset (§3) | — | Privacy owner + operator | — | — |
| Support wording (§4) | — | Support owner | — | — |
| End-to-end support check performed (§4) | — | Operator | — | — |
| Release to the public site (the pages that carry this copy) | — | Product owner | — | — |

**Nothing above may be marked approved by an agent.** Approval is the owner's act;
an agent filling in this table would defeat the control the table exists to provide.

## 7. Related records

- [`docs/preflight-v6.md`](preflight-v6.md) → Recorded decisions — D1 (scope and data
  categories), D3 (objectives and retention), D6 (uploads), D7 (retention, audit
  retention, privacy owner), D8 (logging), D11 (support), D13 (deferrals).
- [`docs/risk-register-v6.md`](risk-register-v6.md) — R9 (unscanned uploads), R10
  (unaudited support-side access), R13 (no second factor).
- [`docs/security.md`](security.md) — the control-by-control table, the "Session
  incidents" runbook and the data inventory.
- [`docs/incident-runbook-v6.md`](incident-runbook-v6.md) — the operator actions for a
  data incident, credential compromise and outage.
- [`docs/release-v5.md`](release-v5.md) — the earlier release checklist; its commercial
  and Stripe rows remain **NO-GO** and are not reopened by Track A.
