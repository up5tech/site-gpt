#!/usr/bin/env python
"""Check the internal links of the V6 decision and risk documents (V6-31 prep).

The checked set is every page under `docs/`, every plan under `plans/` and
`README.md` — Markdown that points at each other's sections and, in the risk
register, at individual table rows. Nothing renders them in CI, so a
reworded heading or a moved file breaks a link silently. This script resolves
every relative link those documents carry, and fails on:

* a link whose file does not exist, resolved from the linking document's own
  directory;
* a link whose `#fragment` matches no heading and no explicit
  `<a name="..."></a>` anchor in the target file;
* a fragment that matches a heading slug used more than once in the target, so
  the reader lands on whichever copy GitHub numbered first;
* a `docs/` page no scanned document links to. A page linked from any scanned
  document counts, whether or not that document is itself linked from README —
  the rule is that some page in the run points at it. A page no document links
  but one names in prose is reported as a note, naming that document, rather
  than a failure: it is findable, just not by following a link. The check needs
  README in the run to mean anything, so it is skipped without it;
* a plain-text reference to a repository document (`docs/platform.md`,
  `plans/PLAN_V4.md`, `README.md`) whose file does not exist. The record also
  names documents without a Markdown link — `docs/security.md` points at
  `docs/platform.md` and `docs/billing.md` that way — and those were invisible to
  a link-only check. These references are repo-relative by convention, so they
  resolve from the repository root, not from the linking document;
* a risk row in `docs/risk-register-v6.md` without its own `<a name="rN">`
  anchor, or with an anchor naming a different row — the rows are table rows,
  so their anchors are hand-written and can be dropped without any heading
  changing. The rows are read from the register itself, so a row added later is
  checked without this script being edited;
* a sentence or table row that says a still-pending decision is open,
  unapproved or undecided without linking its pending record. A decision has one
  record section in `docs/preflight-v6.md`, headed `PENDING — Recorded decision
  DN`; every other page states its status and points there. A bare "D9 open"
  sentence is a status the record does not support and one nothing else corrects
  at signing, so it fails here. Only phrasings that put the decision itself in
  front of the verb count ("D9 remains open", "D10 stays **UNAPPROVED**", a
  `**UNAPPROVED**` status cell in that decision's row): "public registration is
  open" and "the rest stays open in PLAN_V5" say something else, and "blocked on
  D9" says what waits on the decision rather than what its state is. The
  decision's own record section is exempt — it is where the status is stated,
  not restated — and the rule retires for a decision once its heading is renamed
  at signature, because the pending anchor it enforces no longer exists.

It also checks the decision-to-risk mapping the record keeps in three places,
and fails when they disagree: the risks an appendix actually references must be
exactly the risks its register cell lists, each of those risk rows must name the
decision back in its evidence cell, and the appendix's sign-off item must copy
the approval into every risk the cell names. A risk mention in an appendix only
counts as a reference when it links to the row or when its sentence introduces
it as this decision's risk row or a recorded residual, so an incidental "see R3
for the gate" cannot widen a cell. References written "V5 D10–D12" name V5's
decisions and are ignored.

External links (`http:`, `https:`, `mailto:`) are counted and skipped: this is
an offline check with no network access.

Usage (from anywhere; paths resolve against this file):

    uv run python scripts/check_v6_doc_links.py
    python3 scripts/check_v6_doc_links.py docs/preflight-v6.md   # extra files

Exit status is 0 when every link resolves and 1 when any check fails, so it can
be wired into a CI step as-is. It writes nothing and needs no dependencies
beyond the standard library.
"""

from __future__ import annotations

import re
import sys
import urllib.parse
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Every page under `docs/` and every plan under `plans/` is scanned, plus
# README. A hand-kept list had to be extended each time a document gained a link
# — the four that only ever appeared as link targets (`api-v1.md`, `billing.md`,
# `platform.md`, `worker-delivery.md`) went unchecked for exactly that reason.
# The older plans are scanned on the same terms as V6: their plain-text
# references are what a maintainer follows, historical or not. Only Markdown at
# the top of each directory is included: subdirectories would need a policy of
# their own. Order is for the report only.
def default_documents(root: Path) -> tuple[str, ...]:
    pages = sorted(
        path.relative_to(root).as_posix()
        for directory in (root / "docs", root / "plans")
        for path in directory.glob("*.md")
    )
    return (*pages, "README.md")


