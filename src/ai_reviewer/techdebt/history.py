"""Payload models and reading earlier scans back from GitHub issues.

Each report issue ends with a hidden payload (JSON in an HTML comment). The next run lists the
repository's ``ai-review`` issues, keeps those written by the bot that carry a valid payload, and
uses the newest as the previous scan to compare against.
"""

import json
from dataclasses import dataclass, field
from typing import Literal

import httpx
from pydantic import BaseModel, ValidationError

from ai_reviewer.techdebt.issues import REVIEW_LABEL, iter_issues

SCHEMA_VERSION = 1
HISTORY_ISSUES = 3
HISTORY_SCAN_LIMIT = 30

PAYLOAD_MARKER = "<!-- ai-reviewer:techdebt-payload "
_COMMENT_END = "-->"

Severity = Literal["critical", "suggestion", "nit"]
Verdict = Literal["better", "worse", "unchanged", "unclear"]
Status = Literal["persisting", "resolved", "not_rechecked"]


class PayloadFinding(BaseModel):
    """One finding as stored in the payload. An empty ``path`` means a repo-wide finding."""

    id: str
    category: str
    severity: Severity
    path: str
    summary: str
    recurring_pattern: str | None
    first_scanned: str


class Counts(BaseModel):
    """Finding counts, computed by Python."""

    by_severity: dict[Severity, int]
    by_category: dict[str, int]
    total: int


class Match(BaseModel):
    """The comparison's claim about one finding from the previous scan."""

    previous_id: str
    current_id: str | None
    status: Status
    reasoning: str


class CategoryJudgement(BaseModel):
    """Whether one category got better or worse."""

    category: str
    verdict: Verdict
    reasoning: str


class SampleChange(BaseModel):
    """How much the set of files examined changed between two scans."""

    kept: int
    added: int
    dropped: int
    overlap: float


class Comparison(BaseModel):
    """The verified comparison with the previous scan."""

    previous_issue: int
    previous_date: str
    overall: Verdict
    overall_reasoning: str
    categories: list[CategoryJudgement]
    matches: list[Match]
    new_ids: list[str]
    sample: SampleChange
    warnings: list[str]


class Payload(BaseModel):
    """Everything a later run needs to know about one scan."""

    schema_version: int
    repo: str
    date: str
    ref: str
    commit_sha: str
    stack: str
    overall: str
    files_examined: list[str]
    findings: list[PayloadFinding]
    findings_dropped: int
    counts: Counts
    comparison: Comparison | None


def encode_payload(payload: Payload) -> str:
    """Return the payload as a single HTML comment that cannot be closed early by its own content."""
    text = payload.model_dump_json().replace("--", "\\u002d\\u002d")
    return f"{PAYLOAD_MARKER}{text} {_COMMENT_END}"


def decode_payload(body: str) -> Payload | None:
    """Read the payload from an issue body.

    Returns:
        The payload, or None if the body has no payload marker.

    Raises:
        ValueError: If the marker is present but the payload is not valid JSON, does not match the
            schema, or has a different ``schema_version``.
    """
    start = body.find(PAYLOAD_MARKER)
    if start == -1:
        return None
    start += len(PAYLOAD_MARKER)
    end = body.find(_COMMENT_END, start)
    if end == -1:
        raise ValueError("payload comment is not closed")
    try:
        data = json.loads(body[start:end])
        payload = Payload.model_validate(data)
    except (json.JSONDecodeError, ValidationError) as exc:
        raise ValueError(f"payload is not valid: {exc}") from exc
    if payload.schema_version != SCHEMA_VERSION:
        raise ValueError(f"payload schema_version {payload.schema_version} is not {SCHEMA_VERSION}")
    return payload


@dataclass
class HistoryEntry:
    """An earlier scan and the issue it came from."""

    issue: int
    payload: Payload


@dataclass
class History:
    """Earlier scans, newest first, and warnings about issues that could not be read."""

    entries: list[HistoryEntry] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def previous(self) -> HistoryEntry | None:
        """The newest valid scan, or None on a first run."""
        return self.entries[0] if self.entries else None


async def load_history(client: httpx.AsyncClient, repo: str, bot_login: str) -> History:
    """Read earlier scans from ``repo``'s issues.

    Looks at no more than ``HISTORY_SCAN_LIMIT`` issues and stops after ``HISTORY_ISSUES`` valid
    payloads. Pull requests, issues by anyone but ``bot_login`` and issues with no payload marker are
    skipped silently. An issue with the marker but an unreadable payload is skipped with a warning.
    """
    history = History()
    async for issue in iter_issues(client, repo, labels=REVIEW_LABEL, state="all", limit=HISTORY_SCAN_LIMIT):
        if "pull_request" in issue or (issue.get("user") or {}).get("login") != bot_login:
            continue
        try:
            payload = decode_payload(issue.get("body") or "")
        except ValueError as exc:
            history.warnings.append(f"Issue #{issue['number']} has a tech debt payload that could not be read: {exc}")
            continue
        if payload is None:
            continue
        history.entries.append(HistoryEntry(issue=issue["number"], payload=payload))
        if len(history.entries) >= HISTORY_ISSUES:
            break
    return history
