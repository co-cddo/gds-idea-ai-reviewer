"""Scan one repository for tech debt with the reviewer's guidance tools.

Shared by the monthly issue entrypoint (``python -m ai_reviewer.techdebt``) and the local multi-repo
CLI in ``scripts/techdebt/techdebt_scan.py``. The scan is read-only: the GitHub toolset it is given
cannot post anything.
"""

import json
from collections import Counter
from dataclasses import dataclass
from importlib.resources import files
from typing import Literal

import httpx
from pydantic import BaseModel
from pydantic_ai import Agent, PromptedOutput
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models import Model
from pydantic_ai.models.bedrock import BedrockConverseModel, BedrockModelSettings
from pydantic_ai.providers.bedrock import BedrockProvider
from pydantic_ai.usage import UsageLimits

from ai_reviewer import config
from ai_reviewer.github_comments import GITHUB_API, TIMEOUT_SECONDS
from ai_reviewer.techdebt.history import Counts, PayloadFinding

DEFAULT_MODEL_ID = "anthropic.claude-sonnet-5-5"
DEFAULT_REGION = "eu-west-2"
DEFAULT_MAX_FILES = 25

# Read-only subset of the GitHub MCP tools: a scan must never be able to post a review.
SCAN_GITHUB_TOOLS = ("get_file_contents", "get_repository_tree")

# A scan reads many files, so allow more model requests than pydantic-ai's default cap.
MAX_REQUESTS_PER_REPO = 150

# What a report issue keeps of a scan, so the payload stays well under GitHub's size limit.
MAX_FINDINGS = 40
MAX_SUMMARY_CHARS = 600

Category = Literal[
    "bug_security",
    "overengineering",
    "python_cleanliness",
    "docstrings",
    "docs_readme",
    "cdk",
    "dash",
    "testing",
    "dependencies",
    "other",
]
Severity = Literal["critical", "suggestion", "nit"]


class Finding(BaseModel):
    """One tech-debt finding in a repository."""

    category: Category
    severity: Severity
    path: str | None = None
    summary: str
    recurring_pattern: str
    raised_by: str


class RepoScan(BaseModel):
    """The model's scan of one repository."""

    stack: str
    files_examined: list[str]
    overall: str
    findings: list[Finding]


class RepoAccessError(Exception):
    """The token cannot read the repository (missing, no permission, or SSO not authorised)."""


def scan_prompt() -> str:
    """Return the scan agent's instructions (``prompts/techdebt_scan.md``)."""
    return files("ai_reviewer.prompts").joinpath("techdebt_scan.md").read_text(encoding="utf-8")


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


def make_scanner(model: Model, toolsets: list) -> Agent:
    """Create the per-repo scan agent.

    Uses prompted output (the model writes JSON as text) because Sonnet 5.5 with thinking set to
    "between_tools" rejects the forced ``tool_choice`` that pydantic-ai's default tool output sends.
    """
    return Agent(
        model,
        instructions=scan_prompt(),
        toolsets=toolsets,
        output_type=PromptedOutput(RepoScan),
    )