DOCUMENTS = default_documents(REPO_ROOT)

PREFLIGHT = "docs/preflight-v6.md"
RISK_REGISTER = "docs/risk-register-v6.md"
# A risk row is a table line whose ID cell is the bold `**RN**` label, with the
# row's anchor — when it has one — sitting in front of it.
RISK_ROW = re.compile(r'^\| (?:<a name="([^"]+)"></a>)?\*\*(R\d+)\*\* \|', re.MULTILINE)

# `[text](target)` and `[text](target "title")`, but not `![alt](image)`.
LINK = re.compile(r'(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+"[^"]*")?\)')
CUSTOM_ANCHOR = re.compile(r'<a name="([^"]+)"></a>')
# A repository document named in prose or backticks, not as a link target.
PLAIN_DOC = re.compile(
    r"(?<![\w/.-])((?:docs|plans)/[A-Za-z0-9._/-]+\.md|README\.md)"
)
EXTERNAL = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//)", re.IGNORECASE)

# A pending decision's record heading. The anchor a status sentence must link is
# this heading's slug; once the heading is renamed at signature the rule retires
# for that decision, because the record it pointed at is no longer pending.
PENDING_RECORD_HEADING = re.compile(
    r"^#{2,3} PENDING — Recorded decision (D\d+)$", re.MULTILINE
)
# The decision's own record section — and the plan's copy of it — states the
# status deliberately, so it is where the rule must not look.
RECORD_BLOCK = re.compile(
    r"^#{2,3} (?:PENDING — Recorded decision|Recorded decision) (D\d+)$"
    r"|^### (D\d+) — (?:text to record|recorded answer)"
)
# Phrasings that assert a decision's approval state, with the decision in front of
# the verb so unrelated "is open" clauses cannot misfire. A table status cell
# counts on its own: the register row carries the decision in another cell.
STATUS_PHRASE = re.compile(
    r"\bD\d+(?:\s*/\s*D\d+)?\s+(?:is|are|remains?|stays?|stay|remain)\s+\*{0,2}"
    r"(?:open|unapproved|undecided|not\s+decided)\b"
    r"|\bD\d+\s+\*{0,2}(?:open|unapproved|undecided)\b"
    r"|\bPENDING\s+SIGNATURE\b"
    r"|\bnot\s+yet\s+recorded\b"
    r"|\|\s*\*\*UNAPPROVED\*\*",
    re.IGNORECASE,
)

# The decision register's header, the appendix headings and the sign-off item
# that copies an approval into the risk rows.
REGISTER_HEADER = "| ID | Question | Status | Risk rows |"
APPENDIX_HEADING = re.compile(r"^## Appendix — (D\d+) decision brief", re.MULTILINE)
RISK = re.compile(r"\bR(\d+)\b")
DECISION = re.compile(r"\bD(\d+)\b")
COPY_LIST = "copied into"
# "V5 D10–D12" and "V5 D11" are V5's decision numbers, not this record's.
V5_DECISION = re.compile(r"V5 D\d+(?:\s*[–—-]\s*D\d+)?")
# A mention counts as a reference only as a link to the row, or in a sentence
# that introduces it as this decision's row or a residual recorded against it.
RISK_REFERENCE = re.compile(r"\[(?:risk )?R\d+\]\(risk-register-v6\.md#r\d+\)")
FRAMING = re.compile(
    r"risk rows?|the rows\b|residual|recorded against|accepted against", re.IGNORECASE
)
SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


def github_slug(heading: str) -> str:
    """The slug GitHub derives from a heading's text.

    Punctuation is dropped, runs of whitespace are *not* collapsed, and every
    remaining space becomes one hyphen — so an em dash surrounded by spaces
    yields the double hyphen the V6 appendix anchors rely on.
    """
    return re.sub(r"[^\w\s-]", "", heading.strip().lower()).replace(" ", "-")


