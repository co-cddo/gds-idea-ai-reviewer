"""Turn a payload into an issue body and follow-up comments within GitHub's size limit.

The payload is always in the body. Findings that do not fit the body's remaining budget go to
comments, in the same order.
"""

import datetime as dt
from collections import Counter

from ai_reviewer.techdebt.history import Payload, PayloadFinding, encode_payload

BODY_BUDGET = 60_000
COMMENT_BUDGET = 60_000  # GitHub's limit is 65,536 characters for a body and for a comment

_SEVERITY_RANK = {"critical": 0, "suggestion": 1, "nit": 2}
_TABLE_HEADER = "| Id | Severity | Category | Where | Finding | First scanned |\n|---|---|---|---|---|---|\n"


def report_title(date: str) -> str:
    """Title of a report issue, e.g. ``Tech debt scan 2026-12``."""
    return f"Tech debt scan {date[:7]}"


def failure_title(date: str) -> str:
    """Title of a failure issue, e.g. ``Tech debt scan failed 2026-12``."""
    return f"Tech debt scan failed {date[:7]}"


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def age_text(first_scanned: str, today: str) -> str:
    """Show a first-scanned date, with its age in days when it is before ``today``."""
    days = (dt.date.fromisoformat(today) - dt.date.fromisoformat(first_scanned)).days
    return first_scanned if days <= 0 else f"{first_scanned} ({days} days)"


def _ordered(payload: Payload) -> list[PayloadFinding]:
    """Critical first, then suggestion, then nit; within a severity new findings before persisting."""
    new = set(payload.comparison.new_ids) if payload.comparison else set()
    return sorted(
        payload.findings,
        key=lambda f: (_SEVERITY_RANK[f.severity], 0 if f.id in new or not payload.comparison else 1),
    )


def _row(finding: PayloadFinding, payload: Payload) -> str:
    where = f"`{finding.path}`" if finding.path else "repo-wide"
    state = ""
    if payload.comparison:
        state = " (new)" if finding.id in payload.comparison.new_ids else " (persisting)"
    return (
        f"| {finding.id.split('/')[-1]} | {finding.severity}{state} | {finding.category} | {where} | "
        f"{_cell(finding.summary)} | {age_text(finding.first_scanned, payload.date)} |\n"
    )


def _comparison_section(payload: Payload) -> str:
    comparison = payload.comparison
    if comparison is None:
        return (
            "This is the first scan, so there is nothing to compare with. 'First scanned' is the date of this "
            "scan, not how long the problem has existed.\n"
        )
    statuses = Counter(m.status for m in comparison.matches)
    lines = [
        f"## Compared with {comparison.previous_date} (#{comparison.previous_issue})",
        "",
        f"**Overall: {comparison.overall}.** {comparison.overall_reasoning}",
        "",
        f"New: {len(comparison.new_ids)}, resolved: {statuses['resolved']}, persisting: {statuses['persisting']}, "
        f"not rechecked: {statuses['not_rechecked']}.",
        "",
        f"Files read: {comparison.sample.kept} in both scans, {comparison.sample.added} added, "
        f"{comparison.sample.dropped} dropped ({comparison.sample.overlap:.0%} overlap).",
    ]
    if comparison.categories:
        lines += ["", "| Category | Verdict | Why |", "|---|---|---|"]
        lines += [f"| {c.category} | {c.verdict} | {_cell(c.reasoning)} |" for c in comparison.categories]
    oldest = max(
        (f for f in payload.findings if f.first_scanned < payload.date),
        key=lambda f: dt.date.fromisoformat(payload.date) - dt.date.fromisoformat(f.first_scanned),
        default=None,
    )
    if oldest is not None:
        lines += [
            "",
            f"Oldest carried-over finding: {oldest.id.split('/')[-1]} in {oldest.path or 'repo-wide'}, first "
            f"scanned {age_text(oldest.first_scanned, payload.date)}.",
        ]
    return "\n".join(lines) + "\n"


def render(payload: Payload, notices: list[str] | None = None) -> tuple[str, list[str]]:
    """Render the issue body and any overflow comments.

    Args:
        payload: The scan to show; its encoded form is appended to the body.
        notices: Extra warnings (for example unreadable earlier issues) shown with the comparison's own.

    Returns:
        Tuple of (body, comments). The body is within ``BODY_BUDGET`` unless the fixed text and payload
        alone exceed it. Each comment is within ``COMMENT_BUDGET``. No comments if everything fits.
    """
    warnings = [*(notices or []), *(payload.comparison.warnings if payload.comparison else [])]
    head = [
        f"# {report_title(payload.date)}",
        "",
        f"`{payload.repo}` at `{payload.ref}` ({payload.commit_sha[:7]}), scanned {payload.date}. "
        f"Stack: {payload.stack}.",
        "",
        payload.overall,
        "",
        _comparison_section(payload),
    ]
    if warnings:
        head += ["## Warnings", "", *[f"- {_cell(w)}" for w in warnings], ""]
    head_text = "\n".join(head)
    total = len(payload.findings)
    if payload.findings_dropped:
        total_note = f" {payload.findings_dropped} further findings were cut by the {total}-finding cap."
    else:
        total_note = ""
    findings_heading = f"\n## Findings ({total})\n{total_note}\n\n"
    tail = "\n" + encode_payload(payload) + "\n"

    rows = [_row(f, payload) for f in _ordered(payload)]
    more_note = "\nMore findings follow in the comments below.\n"
    budget = BODY_BUDGET - len(head_text) - len(findings_heading) - len(_TABLE_HEADER) - len(tail) - len(more_note)
    in_body, used = [], 0
    for row in rows:
        if used + len(row) > budget:
            break
        in_body.append(row)
        used += len(row)
    rest = rows[len(in_body) :]

    body = head_text + findings_heading
    body += (_TABLE_HEADER + "".join(in_body)) if in_body else ("No findings.\n" if not rows else "")
    if rest:
        body += more_note
    body += tail

    comments: list[str] = []
    chunk: list[str] = []
    size = 0
    heading = "Findings, continued\n\n"
    for row in rest:
        if chunk and size + len(row) > COMMENT_BUDGET - len(heading) - len(_TABLE_HEADER):
            comments.append(heading + _TABLE_HEADER + "".join(chunk))
            chunk, size = [], 0
        chunk.append(row)
        size += len(row)
    if chunk:
        comments.append(heading + _TABLE_HEADER + "".join(chunk))
    return body, comments
