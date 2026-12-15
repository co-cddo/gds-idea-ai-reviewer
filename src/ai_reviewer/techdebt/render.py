"""Turn a payload into an issue body within GitHub's size limit.

The payload is always in the body. Findings that do not fit the body's remaining budget are left out
of the table but stay in the payload.
"""

import datetime as dt
from collections import Counter

from ai_reviewer.techdebt.history import Payload, PayloadFinding, encode_payload
from ai_reviewer.techdebt.tracked import TrackedLink

BODY_BUDGET = 60_000  # GitHub's limit is 65,536 characters for an issue body

_SEVERITY_RANK = {"critical": 0, "suggestion": 1, "nit": 2}
_OMITTED_ROOM = 200  # space kept for the "N more findings" line
TRACKED_SECTION_BUDGET = 8_000  # past this the reasoning list is left out and only the column stays
_TABLE_HEADER = "| Id | Severity | Category | Where | Finding | First scanned |\n|---|---|---|---|---|---|\n"
_TRACKED_HEADER = (
    "| Id | Severity | Category | Where | Finding | First scanned | Tracked in |\n|---|---|---|---|---|---|---|\n"
)


def report_title(date: str) -> str:
    """Title of a report issue, e.g. ``Tech debt scan 2026-12``."""
    return f"Tech debt scan {date[:7]}"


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


def _row(finding: PayloadFinding, payload: Payload, tracked: dict[str, list[TrackedLink]] | None = None) -> str:
    where = f"`{finding.path}`" if finding.path else "repo-wide"
    state = ""
    if payload.comparison:
        state = " (new)" if finding.id in payload.comparison.new_ids else " (persisting)"
    row = (
        f"| {finding.id.split('/')[-1]} | {finding.severity}{state} | {finding.category} | {where} | "
        f"{_cell(finding.summary)} | {age_text(finding.first_scanned, payload.date)} |"
    )
    if tracked is not None:
        row += " " + ", ".join(f"#{link.issue_number}" for link in tracked.get(finding.id, [])) + " |"
    return row + "\n"


def _tracked_section(payload: Payload, tracked: dict[str, list[TrackedLink]]) -> str:
    """List each link with the model's reasoning, so a reader can judge it. Empty if it would be too long."""
    lines = ["", "## Already raised in open issues", ""]
    for finding in _ordered(payload):
        for link in tracked.get(finding.id, []):
            lines.append(f"- {finding.id.split('/')[-1]} -> #{link.issue_number}: {_cell(link.reasoning)}")
    section = "\n".join(lines) + "\n"
    return section if len(section) <= TRACKED_SECTION_BUDGET else ""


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
    ]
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


def render(
    payload: Payload, notices: list[str] | None = None, tracked: dict[str, list[TrackedLink]] | None = None
) -> str:
    """Render the issue body.

    Args:
        payload: The scan to show; its encoded form is appended to the body.
        notices: Extra warnings (for example unreadable earlier issues) shown with the comparison's own.
        tracked: Open issues that already raise a finding, by finding id. When any exist, the table gets a
            "Tracked in" column, a line counts them, and a section after the table gives the reasoning for
            each link (left out if longer than ``TRACKED_SECTION_BUDGET``). Findings stay listed either way.

    Returns:
        The body, within ``BODY_BUDGET`` unless the fixed text and payload alone exceed it. Findings
        that do not fit are listed in the payload only, and the body says how many.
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
    tracked = {fid: links for fid, links in (tracked or {}).items() if links} or None
    tracked_note = ""
    if tracked:
        count = sum(1 for f in payload.findings if f.id in tracked)
        tracked_note = f"\n{count} of {total} findings look already raised in open issues (see 'Tracked in').\n"
    findings_heading = f"\n## Findings ({total})\n{total_note}{tracked_note}\n\n"
    table_header = _TRACKED_HEADER if tracked else _TABLE_HEADER
    tracked_section = _tracked_section(payload, tracked) if tracked else ""
    tail = "\n" + encode_payload(payload) + "\n"

    rows = [_row(f, payload, tracked) for f in _ordered(payload)]
    budget = (
        BODY_BUDGET
        - len(head_text)
        - len(findings_heading)
        - len(table_header)
        - len(tracked_section)
        - len(tail)
        - _OMITTED_ROOM
    )
    shown, used = [], 0
    for row in rows:
        if used + len(row) > budget:
            break
        shown.append(row)
        used += len(row)

    body = head_text + findings_heading
    if shown:
        body += table_header + "".join(shown)
    elif not rows:
        body += "No findings.\n"
    if len(shown) < len(rows):
        body += f"\n{len(rows) - len(shown)} more findings do not fit here; they are in the hidden payload below.\n"
    return body + tracked_section + tail
