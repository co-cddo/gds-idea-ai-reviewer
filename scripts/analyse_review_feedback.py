"""Assess what happened to each finding of an AI review, and how people felt about the review.

Reads the JSON written by ``scrape_review_feedback.py``: one bundle per PR holding the AI review, the
human comments posted after it and the code changes pushed since the commit it reviewed. For each PR one
LLM call lists the review's findings, gives each an outcome (acted on, disputed, not addressed, no signal)
with the evidence it relied on, and lists the comments in which people say something about the review itself
(praise, criticism, requests, warnings).

The model's claims are never trusted as written. Python checks every comment, commit, file and quote it
cites against the PR data, drops or downgrades what does not hold up, and records each change under
``adjustments``. Reports are then computed in Python (no further LLM call).

Outputs, in ``--out-dir``:
    per_pr.jsonl                        one validated record per assessed PR (a rerun skips PRs at the current
                                        ``SCHEMA_VERSION``; older or unversioned records are assessed again)
    prs/<owner>__<repo>__<number>.md    one readable file per PR, with evidence links
    report.md                           counts, every finding (uncertain ones first) and user satisfaction

Uses the same Bedrock environment variables as the reviewer (``MODEL_ID``, ``AWS_REGION``,
``AWS_PROFILE``, ``BEDROCK_INFERENCE_PROFILE_ARN``). Needs AWS credentials only: no GitHub
token and no Docker.

Usage:
    uv run python scripts/scrape_review_feedback.py --out feedback.json
    uv run python scripts/analyse_review_feedback.py --in feedback.json --limit 3
    uv run python scripts/analyse_review_feedback.py --in feedback.json
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel
from pydantic_ai import Agent, PromptedOutput
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models import Model
from pydantic_ai.models.bedrock import BedrockConverseModel, BedrockModelSettings
from pydantic_ai.providers.bedrock import BedrockProvider

from ai_reviewer import config
from ai_reviewer.diff_filter import is_ignored
from ai_reviewer.run_report import estimate_cost

PROMPT_FILE = Path(__file__).with_name("feedback_prompt.md")
DEFAULT_MODEL_ID = "anthropic.claude-sonnet-5-5"
DEFAULT_REGION = "eu-west-2"
DEFAULT_CONCURRENCY = 4

# Bump when the record layout or its meaning changes; older stored records are then assessed again.
SCHEMA_VERSION = 4

# Keeps long diff hunks and comment bodies from dominating a request.
HUNK_LINES = 6
MAX_BODY_CHARS = 3000

# Longest quote shown in a Markdown table cell or list entry.
QUOTE_DISPLAY_CHARS = 160

MIN_SHA_PREFIX = 7

# Characters ignored when matching a quote against the text it came from.
MARKDOWN_MARKS = str.maketrans("", "", "*`_")
MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")

Outcome = Literal["acted_on", "disputed", "not_addressed", "no_signal"]
DisputeReason = Literal["ai_wrong", "declined_valid", "deferred"]
Evidence = Literal["stated", "change_matches", "none"]
Sentiment = Literal["positive", "negative", "request", "warning"]
Topic = Literal["usefulness", "accuracy", "format", "length", "cost_display", "tone", "coverage", "other"]

SENTIMENTS: tuple[str, ...] = ("positive", "negative", "warning", "request")
EVIDENCE_TIERS: tuple[str, ...] = ("stated", "change_matches", "none")
OUTCOMES: tuple[str, ...] = ("acted_on", "disputed", "not_addressed", "no_signal")
DISPUTE_REASONS: tuple[str, ...] = ("declined_valid", "deferred", "ai_wrong")

SKIP_LABELS = {
    "no_ai_review": "no AI review",
    "nothing_after_review": "nothing after the review",
    "changes_unavailable_no_items": "changes unavailable and no comments",
}


class EvidenceRef(BaseModel):
    """One piece of evidence the model relied on."""

    kind: Literal["comment", "commit", "file"]
    ref: str  # "source:id" for a comment, a SHA for a commit, a path for a file
    quote: str | None = None  # verbatim text; required for comment and commit, absent for file


class FindingAssessment(BaseModel):
    """The model's judgement of one finding in the AI review."""

    finding_id: str  # "F1", "F2"... in review order
    title: str
    severity: str | None = None  # the review's own label, for example "Critical" or "Nits"
    review_quote: str  # verbatim from the AI review body
    files: list[str]  # paths the finding is about, empty if none
    outcome: Outcome
    dispute_reason: DisputeReason | None = None  # why a disputed finding was not acted on; None for other outcomes
    evidence: Evidence
    evidence_refs: list[EvidenceRef]
    reasoning: str
    no_action_asked: bool = False  # the review itself says nothing needs doing (fine as is, optional)


