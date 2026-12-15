"""Find findings that an open issue already raises: one LLM call proposes links, then Python checks them.

The issue text is written by anyone with access to the repository, so it is untrusted. It reaches the
model only as JSON data, and the model has no tools. ``verify`` keeps a link only if it names a finding
and an issue the run actually holds, so the worst a bad link can do is show a wrong "tracked in" label.
"""

import json
from importlib.resources import files

from pydantic import BaseModel
from pydantic_ai import Agent, PromptedOutput
from pydantic_ai.models import Model

from ai_reviewer.techdebt.history import PAYLOAD_MARKER, Payload, PayloadFinding
from ai_reviewer.techdebt.scan import cap_text

BODY_CHARS = 600
REASONING_CHARS = 300
MAX_LINKS_PER_FINDING = 3


class Candidate(BaseModel):
    """An open issue, cut down to what the model needs to judge whether it covers a finding."""

    number: int
    title: str
    labels: list[str]
    body: str


class TrackedLink(BaseModel):
    """A claim that an open issue already raises a finding."""

    finding_id: str
    issue_number: int
    reasoning: str


class TrackedOutput(BaseModel):
    """What the matching model returns."""

    links: list[TrackedLink]


def make_matcher(model: Model) -> Agent:
    """Create the matching agent. It has no tools; ``verify`` checks whatever ids it returns."""
    prompt = files("ai_reviewer.prompts").joinpath("techdebt_issues.md").read_text(encoding="utf-8")
    return Agent(model, instructions=prompt, output_type=PromptedOutput(TrackedOutput))


def candidates(raw_issues: list[dict]) -> list[Candidate]:
    """Reduce raw issue JSON to candidates, leaving out pull requests and earlier scan reports."""
    result = []
    for issue in raw_issues:
        body = issue.get("body") or ""
        if "pull_request" in issue or PAYLOAD_MARKER in body:
            continue
        result.append(
            Candidate(
                number=issue["number"],
                title=issue.get("title") or "",
                labels=[label["name"] for label in issue.get("labels", [])],
                body=cap_text(body, BODY_CHARS),
            )
        )
    return result


def _finding_view(finding: PayloadFinding) -> dict:
    """A finding as the model sees it: what it is and where, nothing else."""
    return finding.model_dump(include={"id", "category", "severity", "path", "summary"})


def build_input(findings: list[PayloadFinding], issues: list[Candidate]) -> str:
    """Build the matcher's input: this scan's findings and the open issues."""
    return json.dumps(
        {"findings": [_finding_view(f) for f in findings], "open_issues": [i.model_dump() for i in issues]},
        indent=2,
    )


def verify(
    output: TrackedOutput, findings: list[PayloadFinding], issues: list[Candidate]
) -> dict[str, list[TrackedLink]]:
    """Check the model's links and group the good ones by finding id.

    A link is dropped if it names an unknown finding or issue, or repeats a finding and issue pair.
    Each finding keeps at most ``MAX_LINKS_PER_FINDING`` links and reasoning is capped in length.
    """
    finding_ids = {f.id for f in findings}
    issue_numbers = {i.number for i in issues}
    seen: set[tuple[str, int]] = set()
    tracked: dict[str, list[TrackedLink]] = {}
    for link in output.links:
        pair = (link.finding_id, link.issue_number)
        if link.finding_id not in finding_ids or link.issue_number not in issue_numbers or pair in seen:
            continue
        seen.add(pair)
        links = tracked.setdefault(link.finding_id, [])
        if len(links) < MAX_LINKS_PER_FINDING:
            links.append(
                TrackedLink(
                    finding_id=link.finding_id,
                    issue_number=link.issue_number,
                    reasoning=cap_text(link.reasoning, REASONING_CHARS),
                )
            )
    return tracked


async def find_tracked(matcher: Agent, payload: Payload, raw_issues: list[dict]) -> dict[str, list[TrackedLink]]:
    """Return links from finding id to the open issues that already raise it.

    Skips the model call when there is nothing to match.
    """
    issues = candidates(raw_issues)
    if not payload.findings or not issues:
        return {}
    result = await matcher.run(build_input(payload.findings, issues))
    return verify(result.output, payload.findings, issues)