def heading_slugs(text: str) -> Counter[str]:
    """Every heading slug in a document, counted (duplicates are ambiguous)."""
    slugs: Counter[str] = Counter()
    for line in text.splitlines():
        if line.startswith("#"):
            slugs[github_slug(line.lstrip("#").strip())] += 1
    return slugs


def custom_anchors(text: str) -> set[str]:
    return set(CUSTOM_ANCHOR.findall(text))


def risk_rows(text: str) -> list[tuple[str, str | None]]:
    """Each risk row in the register as (row name, anchor found in its ID cell)."""
    return [(match.group(2), match.group(1)) for match in RISK_ROW.finditer(text)]


def by_number(name: str) -> int:
    """Sort key for D1..D13 / R1..R12, so 10 comes after 9."""
    return int(name[1:])


def plain_risks(text: str) -> set[str]:
    """Every risk ID in the text, however it is written."""
    return {f"R{number}" for number in RISK.findall(text)}


def referenced_risks(text: str) -> set[str]:
    """The risks an appendix refers to, ignoring incidental mentions.

    A sentence counts when it links to the row or frames the mention as this
    decision's risk row or a residual recorded against it; a passing "see R3
    for the gate" elsewhere in the section does not.
    """
    found: set[str] = set()
    for sentence in SENTENCE.split(text):
        if RISK_REFERENCE.search(sentence) or FRAMING.search(sentence):
            found |= plain_risks(sentence)
    return found


def v6_decisions(text: str) -> set[str]:
    return {f"D{number}" for number in DECISION.findall(V5_DECISION.sub("", text))}


# Status sentences are checked on the pages that carry this record's decisions.
# The V5 plan and the V5 documents use the same D-numbers for V5's decisions, so
# "D10–D12 are unapproved" there is a different D10: out of scope by name rather
# than by hoping the wording differs. The two V6 pages whose filenames do not
# say so are named here.
STATUS_PAGE_EXTRA = (
    "README.md",
    "docs/decision-d9-delivery.md",
    "docs/worker-delivery.md",
)


def status_pages(root: Path) -> set[str]:
    """The pages whose decision statuses are this record's."""
    pages = {
        path.relative_to(root).as_posix() for path in (root / "docs").glob("*v6*.md")
    }
    pages.add("plans/PLAN_V6.md")
    pages.update(STATUS_PAGE_EXTRA)
    return pages


def pending_records(preflight_text: str) -> dict[str, str]:
    """Each still-pending decision, and the anchor a status sentence must link.

    Read from the headings themselves, so a decision that is signed — D1–D8, D11
    and D13 now — is out of scope without being named here.
    """
    return {
        match.group(1): github_slug(match.group(0).lstrip("#").strip())
        for match in PENDING_RECORD_HEADING.finditer(preflight_text)
    }


def record_block_lines(text: str) -> dict[int, str]:
    """Line index -> decision, for the lines inside a decision's record block."""
    inside: dict[int, str] = {}
    decision: str | None = None
    level = 0
    for index, line in enumerate(text.splitlines()):
        match = RECORD_BLOCK.match(line)
        if match:
            decision = next(group for group in match.groups() if group)
            level = len(line) - len(line.lstrip("#"))
            inside[index] = decision
            continue
        if line.startswith("#"):
            if decision is not None and len(line) - len(line.lstrip("#")) <= level:
                decision = None
        if decision is not None:
            inside[index] = decision
    return inside


def status_failures(name: str, text: str, records: dict[str, str]) -> list[str]:
    """Status statements that do not link the decision's own record.

    A table line is one unit, because a register row states its decision and its
    status in different cells; prose is split into sentences, so a link in the
    next sentence cannot excuse a status sentence that has none.
    """
    exempt = record_block_lines(text)
    failures: list[str] = []
    for index, line in enumerate(text.splitlines()):
        if index in exempt:
            continue
        units = [line] if line.lstrip().startswith("|") else SENTENCE.split(line)
        for unit in units:
            if not STATUS_PHRASE.search(unit):
                continue
            for decision in sorted(v6_decisions(unit), key=by_number):
                anchor = records.get(decision)
                if anchor is None or f"#{anchor})" in unit:
                    continue
                failures.append(
                    f"{name}:{index + 1}: states {decision}'s status without linking"
                    f" #{anchor}"
                )
    return failures