class ReviewerFeedback(BaseModel):
    """A human comment that says something about the AI review itself."""

    ref: str  # "source:id" of a human item
    sentiment: Sentiment
    topic: Topic
    finding_id: str | None = None  # set when the comment is about one finding
    quote: str  # verbatim from the item body


class PRAssessment(BaseModel):
    """The model's judgement of one PR."""

    findings: list[FindingAssessment]
    reviewer_feedback: list[ReviewerFeedback]


def bundle_key(bundle: dict) -> str:
    """Return the unique ``repo#number`` key of a PR bundle."""
    return f"{bundle['repo']}#{bundle['pr_number']}"


def item_ref(source: str, item_id: int) -> str:
    """Build a reference that stays unique across the three comment ID spaces."""
    return f"{source}:{item_id}"


def trim_hunk(hunk: str | None) -> str | None:
    """Keep only the last few lines of a diff hunk, which are the ones the comment points at."""
    if not hunk:
        return hunk
    return "\n".join(hunk.splitlines()[-HUNK_LINES:])


def select_bundles(bundles: list[dict]) -> tuple[list[dict], dict[str, int]]:
    """Keep bundles that have an AI review and something to assess.

    A bundle is assessed when it has human items or code changes after the review.

    Returns:
        Tuple of (bundles to assess, skipped counts keyed by reason).
    """
    skips = {"no_ai_review": 0, "nothing_after_review": 0, "changes_unavailable_no_items": 0}
    eligible = []
    for bundle in bundles:
        if bundle["ai_review"] is None:
            skips["no_ai_review"] += 1
        elif bundle["human_items"] or bundle["changes_status"] == "ok":
            eligible.append(bundle)
        elif bundle["changes_status"] == "unavailable":
            skips["changes_unavailable_no_items"] += 1
        else:
            skips["nothing_after_review"] += 1
    return eligible, skips


def changes_notice(bundle: dict) -> str | None:
    """Explain to the model what it cannot see in the changes, or None when it can see everything."""
    status = bundle["changes_status"]
    if status == "unavailable":
        return (
            "The code changes after the review could not be fetched, so only comments are available. "
            "Do not conclude that any finding was not addressed."
        )
    changes = bundle["changes"]
    if status != "ok" or changes is None:
        return None
    parts = []
    cut = [f["path"] for f in changes["files"] if f["patch_omitted"]]
    if cut:
        parts.append(
            f"The patch is cut or missing for {len(cut)} file(s) ({', '.join(cut)}), so changes there are not fully "
            "visible."
        )
    if not changes["complete"]:
        parts.append("GitHub listed only part of the commits or files, so some changes are not shown.")
    if not parts:
        return None
    return " ".join(parts) + " Do not conclude that a finding was not addressed when its files are affected."


def build_payload(bundle: dict) -> dict:
    """Reduce a bundle to the fields the model needs, with stable item references."""
    items = []
    for item in bundle["human_items"]:
        reply_to = item.get("in_reply_to_id")
        items.append(
            {
                "ref": item_ref(item["source"], item["id"]),
                "source": item["source"],
                "author": item["author"],
                "is_pr_author": item["author_is_pr_author"],
                "created_at": item["created_at"],
                "path": item.get("path"),
                "line": item.get("line"),
                "diff_hunk": trim_hunk(item.get("diff_hunk")),
                "in_reply_to": item_ref("inline", reply_to) if reply_to else None,
                "body": item["body"][:MAX_BODY_CHARS],
            }
        )
    changes = bundle["changes"]
    payload: dict = {
        "pr": {
            "repo": bundle["repo"],
            "number": bundle["pr_number"],
            "title": bundle["pr_title"],
            "author": bundle["pr_author"],
        },
        "ai_review": {"url": bundle["ai_review"]["url"], "body": bundle["ai_review"]["body"]},
        "items": items,
        "changes_status": bundle["changes_status"],
        "changes": None
        if changes is None
        else {
            "complete": changes["complete"],
            "commits": [{"sha": c["sha"], "date": c["date"], "message": c["message"]} for c in changes["commits"]],
            "files": [
                {
                    "path": f["path"],
                    "status": f["status"],
                    "additions": f["additions"],
                    "deletions": f["deletions"],
                    "patch": f["patch"],
                    "patch_omitted": f["patch_omitted"],
                }
                for f in changes["files"]
            ],
        },
    }
    notice = changes_notice(bundle)
    if notice:
        payload["changes_notice"] = notice
    return payload


