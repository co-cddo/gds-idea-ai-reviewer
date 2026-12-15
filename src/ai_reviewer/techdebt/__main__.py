"""Monthly tech-debt scan: scans one repository and writes the result as a GitHub issue.

Run with ``uv run python -m ai_reviewer.techdebt``.
"""

import asyncio
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
from pydantic_ai import Agent

from ai_reviewer.github_server import get_github_server
from ai_reviewer.run_report import estimate_cost
from ai_reviewer.techdebt.compare import apply_first_scanned, compare, make_comparer
from ai_reviewer.techdebt.history import SCHEMA_VERSION, Payload, load_history
from ai_reviewer.techdebt.issues import create_issue, list_open_issues
from ai_reviewer.techdebt.render import render, report_title
from ai_reviewer.techdebt.scan import (
    DEFAULT_MAX_FILES,
    DEFAULT_MODEL_ID,
    DEFAULT_REGION,
    SCAN_GITHUB_TOOLS,
    build_model,
    fetch_default_branch,
    fetch_head_sha,
    make_github_client,
    make_scanner,
    normalise_scan,
    run_scan,
)
from ai_reviewer.techdebt.tracked import TrackedLink, find_tracked, make_matcher
from ai_reviewer.tools import get_all_toolsets

DEFAULT_BOT_LOGIN = "gds-idea-ai-reviewer[bot]"
OPEN_ISSUES_LIMIT = 100  # one page: the most recently updated open issues


@dataclass
class Settings:
    """What a run needs to know about where it is running."""

    token: str
    repo: str
    max_files: int = DEFAULT_MAX_FILES
    bot_login: str = DEFAULT_BOT_LOGIN


def today_utc() -> str:
    """Return today's date in UTC as ``YYYY-MM-DD``."""
    return datetime.now(UTC).date().isoformat()


async def build_payload(settings: Settings, client: httpx.AsyncClient, scanner: Agent, previous_files, today: str):
    """Scan the repository's default branch and return the payload plus the run's messages."""
    ref = await fetch_default_branch(client, settings.repo)
    commit_sha = await fetch_head_sha(client, settings.repo, ref)
    scan, messages = await run_scan(scanner, settings.repo, ref, settings.max_files, previous_files)
    normalised = normalise_scan(scan, messages, today)
    payload = Payload(
        schema_version=SCHEMA_VERSION,
        repo=settings.repo,
        date=today,
        ref=ref,
        commit_sha=commit_sha,
        stack=normalised.stack,
        overall=normalised.overall,
        files_examined=normalised.files_examined,
        findings=normalised.findings,
        findings_dropped=normalised.findings_dropped,
        counts=normalised.counts,
        comparison=None,
    )
    return payload, messages


async def existing_issue_links(
    client: httpx.AsyncClient, repo: str, matcher: Agent, payload: Payload
) -> tuple[dict[str, list[TrackedLink]], list[str]]:
    """Find open issues that already raise the scan's findings.

    This check is a courtesy to readers, so a failure never stops the report: it returns no links and a
    notice for the report to show.
    """
    try:
        raw_issues = await list_open_issues(client, repo, OPEN_ISSUES_LIMIT)
        return await find_tracked(matcher, payload, raw_issues), []
    except Exception as error:  # any failure here must leave the report intact
        return {}, [f"The check for existing open issues failed ({type(error).__name__}), so none are linked."]


async def run_report(
    settings: Settings, client: httpx.AsyncClient, scanner: Agent, comparer: Agent, matcher: Agent, today: str
) -> int:
    """Do the whole scan-compare-publish run and return the exit code.

    A same-day rerun is refused with 1 and no issue. Any other failure raises, so the process exits
    non-zero and the scheduled workflow run shows as failed.
    """
    history = await load_history(client, settings.repo, settings.bot_login)
    if history.previous and history.previous.payload.date == today:
        print(
            f"Error: a tech debt scan for {settings.repo} already ran on {today} (UTC). "
            "Running it twice in a day only adds cost; try again tomorrow.",
            file=sys.stderr,
        )
        return 1

    previous = history.previous
    payload, messages = await build_payload(
        settings, client, scanner, previous.payload.files_examined if previous else None, today
    )
    if previous:
        payload.comparison = await compare(comparer, previous, payload)
        apply_first_scanned(payload, previous.payload)

    tracked, notices = await existing_issue_links(client, settings.repo, matcher, payload)
    body = render(payload, notices=[*history.warnings, *notices], tracked=tracked)
    issue = await create_issue(client, settings.repo, report_title(today), body)
    print(f"Created issue #{issue['number']}: {report_title(today)}")

    cost = estimate_cost(messages)
    if cost is not None:
        print(f"Estimated scan cost (list price, excluding comparison): ${cost:.2f}")
    return 0


def read_settings() -> Settings:
    """Read the run's settings from environment variables, exiting with a message if required ones are missing."""
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("REPO")
    if not token:
        print("Error: GITHUB_TOKEN environment variable is required")
        sys.exit(1)
    if not repo:
        print("Error: REPO environment variable is required")
        sys.exit(1)
    return Settings(
        token=token,
        repo=repo,
        max_files=int(os.environ.get("MAX_FILES", DEFAULT_MAX_FILES)),
        bot_login=os.environ.get("BOT_LOGIN", DEFAULT_BOT_LOGIN),
    )


async def main() -> int:
    """Build the model and clients from the environment and run one scan."""
    settings = read_settings()
    model_id = os.environ.get("MODEL_ID", DEFAULT_MODEL_ID)
    region = os.environ.get("AWS_REGION", DEFAULT_REGION)
    profile = os.environ.get("AWS_PROFILE")
    inference_profile_arn = os.environ.get("BEDROCK_INFERENCE_PROFILE_ARN")
    if inference_profile_arn is not None and not inference_profile_arn.strip():
        print("Error: BEDROCK_INFERENCE_PROFILE_ARN is set but empty (did the command that looks it up fail?)")
        return 1

    print(f"Starting tech debt scan for {settings.repo}")
    print(f"Model: {model_id} | Region: {region}")
    model = build_model(model_id, region, profile, inference_profile_arn)
    toolsets = [get_github_server(settings.token, tools=SCAN_GITHUB_TOOLS), *get_all_toolsets()]
    scanner = make_scanner(model, toolsets)
    comparer = make_comparer(model)
    matcher = make_matcher(model)
    async with make_github_client(settings.token) as client:
        return await run_report(settings, client, scanner, comparer, matcher, today_utc())


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