def decision_register(text: str) -> dict[str, set[str]]:
    """Each register row as decision -> the risks its Risk rows cell names."""
    lines = text.splitlines()
    header = next(
        (index for index, line in enumerate(lines) if line.startswith(REGISTER_HEADER)),
        None,
    )
    if header is None:
        return {}
    rows: dict[str, set[str]] = {}
    for line in lines[header + 2 :]:
        if not line.startswith("|"):
            break
        cells = line.split("|")
        if len(cells) < 5:
            continue
        decision = v6_decisions(cells[1])
        if len(decision) != 1:
            continue
        rows[decision.pop()] = plain_risks(cells[4])
    return rows


def appendix_sections(text: str) -> dict[str, str]:
    """Each appendix body, keyed by its decision, without the heading itself."""
    matches = list(APPENDIX_HEADING.finditer(text))
    sections: dict[str, str] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections[match.group(1)] = text[match.end() : end]
    return sections


def risk_row_decisions(text: str) -> dict[str, set[str]]:
    """Each register row as risk -> the decisions its own row names."""
    rows: dict[str, set[str]] = {}
    for line in text.splitlines():
        match = RISK_ROW.match(line)
        if match:
            rows[match.group(2)] = v6_decisions(line)
    return rows


def mapping_failures(register_text: str, preflight_text: str) -> tuple[list[str], int]:
    """Return the disagreements between the register and the appendices."""
    cells = decision_register(preflight_text)
    sections = appendix_sections(preflight_text)
    backwards = risk_row_decisions(register_text)
    failures: list[str] = []

    if not cells:
        failures.append(f"{PREFLIGHT}: no decision register table found to check")
    if not sections:
        failures.append(f"{PREFLIGHT}: no appendix headings found to check")

    pairings = 0
    for decision in sorted(cells, key=by_number):
        risks = cells[decision]
        pairings += len(risks)
        section = sections.get(decision)
        if section is None:
            failures.append(f"{PREFLIGHT}: {decision} has a register row but no appendix")
            continue

        referenced = referenced_risks(section)
        unlisted = sorted(referenced - risks, key=by_number)
        unreferenced = sorted(risks - referenced, key=by_number)
        if unlisted:
            failures.append(
                f"{PREFLIGHT}: {decision}'s appendix names {', '.join(unlisted)}"
                " but its register cell does not"
            )
        if unreferenced:
            failures.append(
                f"{PREFLIGHT}: {decision}'s register cell names {', '.join(unreferenced)}"
                " but its appendix does not reference it"
            )

        for risk in sorted(risks, key=by_number):
            if decision not in backwards.get(risk, set()):
                failures.append(
                    f"{RISK_REGISTER}: {risk} does not name {decision} back in its row"
                )

        copies = [line for line in section.splitlines() if COPY_LIST in line]
        if not copies:
            failures.append(
                f"{PREFLIGHT}: {decision} has no sign-off item copying the approval"
                " into its risk rows"
            )
            continue
        omitted = sorted(risks - plain_risks("\n".join(copies)), key=by_number)
        if omitted:
            failures.append(
                f"{PREFLIGHT}: {decision}'s sign-off copy list omits {', '.join(omitted)}"
            )

    for decision in sorted(sections, key=by_number):
        if decision not in cells:
            failures.append(f"{PREFLIGHT}: {decision} has an appendix but no register row")

    for risk in sorted(backwards, key=by_number):
        for decision in sorted(backwards[risk], key=by_number):
            if risk not in cells.get(decision, set()):
                failures.append(
                    f"{RISK_REGISTER}: {risk} names {decision}, whose register cell"
                    f" does not list {risk}"
                )

    return failures, pairings