def build_model(model_id: str, region: str, profile: str | None, inference_profile_arn: str | None) -> Model:
    """Build the Bedrock model with the same settings the reviewer uses (thinking off)."""
    provider_kwargs: dict = {"region_name": region}
    if profile:
        provider_kwargs["profile_name"] = profile
    settings = BedrockModelSettings(
        max_tokens=config.MAX_TOKENS,
        bedrock_additional_model_requests_fields={"thinking": {"type": "between_tools"}},
    )
    if inference_profile_arn:
        settings["bedrock_inference_profile"] = inference_profile_arn
    return BedrockConverseModel(model_id, provider=BedrockProvider(**provider_kwargs), settings=settings)


def make_assessor(model: Model) -> Agent:
    """Create the per-PR assessment agent.

    Uses prompted output (the model writes JSON as text) because Sonnet 5.5 with thinking set to
    "between_tools" rejects the forced ``tool_choice`` that pydantic-ai's default tool output sends.
    """
    return Agent(
        model,
        instructions=PROMPT_FILE.read_text(encoding="utf-8"),
        output_type=PromptedOutput(PRAssessment),
    )


def _plain(text: str) -> str:
    """Flatten text for quote matching: links become their text, emphasis and code marks go, whitespace collapses.

    The model often quotes the words of a comment and leaves out the Markdown around them (``**bold**``,
    backticks, links), so both sides are flattened before they are compared.
    """
    text = MARKDOWN_LINK.sub(r"\1", text)
    text = text.translate(MARKDOWN_MARKS)
    return " ".join(text.split())


def _contains(text: str, quote: str | None) -> bool:
    """Return True if ``quote`` is in ``text``, ignoring whitespace and Markdown marks."""
    if not quote:
        return False
    flat_quote = _plain(quote)
    return bool(flat_quote) and flat_quote in _plain(text)


def file_url(compare_url: str, path: str) -> str:
    """Link to one file's diff on a GitHub compare page."""
    return f"{compare_url}#diff-{hashlib.sha256(path.encode()).hexdigest()}"


def _quoted(quote: str | None) -> str:
    return f'"{_short(quote)}"' if quote else "no quote"


def _verify_ref(ref: EvidenceRef, items: dict[str, dict], changes: dict | None) -> dict | str:
    """Return the evidence ref with its URL and author if it checks out against the PR, else why it does not."""
    if ref.kind == "comment":
        item = items.get(ref.ref)
        if item is None:
            return f"{ref.ref} is not a human comment after the review"
        if not _contains(item["body"], ref.quote):
            return f"quote not found in {ref.ref}: {_quoted(ref.quote)}"
        return {"kind": "comment", "ref": ref.ref, "quote": ref.quote, "url": item["url"], "author": item["author"]}
    if changes is None:
        return f"{ref.ref}: no changes are available"
    if ref.kind == "commit":
        wanted = ref.ref.strip().lower()
        matches = [
            c
            for c in changes["commits"]
            if c["sha"].lower() == wanted or (len(wanted) >= MIN_SHA_PREFIX and c["sha"].lower().startswith(wanted))
        ]
        if len(matches) != 1:
            return f"{ref.ref} is not a commit after the review"
        if not _contains(matches[0]["message"], ref.quote):
            return f"quote not found in commit {ref.ref}: {_quoted(ref.quote)}"
        return {
            "kind": "commit",
            "ref": matches[0]["sha"],
            "quote": ref.quote,
            "url": matches[0]["url"],
            "author": None,
        }
    if ref.ref not in {f["path"] for f in changes["files"]}:
        return f"{ref.ref} is not a changed file"
    return {
        "kind": "file",
        "ref": ref.ref,
        "quote": None,
        "url": file_url(changes["compare_url"], ref.ref),
        "author": None,
    }


def _not_addressed_blocker(finding: FindingAssessment, bundle: dict) -> str | None:
    """Return why ``not_addressed`` cannot be shown for this finding, or None if it can."""
    status = bundle["changes_status"]
    if status == "none":
        return None
    changes = bundle["changes"]
    if status != "ok" or changes is None:
        return "the changes after the review are unavailable"
    if not changes["complete"]:
        return "GitHub listed only part of the changes"
    if not finding.files:
        return "the finding names no files"
    by_path = {f["path"]: f for f in changes["files"]}
    for path in finding.files:
        if is_ignored(path):
            return f"{path} is not shown in the changes"
        if path in by_path and by_path[path]["patch_omitted"]:
            return f"the patch for {path} is cut or missing"
    return None


SEVERITY_SINGULAR = {"suggestions": "Suggestion", "nits": "Nit", "nitpicks": "Nitpick", "issues": "Issue"}


def _singular_severity(label: str | None) -> str | None:
    """Turn a plural review heading such as ``Suggestions`` into the severity of one finding."""
    if label is None:
        return None
    return SEVERITY_SINGULAR.get(label.strip().lower(), label)


