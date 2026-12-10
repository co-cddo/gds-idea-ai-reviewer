"""Compare two scans: one LLM call that proposes matches, then Python checks every claim.

The model is a witness, not a judge. It says which findings are the same, which are fixed and
whether things got better or worse. ``verify`` checks each claim against data the run already holds
and drops, weakens or flags anything it cannot back up, so a model error never reaches the issue as
fact.
"""

import json
from importlib.resources import files
from typing import get_args

from pydantic import BaseModel
from pydantic_ai import Agent, PromptedOutput
from pydantic_ai.models import Model

from ai_reviewer.techdebt.history import (
    CategoryJudgement,
    Comparison,
    HistoryEntry,
    Match,
    Payload,
    PayloadFinding,
    Verdict,
)
from ai_reviewer.techdebt.scan import Category

KNOWN_CATEGORIES = frozenset(get_args(Category))


class ComparisonOutput(BaseModel):
    """What the comparison model returns. Python adds ``new_ids`` and ``warnings``."""

    overall: Verdict
    overall_reasoning: str
    categories: list[CategoryJudgement]
    matches: list[Match]


def make_comparer(model: Model) -> Agent:
    """Create the comparison agent. It has no tools; ``verify`` checks whatever ids it returns."""
    prompt = files("ai_reviewer.prompts").joinpath("techdebt_compare.md").read_text(encoding="utf-8")
    return Agent(model, instructions=prompt, output_type=PromptedOutput(ComparisonOutput))


def _finding_view(finding: PayloadFinding) -> dict:
    """A finding as the model sees it: no ``first_scanned``, which is for people only."""
    return finding.model_dump(exclude={"first_scanned"})


def build_input(previous: Payload, current: Payload) -> str:
    """Build the comparison's input: both finding lists and the files each scan read."""
    return json.dumps(
        {
            "previous_findings": [_finding_view(f) for f in previous.findings],
            "current_findings": [_finding_view(f) for f in current.findings],
            "previous_files_examined": previous.files_examined,
            "current_files_examined": current.files_examined,
        },
        indent=2,
    )


def verify(output: ComparisonOutput, previous: HistoryEntry, current: Payload) -> Comparison:
    """Check the model's claims against the two payloads and return the comparison to store.

    Matches that name an unknown or repeated previous id are dropped. A ``persisting`` claim that does
    not point at a distinct current finding, and a ``resolved`` claim for a file this scan did not read,
    become ``not_rechecked``. Previous
    findings the model skipped become ``not_rechecked``. Every adjustment is counted in a warning.
    """
    prev_by_id = {f.id: f for f in previous.payload.findings}
    cur_by_id = {f.id: f for f in current.findings}
    current_files = set(current.files_examined)
    warnings: list[str] = []
    adjusted = 0
    matches: list[Match] = []
    seen: set[str] = set()
    used_current: set[str] = set()

    for match in output.matches:
        if match.previous_id not in prev_by_id or match.previous_id in seen:
            adjusted += 1
            warnings.append(f"Dropped a match for {match.previous_id}: not a distinct finding from the previous scan.")
            continue
        seen.add(match.previous_id)
        prev = prev_by_id[match.previous_id]
        status, current_id = match.status, match.current_id
        if status == "persisting":
            if current_id is None or current_id not in cur_by_id or current_id in used_current:
                adjusted += 1
                warnings.append(f"{prev.id} was marked persisting without a distinct current finding; not rechecked.")
                status, current_id = "not_rechecked", None
            else:
                used_current.add(current_id)
        elif status == "resolved":
            if current_id is not None or prev.path not in current_files:
                adjusted += 1
                warnings.append(f"{prev.id} was marked resolved but its file was not read in this scan; not rechecked.")
                status, current_id = "not_rechecked", None
        else:
            current_id = None
        matches.append(Match(previous_id=prev.id, current_id=current_id, status=status, reasoning=match.reasoning))

    for finding in previous.payload.findings:  # findings the model skipped
        if finding.id not in seen:
            matches.append(
                Match(previous_id=finding.id, current_id=None, status="not_rechecked", reasoning="Not matched.")
            )

    categories = [c for c in output.categories if c.category in KNOWN_CATEGORIES]
    if adjusted:
        warnings.append(f"{adjusted} of {len(output.matches)} matches were dropped or downgraded by verification.")

    return Comparison(
        previous_issue=previous.issue,
        previous_date=previous.payload.date,
        overall=output.overall,
        overall_reasoning=output.overall_reasoning,
        categories=categories,
        matches=matches,
        new_ids=[f.id for f in current.findings if f.id not in used_current],
        warnings=warnings,
    )


def apply_first_scanned(current: Payload, previous: Payload) -> None:
    """Carry ``first_scanned`` over to current findings that a verified ``persisting`` match ties to a previous one."""
    prev_by_id = {f.id: f for f in previous.findings}
    cur_by_id = {f.id: f for f in current.findings}
    assert current.comparison is not None
    for match in current.comparison.matches:
        if match.status == "persisting" and match.current_id:
            cur_by_id[match.current_id].first_scanned = prev_by_id[match.previous_id].first_scanned


async def compare(comparer: Agent, previous: HistoryEntry, current: Payload) -> Comparison:
    """Run the comparison model and verify its answer."""
    result = await comparer.run(build_input(previous.payload, current))
    return verify(result.output, previous, current)