class Document:
    """One Markdown file: its resolved anchors and the links it carries."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.text = path.read_text(encoding="utf-8")
        self.slugs = heading_slugs(self.text)
        self.anchors = custom_anchors(self.text)

    def resolves(self, fragment: str) -> bool:
        return fragment in self.anchors or fragment in self.slugs


def relative_target(link: str) -> bool:
    return not EXTERNAL.match(link)


def plain_document_references(text: str) -> list[str]:
    """Every repo document named in prose, ignoring Markdown link targets."""
    without_links = LINK.sub("", text)
    return sorted(set(PLAIN_DOC.findall(without_links)))


def resolve_link(source: Path, link: str) -> Path:
    """The file a relative link points at, from the linking document's own
    directory. A bare `#fragment` points back at the document itself, returned
    unchanged so it keeps the path — and the cache key — it was loaded under."""
    path_part = link.partition("#")[0]
    return source if not path_part else (source.parent / path_part).resolve()


def document_links(doc: Document) -> list[tuple[str, Path, str]]:
    """Each relative link in a document as (link, target file, fragment).

    The one place a link is turned into a path: the link check reports on the
    target, and the reachability check only needs to know what it points at, so
    both go through here rather than resolving the same target twice.
    """
    return [
        (link, resolve_link(doc.path, link), urllib.parse.unquote(link.partition("#")[2]))
        for link in LINK.findall(doc.text)
        if relative_target(link)
    ]


def document_at(path: Path, documents: dict[Path, Document]) -> Document:
    """The parsed document at `path`, reading it at most once."""
    if path not in documents:
        documents[path] = Document(path)
    return documents[path]


def page_edges(doc: Document, root: Path) -> tuple[set[str], set[str]]:
    """A document's outgoing edges: link targets, and plain-text mentions."""
    linked: set[str] = set()
    for _, target, _ in document_links(doc):
        try:
            linked.add(target.relative_to(root.resolve()).as_posix())
        except ValueError:  # outside the repository, reported by check()
            continue
    return linked, set(plain_document_references(doc.text))


def page_references(
    files: list[str],
    root: Path,
    documents: dict[Path, Document] | None = None,
) -> dict[str, tuple[set[str], set[str]]]:
    """For each page: the documents that link it, and the ones that name it.

    A page linking itself is not an entry point, so self-references are dropped.
    """
    cache = load(files, root) if documents is None else documents
    known = {name: root / name for name in files if root / name in cache}
    linked: dict[str, set[str]] = {name: set() for name in known}
    mentioned: dict[str, set[str]] = {name: set() for name in known}
    for name, path in known.items():
        edges, mentions = page_edges(cache[path], root)
        for target in edges:
            if target in known and target != name:
                linked[target].add(name)
        for target in mentions:
            if target in known and target != name:
                mentioned[target].add(name)
    return {name: (linked[name], mentioned[name]) for name in known}


def prose_only_notes(
    files: list[str],
    root: Path,
    documents: dict[Path, Document] | None = None,
) -> list[str]:
    """docs pages no document links but some document names in prose."""
    references = page_references(files, root, documents)
    notes: list[str] = []
    for name in files:
        if not name.startswith("docs/") or name not in references:
            continue
        linked, mentioned = references[name]
        if linked or not mentioned:
            continue
        notes.append(
            f"{name} is reachable only through a plain-text mention in "
            f"{', '.join(sorted(mentioned))}"
        )
    return notes


def load(files: list[str], root: Path) -> dict[Path, Document]:
    """Parse each named document once; paths that do not exist are skipped."""
    documents: dict[Path, Document] = {}
    for name in files:
        path = root / name
        if path.is_file():
            documents[path] = Document(path)
    return documents