def _verify_finding(finding: FindingAssessment, bundle: dict, items: dict[str, dict], adjustments: list[dict]) -> dict:
    """Check one finding against the PR data and return its stored form."""
    changes = bundle["changes"]
    notes: list[dict] = []

    def note(reason: str, detail: str) -> None:
        notes.append({"scope": "finding", "id": finding.finding_id, "reason": reason, "detail": detail})

    refs = []
    for ref in finding.evidence_refs:
        verified = _verify_ref(ref, items, changes)
        if isinstance(verified, str):
            note(f"{ref.kind}_ref_dropped", verified)
        else:
            refs.append(verified)

    outcome, evidence = finding.outcome, finding.evidence
    kinds = {r["kind"] for r in refs}
    if evidence == "stated" and not kinds & {"comment", "commit"}:
        if "file" in kinds:
            evidence = "change_matches"
            note("stated_downgraded_to_change_matches", "no verified comment or commit")
        else:
            evidence = "none"
            note("stated_downgraded_to_no_signal", "no verified evidence")
    if evidence == "change_matches" and "file" not in kinds:
        evidence = "none"
        note("change_matches_downgraded", "no verified changed file")
    if outcome == "acted_on" and evidence == "none":
        outcome = "no_signal"
        note("outcome_set_no_signal", "acted_on without verified evidence")
    if outcome == "disputed" and evidence != "stated":
        note("outcome_set_no_signal", "disputed without a stated reason")
        outcome = "no_signal"
    if outcome == "not_addressed":
        blocker = _not_addressed_blocker(finding, bundle)
        if blocker:
            outcome = "no_signal"
            note("not_addressed_unverifiable", blocker)
    if outcome == "not_addressed" and finding.no_action_asked:
        outcome = "no_signal"  # nobody was asked to do anything, so leaving it alone is not a miss
    if outcome in ("not_addressed", "no_signal") and evidence != "none":
        evidence = "none"
        note("evidence_reset", f"{outcome} cannot carry evidence")
    if evidence == "none":
        refs = []

    adjustments.extend(notes)
    dispute_reason = finding.dispute_reason if outcome == "disputed" else None
    code_confirmed = outcome == "acted_on" and bool({r["kind"] for r in refs} & {"file", "commit"})
    by_path = {f["path"]: f for f in changes["files"]} if changes else {}
    return {
        "finding_id": finding.finding_id,
        "title": finding.title,
        "severity": _singular_severity(finding.severity),
        "review_quote": finding.review_quote,
        "files": finding.files,
        "outcome": outcome,
        "dispute_reason": dispute_reason,
        "code_confirmed": code_confirmed,
        "evidence": evidence,
        "evidence_refs": refs,
        "reasoning": finding.reasoning,
        "no_action_asked": finding.no_action_asked,
        "adjusted": bool(notes),
        "quote_unverified": not _contains(bundle["ai_review"]["body"], finding.review_quote),
        "files_cut": [p for p in finding.files if p in by_path and by_path[p]["patch_omitted"]],
        "reactions": {"positive": 0, "negative": 0},
    }


def _changes_summary(bundle: dict) -> dict | None:
    changes = bundle["changes"]
    if bundle["changes_status"] != "ok" or changes is None:
        return None
    return {
        "commits": len(changes["commits"]),
        "files": len(changes["files"]),
        "files_cut": sum(1 for f in changes["files"] if f["patch_omitted"]),
        "complete": changes["complete"],
    }


def build_record(assessment: PRAssessment, bundle: dict) -> dict:
    """Verify the model's assessment against the bundle and build the record to store."""
    items = {item_ref(i["source"], i["id"]): i for i in bundle["human_items"]}
    adjustments: list[dict] = []
    findings = [_verify_finding(f, bundle, items, adjustments) for f in assessment.findings]
    finding_ids = {f["finding_id"] for f in findings}

    feedback = []
    for entry in assessment.reviewer_feedback:
        item = items.get(entry.ref)
        if item is None or not _contains(item["body"], entry.quote):
            adjustments.append(
                {
                    "scope": "reviewer_feedback",
                    "id": entry.ref,
                    "reason": "feedback_dropped",
                    "detail": (
                        f"{entry.ref} is not a human comment after the review"
                        if item is None
                        else f"quote not found in {entry.ref}: {_quoted(entry.quote)}"
                    ),
                }
            )
            continue
        finding_id = entry.finding_id
        if finding_id is not None and finding_id not in finding_ids:
            adjustments.append(
                {
                    "scope": "reviewer_feedback",
                    "id": entry.ref,
                    "reason": "feedback_finding_cleared",
                    "detail": finding_id,
                }
            )
            finding_id = None
        feedback.append(
            {
                "ref": entry.ref,
                "sentiment": entry.sentiment,
                "topic": entry.topic,
                "finding_id": finding_id,
                "quote": entry.quote,
                "url": item["url"],
                "author": item["author"],
                "created_at": item["created_at"],
            }
        )

    by_id = {f["finding_id"]: f for f in findings}
    for entry in feedback:
        target = by_id.get(entry["finding_id"])
        if target is not None and entry["sentiment"] in ("positive", "negative"):
            target["reactions"][entry["sentiment"]] += 1

    changes = bundle["changes"]
    return {
        "schema_version": SCHEMA_VERSION,
        "key": bundle_key(bundle),
        "repo": bundle["repo"],
        "pr_number": bundle["pr_number"],
        "pr_url": bundle["pr_url"],
        "pr_title": bundle["pr_title"],
        "ai_review_url": bundle["ai_review"]["url"],
        "reviewed_commit": changes["base_sha"] if changes else bundle["ai_review"].get("commit_id"),
        "head_sha": changes["head_sha"] if changes else None,
        "compare_url": changes["compare_url"] if changes else None,
        "changes_status": bundle["changes_status"],
        "changes_summary": _changes_summary(bundle),
        "findings": findings,
        "reviewer_feedback": feedback,
        "adjustments": adjustments,
    }