def make_github_client(token: str, transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """Create the HTTP client used for repository lookups, issue history and issue writing."""
    return httpx.AsyncClient(
        base_url=GITHUB_API,
        timeout=TIMEOUT_SECONDS,
        transport=transport,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )


async def fetch_default_branch(client: httpx.AsyncClient, repo: str) -> str:
    """Return the repo's default branch, failing early and clearly if the token cannot read it."""
    response = await client.get(f"/repos/{repo}")
    if response.status_code in (401, 403, 404):
        raise RepoAccessError(
            f"{repo} is not accessible with this token (HTTP {response.status_code}); "
            "check the name, the token's access and SSO authorisation"
        )
    response.raise_for_status()
    return response.json()["default_branch"]


async def fetch_head_sha(client: httpx.AsyncClient, repo: str, ref: str) -> str:
    """Return the commit SHA that ``ref`` points at, so an issue records exactly what was scanned."""
    response = await client.get(f"/repos/{repo}/commits/{ref}")
    response.raise_for_status()
    return response.json()["sha"]


def build_query(repo: str, ref: str, max_files: int, previous_files: list[str] | None = None) -> str:
    """Build the per-repo user prompt, optionally naming the files the previous scan examined."""
    query = (
        f"Scan repository {repo} at ref {ref} for tech debt. Read at most {max_files} files from "
        f"that ref, prioritising entrypoints, the largest modules and tests. Use the guidance tools "
        f"that match what the repository contains (omit pr_number when calling them) and return the "
        f"structured result."
    )
    if previous_files:
        query += (
            "\n\nFiles examined by the previous scan (read these first, skipping any that no longer exist, "
            "then add files not listed here):\n" + "\n".join(f"- {path}" for path in previous_files)
        )
    return query


async def run_scan(
    scanner: Agent, repo: str, ref: str, max_files: int, previous_files: list[str] | None = None
) -> tuple[RepoScan, list[ModelMessage]]:
    """Run the scan agent and return its output with the full message history."""
    result = await scanner.run(
        build_query(repo, ref, max_files, previous_files),
        usage_limits=UsageLimits(request_limit=MAX_REQUESTS_PER_REPO),
    )
    return result.output, result.all_messages()


def files_read(messages: list[ModelMessage]) -> list[str]:
    """Return the distinct paths the model requested with ``get_file_contents``, in first-read order.

    This is the record of what was actually read; the model's own ``files_examined`` is not trusted.
    A leading slash is dropped so paths match the repository-relative paths used in findings.
    """
    paths: list[str] = []
    for message in messages:
        if not isinstance(message, ModelResponse):
            continue
        for part in message.parts:
            if not isinstance(part, ToolCallPart) or part.tool_name != "get_file_contents":
                continue
            args = part.args if isinstance(part.args, dict) else json.loads(part.args or "{}")
            path = str(args.get("path", "")).lstrip("/")
            if path and path not in paths:
                paths.append(path)
    return paths


_SEVERITY_RANK = {"critical": 0, "suggestion": 1, "nit": 2}


def cap_text(text: str, limit: int) -> str:
    """Cut ``text`` to at most ``limit`` characters, marking the cut with an ellipsis."""
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


@dataclass
class NormalisedScan:
    """A scan reduced to what the payload stores, with every number computed by Python."""

    findings: list[PayloadFinding]
    findings_dropped: int
    files_examined: list[str]
    counts: Counts
    stack: str
    overall: str


def normalise_scan(scan: RepoScan, messages: list[ModelMessage], date: str) -> NormalisedScan:
    """Turn the scanner's output into payload data.

    Keeps at most ``MAX_FINDINGS`` findings (critical first, then suggestion, then nit; ties in scan
    order), caps summaries, gives each finding a date-qualified id and ``first_scanned`` of ``date``,
    and takes ``files_examined`` from the tool calls in ``messages`` instead of the model's own list.
    """
    ordered = sorted(scan.findings, key=lambda f: _SEVERITY_RANK[f.severity])  # sorted() is stable
    kept = ordered[:MAX_FINDINGS]
    findings = [
        PayloadFinding(
            id=f"{date}/T{number}",
            category=finding.category,
            severity=finding.severity,
            path=finding.path or "",
            summary=cap_text(finding.summary, MAX_SUMMARY_CHARS),
            recurring_pattern=finding.recurring_pattern or None,
            first_scanned=date,
        )
        for number, finding in enumerate(kept, start=1)
    ]
    counts = Counts(
        by_severity=dict(Counter(f.severity for f in findings)),
        by_category=dict(Counter(f.category for f in findings)),
        total=len(findings),
    )
    return NormalisedScan(
        findings=findings,
        findings_dropped=len(ordered) - len(kept),
        files_examined=files_read(messages),
        counts=counts,
        stack=cap_text(scan.stack, MAX_SUMMARY_CHARS),
        overall=cap_text(scan.overall, MAX_SUMMARY_CHARS),
    )