def check(
    files: list[str],
    root: Path,
    documents: dict[Path, Document] | None = None,
) -> list[str]:
    """Return one message per broken link or missing risk anchor."""
    if documents is None:
        documents = load(files, root)
    failures: list[str] = []

    def document(path: Path) -> Document:
        # A target outside `files` is parsed on demand: links are resolved
        # wherever they point, not only between the listed documents.
        return document_at(path, documents)

    for name in files:
        source = root / name
        if not source.exists():
            failures.append(f"{name}: file does not exist")
            continue
        for link, target, fragment in document_links(document(source)):
            try:
                label = target.relative_to(root.resolve()).as_posix()
            except ValueError:
                failures.append(f"{name}: {link}: target leaves the repository")
                continue
            if not target.is_file():
                failures.append(f"{name}: {link}: no such file ({label})")
                continue
            if not fragment:
                continue
            target_doc = document(target)
            if not target_doc.resolves(fragment):
                # Reported once: the same text also matches PLAIN_DOC below, but
                # the link check already names the fragment precisely.
                failures.append(f"{name}: {link}: no anchor #{fragment} in {label}")
            elif target_doc.slugs[fragment] > 1:
                failures.append(
                    f"{name}: {link}: #{fragment} matches {target_doc.slugs[fragment]}"
                    f" headings in {label}, so it lands on the first"
                )

        for reference in plain_document_references(document(source).text):
            # A link target is checked above with its fragment; a bare mention
            # has nothing but its path, and an invented one reads as a file that
            # exists. Resolved from the root because that is how they are
            # written everywhere in the record.
            if not (root / reference).is_file():
                failures.append(f"{name}: {reference}: no such document")

    # Only a run that includes the index can say anything about reachability;
    # checking one file on its own would report it as an orphan.
    references = page_references(files, root, documents)
    if "README.md" in files:
        for name in files:
            if not name.startswith("docs/") or name not in references:
                continue
            linked, mentioned = references[name]
            if linked or mentioned:
                continue
            failures.append(
                f"{name}: no scanned document links to it, and none names it in"
                " prose either"
            )

    register = root / RISK_REGISTER
    if register.is_file():
        rows = risk_rows(document(register).text)
        if not rows:
            failures.append(f"{RISK_REGISTER}: no risk rows found to check")
        for name, anchor in rows:
            expected = name.lower()
            if anchor != expected:
                failures.append(
                    f"{RISK_REGISTER}: row {name} has {'no' if anchor is None else repr(anchor)}"
                    f' anchor in its ID cell, expected <a name="{expected}"></a>'
                )

    preflight = root / PREFLIGHT
    if preflight.is_file():
        records = pending_records(document(preflight).text)
        pages = status_pages(root)
        for name in files:
            source = root / name
            if records and name in pages and source.is_file():
                failures.extend(status_failures(name, document(source).text, records))
    if preflight.is_file() and register.is_file():
        failures.extend(
            mapping_failures(document(register).text, document(preflight).text)[0]
        )

    return failures


def report(files: list[str], root: Path) -> int:
    documents = load(files, root)

    relative = fragments = external = plain = 0
    for doc in documents.values():
        for link in LINK.findall(doc.text):
            if relative_target(link):
                relative += 1
                fragments += bool(link.partition("#")[2])
            else:
                external += 1
        plain += len(plain_document_references(doc.text))

    failures = check(files, root, documents)
    notes = prose_only_notes(files, root, documents)
    for name in files:
        path = root / name
        if path not in documents:
            print(f"{name}: MISSING")
            continue
        doc = documents[path]
        links = [link for link in LINK.findall(doc.text) if relative_target(link)]
        print(
            f"{name}: {len(links)} relative links, "
            f"{len(doc.slugs)} heading slugs, {len(doc.anchors)} explicit anchors"
        )

    register = documents.get(root / RISK_REGISTER)
    rows = len(risk_rows(register.text)) if register else 0
    preflight = documents.get(root / PREFLIGHT)
    cells = decision_register(preflight.text) if preflight else {}
    pairings = sum(len(risks) for risks in cells.values())
    records = pending_records(preflight.text) if preflight else {}
    pending = ", ".join(sorted(records, key=by_number)) or "none left"
    print(
        f"\n{relative} relative links ({fragments} with a fragment), "
        f"{external} external links skipped, {plain} plain-text document "
        f"references, {rows} risk rows and "
        f"{len(cells)} decisions ({pairings} decision-risk pairings) checked; "
        f"status statements checked for {pending}"
    )
    for note in notes:
        print(f"note: {note}")
    if failures:
        print(f"\nFAILED — {len(failures)} problem(s):")
        for failure in failures:
            print(f"  {failure}")
        return 1
    print(
        "OK — every link resolves, the decision-risk mapping agrees and every"
        " pending status statement points at its record"
    )
    return 0


def main(argv: list[str]) -> int:
    if any(argument in {"-h", "--help"} for argument in argv[1:]):
        print(__doc__)
        return 0
    extra = [argument for argument in argv[1:] if not argument.startswith("-")]
    files = list(DOCUMENTS) + [name for name in extra if name not in DOCUMENTS]
    return report(files, REPO_ROOT)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