async def assess_pr(assessor: Agent, bundle: dict) -> tuple[dict, Decimal | None]:
    """Run the assessor on one bundle.

    Returns:
        Tuple of (verified record to store, estimated cost in USD or None).
    """
    result = await assessor.run(json.dumps(build_payload(bundle), indent=2))
    messages: list[ModelMessage] = result.all_messages()
    return build_record(result.output, bundle), estimate_cost(messages)


def load_records(path: Path) -> dict[str, dict]:
    """Read stored records at the current schema version from a JSONL file, keyed by ``repo#number``.

    The last record for a key wins. Records from an older schema, or with none, are left out so the PR is
    assessed again.
    """
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as handle:
        records = {}
        for line in handle:
            if line.strip():
                record = json.loads(line)
                records[record["key"]] = record
    return {key: r for key, r in records.items() if r.get("schema_version") == SCHEMA_VERSION}


def prune_records(path: Path) -> int:
    """Rewrite ``path`` keeping only the last record per PR at the current schema version.

    Returns:
        Number of lines removed (older schema versions, unversioned records, and superseded duplicates).
    """
    if not path.exists():
        return 0
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    kept = load_records(path)
    if len(kept) == len(lines):
        return 0
    path.write_text("".join(json.dumps(record) + "\n" for record in kept.values()), encoding="utf-8")
    return len(lines) - len(kept)


async def assess_all(
    assessor: Agent,
    bundles: list[dict],
    existing: dict[str, dict],
    jsonl_path: Path,
    concurrency: int,
) -> tuple[Decimal | None, list[str]]:
    """Assess every bundle not already stored, appending each result to ``jsonl_path`` as it finishes.

    Returns:
        Tuple of (total estimated cost or None if any call could not be priced, failure descriptions).
    """
    semaphore = asyncio.Semaphore(concurrency)
    total_cost: Decimal | None = Decimal(0)
    failed: list[str] = []

    async def worker(index: int, bundle: dict, handle) -> None:
        nonlocal total_cost
        key = bundle_key(bundle)
        async with semaphore:
            started = time.monotonic()
            try:
                record, cost = await assess_pr(assessor, bundle)
            except Exception as exc:  # one bad PR must not stop the run
                failed.append(f"{key}: {type(exc).__name__}: {exc}")
                print(
                    f"[{index}/{len(bundles)}] {key} FAILED: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True
                )
                return
        existing[key] = record
        handle.write(json.dumps(record) + "\n")
        handle.flush()
        total_cost = None if cost is None or total_cost is None else total_cost + cost
        print(
            f"[{index}/{len(bundles)}] {key} assessed: {len(record['findings'])} findings, "
            f"{len(record['reviewer_feedback'])} reviewer feedback, {len(record['adjustments'])} adjustments "
            f"({time.monotonic() - started:.1f}s)",
            file=sys.stderr,
            flush=True,
        )

    todo = [(i, b) for i, b in enumerate(bundles, start=1) if bundle_key(b) not in existing]
    skipped = len(bundles) - len(todo)
    if skipped:
        print(
            f"Skipping {skipped} PRs already in {jsonl_path.name} (use --force to redo).", file=sys.stderr, flush=True
        )
    with jsonl_path.open("a", encoding="utf-8") as handle:
        await asyncio.gather(*(worker(i, b, handle) for i, b in todo))
    return total_cost, failed


# --- Markdown output ---


def _cell(text: str) -> str:
    """Make text safe inside a Markdown table cell."""
    return " ".join(text.split()).replace("|", "\\|")


