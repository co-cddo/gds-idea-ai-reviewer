"""Compare two scans: one LLM call that proposes matches, then Python checks every claim.

The model is a witness, not a judge. It says which findings are the same, which are fixed and
whether things got better or worse. ``verify`` checks each claim against data the run already holds
and drops, weakens or flags anything it cannot back up, so a model error never reaches the issue as
fact.
"""

import json
from dataclasses import dataclass
from importlib.resources import files
from typing import get_args

from pydantic import BaseModel
from pydantic_ai import Agent, ModelRetry, PromptedOutput, RunContext
from pydantic_ai.models import Model

from ai_reviewer.techdebt.history import (
    CategoryJudgement,
    Comparison,
    HistoryEntry,
    Match,
    Payload,
    PayloadFinding,
    SampleChange,
    Verdict,
)
from ai_reviewer.techdebt.scan import Category

COMPARE_RETRIES = 1
MIN_SAMPLE_OVERLAP = 0.7

KNOWN_CATEGORIES = frozenset(get_args(Category))


class ComparisonOutput(BaseModel):
    """What the comparison model returns. Python adds ``new_ids``, ``sample`` and ``warnings``."""

    overall: Verdict
    overall_reasoning: str
    categories: list[CategoryJudgement]
    matches: list[Match]


@dataclass
class AllowedIds:
    """The ids the model may use, passed to the output validator as run dependencies."""

    previous: frozenset[str]
    current: frozenset[str]


def id_problems(output: ComparisonOutput, allowed: AllowedIds) -> list[str]:
    """List every id in ``output`` that is not in the set it must come from."""
    problems = []
    for match in output.matches:
        if match.previous_id not in allowed.previous:
            problems.append(f"previous_id {match.previous_id!r} is not an id from previous_findings")
        if match.current_id is not None and match.current_id not in allowed.current:
            problems.append(f"current_id {match.current_id!r} is not an id from current_findings")
    return problems


def make_comparer(model: Model) -> Agent:
    """Create the comparison agent. It has no tools and retries once when it uses an unknown id."""
    prompt = files("ai_reviewer.prompts").joinpath("techdebt_compare.md").read_text(encoding="utf-8")
    agent: Agent = Agent(
        model,
        instructions=prompt,
        deps_type=AllowedIds,
        output_type=PromptedOutput(ComparisonOutput),
        retries=COMPARE_RETRIES,
    )

    @agent.output_validator
    def check_ids(ctx: RunContext[AllowedIds], output: ComparisonOutput) -> ComparisonOutput:
        problems = id_problems(output, ctx.deps)
        if problems:
            raise ModelRetry("Fix these ids and answer again: " + "; ".join(problems))
        return output

    return agent


def _finding_view(finding: PayloadFinding) -> dict:
    """A finding as the model sees it: no ``first_scanned``, which is for people only."""
    return finding.model_dump(exclude={"first_scanned"})


def build_input(previous: Payload, current: Payload, earlier: list[Payload]) -> str:
    """Build the comparison's input: both finding lists, the files read now and older counts."""
    return json.dumps(
        {
            "previous_findings": [_finding_view(f) for f in previous.findings],
            "current_findings": [_finding_view(f) for f in current.findings],
            "current_files_examined": current.files_examined,
            "earlier_counts": [{"date": p.date, **p.counts.model_dump()} for p in earlier],
        },
        indent=2,
    )


def verify(output: ComparisonOutput, previous: HistoryEntry, current: Payload) -> Comparison:
    """Check the model's claims against the two payloads and return the comparison to store.

    Matches that name an unknown or repeated previous id are dropped. A ``persisting`` claim that does
    not point at a distinct current finding, and a ``resolved`` claim for a file this scan did not read,
    become ``not_rechecked``. A ``persisting`` match whose paths differ is kept with a warning. Previous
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
                if cur_by_id[current_id].path != prev.path:
                    adjusted += 1
                    warnings.append(
                        f"{prev.id} ({prev.path or 'repo-wide'}) was matched to {current_id} "
                        f"({cur_by_id[current_id].path or 'repo-wide'}): the paths differ, so the match is doubtful."
                    )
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
    previous_files = previous.payload.files_examined
    kept = len(set(previous_files) & current_files)
    overlap = kept / len(previous_files) if previous_files else 0.0
    sample = SampleChange(
        kept=kept,
        added=len(current_files - set(previous_files)),
        dropped=len(set(previous_files) - current_files),
        overlap=round(overlap, 3),
    )
    overall: Verdict = output.overall
    if overlap < MIN_SAMPLE_OVERLAP:
        overall = "unclear"
        categories = [c.model_copy(update={"verdict": "unclear"}) for c in categories]
        warnings.append(
            f"The sample changed too much to compare ({kept} of {len(previous_files)} earlier files were read "
            "again), so no better or worse verdict is given."
        )
    if adjusted:
        warnings.append(
            f"{adjusted} of {len(output.matches)} matches were dropped, downgraded or flagged by verification."
        )

    return Comparison(
        previous_issue=previous.issue,
        previous_date=previous.payload.date,
        overall=overall,
        overall_reasoning=output.overall_reasoning,
        categories=categories,
        matches=matches,
        new_ids=[f.id for f in current.findings if f.id not in used_current],
        sample=sample,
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


async def compare(comparer: Agent, previous: HistoryEntry, current: Payload, earlier: list[Payload]) -> Comparison:
    """Run the comparison model and verify its answer.

    Raises:
        pydantic_ai.exceptions.UnexpectedModelBehavior: If the model still uses unknown ids after its retry.
    """
    allowed = AllowedIds(
        previous=frozenset(f.id for f in previous.payload.findings),
        current=frozenset(f.id for f in current.findings),
    )
    result = await comparer.run(build_input(previous.payload, current, earlier), deps=allowed)
    return verify(result.output, previous, current)