def _short(text: str | None) -> str:
    """Return a one-line quote, truncated for display."""
    flat = " ".join((text or "").split())
    return flat if len(flat) <= QUOTE_DISPLAY_CHARS else flat[: QUOTE_DISPLAY_CHARS - 3] + "..."


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def pr_file_name(record: dict) -> str:
    """Name of a PR's Markdown file, relative to ``--out-dir``."""
    return f"prs/{record['repo'].replace('/', '__')}__{record['pr_number']}.md"


def changes_line(record: dict) -> str:
    """One-line summary of the code changes after the review."""
    status = record["changes_status"]
    if status == "unavailable":
        return "changes unavailable: comments only"
    summary = record["changes_summary"]
    if status == "none" or summary is None:
        return "no changes after the review"
    text = f"{_plural(summary['commits'], 'commit')}, {_plural(summary['files'], 'file')}"
    if summary["files_cut"]:
        text += f", {_plural(summary['files_cut'], 'patch')} cut"
    if not summary["complete"]:
        text += ", list incomplete"
    return text


def _evidence_links(finding: dict) -> str:
    links = []
    for ref in finding["evidence_refs"]:
        if ref["kind"] == "comment":
            links.append(f'[comment by {_cell(ref["author"])}]({ref["url"]}): "{_cell(_short(ref["quote"]))}"')
        elif ref["kind"] == "commit":
            links.append(f'[commit {ref["ref"][:7]}]({ref["url"]}): "{_cell(_short(ref["quote"]))}"')
        else:
            links.append(f"[{_cell(ref['ref'])}]({ref['url']})")
    return "<br>".join(links) or "-"


def _outcome_text(finding: dict) -> str:
    """The outcome, with the dispute reason for a disputed finding."""
    if finding["outcome"] == "disputed":
        return f"disputed ({finding['dispute_reason'] or 'unspecified'})"
    return finding["outcome"]


def _notes(finding: dict) -> str:
    notes = []
    if finding["outcome"] == "acted_on":
        notes.append("code confirmed" if finding["code_confirmed"] else "stated only")
    if finding["adjusted"]:
        notes.append("adjusted")
    if finding["quote_unverified"]:
        notes.append("quote_unverified")
    if finding["no_action_asked"]:
        notes.append("no action asked")
    if finding["files_cut"]:
        notes.append("patch cut: " + ", ".join(finding["files_cut"]))
    return _cell("; ".join(notes)) or "-"


def render_pr_markdown(record: dict) -> str:
    """Render one PR's record as a readable Markdown file."""
    lines = [
        f"# {record['repo']}#{record['pr_number']}: {record['pr_title']}",
        "",
        f"- PR: {record['pr_url']}",
        f"- AI review: {record['ai_review_url']}",
    ]
    if record["reviewed_commit"]:
        head = f", head `{record['head_sha'][:7]}`" if record["head_sha"] else ""
        compare = f" ([compare]({record['compare_url']}))" if record["compare_url"] else ""
        lines.append(f"- Reviewed commit: `{record['reviewed_commit'][:7]}`{head}{compare}")
    lines += [f"- Changes: {changes_line(record)}", "", "## Findings", ""]
    if record["findings"]:
        lines += [
            "| ID | Finding | Severity | Outcome | Evidence | Reactions | Links and quotes | Notes |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for f in record["findings"]:
            reactions = f"+{f['reactions']['positive']} / -{f['reactions']['negative']}"
            lines.append(
                f"| {f['finding_id']} | {_cell(f['title'])} | {_cell(f['severity'] or '-')} | {_outcome_text(f)} "
                f"| {f['evidence']} | {reactions} | {_evidence_links(f)} | {_notes(f)} |"
            )
    else:
        lines.append("No findings were listed.")
    lines += ["", "## Reviewer feedback", ""]
    if record["reviewer_feedback"]:
        for entry in sorted(record["reviewer_feedback"], key=lambda e: e["created_at"]):
            about = f", about {entry['finding_id']}" if entry["finding_id"] else ", about the review as a whole"
            lines.append(
                f"- [{entry['author']}]({entry['url']}): {entry['sentiment']}, {entry['topic']}{about}: "
                f'"{_short(entry["quote"])}"'
            )
    else:
        lines.append("No feedback on the AI review was found.")
    if record["adjustments"]:
        lines += ["", "## Adjustments made after the model answered", ""]
        lines += [f"- {a['id']}: {a['reason']} ({_short(a['detail'])})" for a in record["adjustments"]]
    return "\n".join(lines) + "\n"


def _finding_rank(finding: dict) -> tuple[int, int]:
    """Order findings so the ones that need a human look come first."""
    if finding["adjusted"] or finding["quote_unverified"]:
        return (0, 0)
    pair = (finding["outcome"], finding["evidence"])
    rank = {
        ("acted_on", "change_matches"): 1,
        ("disputed", "stated"): 2,
        ("not_addressed", "none"): 3,
        ("acted_on", "stated"): 4,
    }.get(pair, 5)
    reason = finding["dispute_reason"]
    sub = DISPUTE_REASONS.index(reason) if rank == 2 and reason in DISPUTE_REASONS else len(DISPUTE_REASONS)
    return (rank, sub)


def render_report(records: list[dict], skips: dict[str, int], left_out: int = 0) -> str:
    """Render the aggregate report from the stored records.

    ``left_out`` is the number of eligible PRs that ``--limit`` kept out of this run.
    """
    findings = [(r, f) for r in records for f in r["findings"]]
    adjustments = Counter(a["reason"] for r in records for a in r["adjustments"])
    no_action = [f for _, f in findings if f["no_action_asked"] and f["outcome"] == "no_signal"]
    pair_counts = Counter(
        (f["outcome"], f["evidence"]) for _, f in findings if not (f["no_action_asked"] and f["outcome"] == "no_signal")
    )
    counted = [f for _, f in findings if not (f["no_action_asked"] and f["outcome"] == "no_signal")]
    acted = [f for f in counted if f["outcome"] == "acted_on"]
    disputed = Counter(f["dispute_reason"] or "unspecified" for f in counted if f["outcome"] == "disputed")
    lines = ["# AI review outcome report", "", "## Counts", "", f"- PRs assessed: {len(records)}"]
    for key, label in SKIP_LABELS.items():
        lines.append(f"- Skipped, {label}: {skips.get(key, 0)}")
    if left_out:
        lines.append(f"- Left out by --limit: {_plural(left_out, 'eligible PR')}")
    lines += [
        f"- Findings: {len(findings)}",
        f"- Findings that asked for no action (left out of the outcome table below): {len(no_action)}",
        f"- Acted on: {len(acted)}, of which code confirmed by a changed file or commit: "
        f"{sum(1 for f in acted if f['code_confirmed'])}",
        f"- Adjustments made by verification: {sum(adjustments.values())}",
        "",
    ]

    lines += ["### Disputed by reason", ""]
    if disputed:
        lines += ["| Reason | Count |", "|---|---|"]
        for reason in (*DISPUTE_REASONS, "unspecified"):
            if disputed[reason]:
                lines.append(f"| {reason} | {disputed[reason]} |")
    else:
        lines.append("None.")
    lines.append("")

    unavailable = [r for r in records if r["changes_status"] == "unavailable"]
    lines.append("### Changes unavailable")
    lines.append("")
    lines += [f"- [{r['key']}]({r['pr_url']})" for r in unavailable] or ["None."]

    lines += [
        "",
        "### Outcome by evidence tier",
        "",
        "| Outcome | stated | change_matches | none |",
        "|---|---|---|---|",
    ]
    for outcome in OUTCOMES:
        cells = " | ".join(str(pair_counts[(outcome, tier)]) for tier in EVIDENCE_TIERS)
        lines.append(f"| {outcome} | {cells} |")

    lines += ["", "### Adjustments by reason", ""]
    if adjustments:
        lines += ["| Reason | Count |", "|---|---|"]
        lines += [f"| {reason} | {count} |" for reason, count in sorted(adjustments.items())]
    else:
        lines.append("None.")

    lines += [
        "",
        "## Findings",
        "",
        "Uncertain rows first: adjusted or quote_unverified, then acted_on with change_matches, disputed "
        "(declined_valid, deferred, ai_wrong), not_addressed, acted_on with stated, no_signal.",
        "",
        "| PR | ID | Finding | Severity | Outcome | Evidence | Notes | Links and quotes |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for record, f in sorted(findings, key=lambda pair: _finding_rank(pair[1])):
        lines.append(
            f"| [{record['key']}]({pr_file_name(record)}) | {f['finding_id']} | {_cell(f['title'])} "
            f"| {_cell(f['severity'] or '-')} | {_outcome_text(f)} | {f['evidence']} "
            f"| {_notes(f)} | {_evidence_links(f)} |"
        )

    lines += ["", *_satisfaction_lines(records)]
    return "\n".join(lines) + "\n"


def _satisfaction_lines(records: list[dict]) -> list[str]:
    entries = [(r, e) for r in records for e in r["reviewer_feedback"]]
    with_feedback = sum(1 for r in records if r["reviewer_feedback"])
    specific = sum(1 for _, e in entries if e["finding_id"])
    lines = [
        "## User satisfaction",
        "",
        f"- PRs with reviewer feedback: {with_feedback} of {len(records)} assessed",
        f"- About a specific finding: {specific}",
        f"- About the review as a whole: {len(entries) - specific}",
        "",
    ]
    if not entries:
        return [*lines, "No feedback on the AI review was found."]

    by_sentiment = Counter(e["sentiment"] for _, e in entries)
    lines += ["| Sentiment | Count |", "|---|---|"]
    lines += [f"| {s} | {by_sentiment[s]} |" for s in SENTIMENTS]

    by_topic = Counter((e["topic"], e["sentiment"]) for _, e in entries)
    lines += ["", "| Topic | " + " | ".join(SENTIMENTS) + " |", "|---|" + "---|" * len(SENTIMENTS)]
    for topic in sorted({e["topic"] for _, e in entries}):
        lines.append(f"| {topic} | " + " | ".join(str(by_topic[(topic, s)]) for s in SENTIMENTS) + " |")

    for sentiment in SENTIMENTS:
        group = [(r, e) for r, e in entries if e["sentiment"] == sentiment]
        if not group:
            continue
        lines += ["", f"### {sentiment}", ""]
        for record, e in group:
            about = e["finding_id"] or "whole review"
            lines.append(
                f'- [{record["key"]}]({e["url"]}) ({e["topic"]}, {about}, {e["author"]}): "{_short(e["quote"])}"'
            )
    return lines


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--in", dest="input", type=Path, required=True, help="JSON from scrape_review_feedback.py")
    parser.add_argument("--out-dir", type=Path, default=Path("feedback_analysis"), help="Output directory")
    parser.add_argument("--limit", type=int, help="Assess only the first N eligible PRs (try 3 first)")
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY, help="Parallel model calls")
    parser.add_argument("--force", action="store_true", help="Re-assess PRs already in per_pr.jsonl")
    parser.add_argument("--model-id", default=os.environ.get("MODEL_ID", DEFAULT_MODEL_ID))
    return parser.parse_args(argv)


async def run(args: argparse.Namespace, assessor: Agent) -> int:
    """Assess the bundles, then write the per-PR files and the report. Returns the process exit code."""
    bundles = json.loads(args.input.read_text(encoding="utf-8"))
    eligible, skips = select_bundles(bundles)
    left_out = 0
    if args.limit is not None:
        left_out = max(len(eligible) - args.limit, 0)
        eligible = eligible[: args.limit]
    skipped_text = ", ".join(f"{skips[key]} {label}" for key, label in SKIP_LABELS.items())
    print(
        f"Bundles: {len(bundles)} | to assess: {len(eligible)} | skipped: {skipped_text}", file=sys.stderr, flush=True
    )

    args.out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = args.out_dir / "per_pr.jsonl"
    if args.force:
        jsonl_path.unlink(missing_ok=True)
    pruned = prune_records(jsonl_path)
    if pruned:
        print(f"Removed {pruned} stale lines from {jsonl_path.name}.", file=sys.stderr, flush=True)
    existing = load_records(jsonl_path)
    existing_before = set(existing)

    cost, failed = await assess_all(assessor, eligible, existing, jsonl_path, args.concurrency)

    # Report only on the PRs in this run's selection, so --limit gives a report for those PRs.
    records = [existing[bundle_key(b)] for b in eligible if bundle_key(b) in existing]
    (args.out_dir / "prs").mkdir(exist_ok=True)
    for record in records:
        (args.out_dir / pr_file_name(record)).write_text(render_pr_markdown(record), encoding="utf-8")
    (args.out_dir / "report.md").write_text(render_report(records, skips, left_out), encoding="utf-8")

    todo = [b for b in eligible if bundle_key(b) not in existing_before]
    all_failed = bool(todo) and len(failed) == len(todo)
    cost_text = "unavailable" if cost is None else f"~${cost:.2f}"
    print(
        f"Done. Report: {args.out_dir / 'report.md'} | PRs failed: {len(failed)} "
        f"| estimated cost this run: {cost_text}",
        file=sys.stderr,
    )
    for line in failed:
        print(f"  {line}", file=sys.stderr)
    if all_failed:
        print("No PRs assessed: every model call failed. Check the errors above.", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    """Build the model from the environment and run the analysis."""
    args = parse_args(argv)
    inference_profile_arn = os.environ.get("BEDROCK_INFERENCE_PROFILE_ARN")
    if not inference_profile_arn:
        print(
            "BEDROCK_INFERENCE_PROFILE_ARN is not set. The model cannot be invoked on demand without it. "
            "Read it from SSM /ai-reviewer/inference-profiles/<team> (see scripts/README.md).",
            file=sys.stderr,
        )
        return 1
    model = build_model(
        args.model_id,
        os.environ.get("AWS_REGION", DEFAULT_REGION),
        os.environ.get("AWS_PROFILE"),
        inference_profile_arn,
    )
    return asyncio.run(run(args, make_assessor(model)))


if __name__ == "__main__":
    sys.exit(main())
