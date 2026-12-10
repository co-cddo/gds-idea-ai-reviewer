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
from ai_reviewer.techdebt.history import HISTORY_SCAN_LIMIT, SCHEMA_VERSION, Payload, load_history
from ai_reviewer.techdebt.issues import (
    FAILURE_MARKER,
    create_comment,
    create_issue,
    find_open_failure_issue,
)
from ai_reviewer.techdebt.render import failure_title, render, report_title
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
from ai_reviewer.tools import get_all_toolsets

DEFAULT_BOT_LOGIN = "gds-idea-ai-reviewer[bot]"
FAILURE_MESSAGE_CHARS = 500


@dataclass
class Settings:
    """What a run needs to know about where it is running."""

    token: str
    repo: str
    max_files: int = DEFAULT_MAX_FILES
    bot_login: str = DEFAULT_BOT_LOGIN
    server_url: str | None = None
    run_id: str | None = None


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


async def post_report(client: httpx.AsyncClient, repo: str, title: str, body: str, comments: list[str]) -> None:
    """Create the report issue, then its overflow comments; a failed comment only warns."""
    issue = await create_issue(client, repo, title, body)
    print(f"Created issue #{issue['number']}: {title}")
    for index, comment in enumerate(comments, start=1):
        try:
            await create_comment(client, repo, issue["number"], comment)
        except httpx.HTTPError as exc:
            print(f"Warning: could not post overflow comment {index} of {len(comments)}: {exc}", file=sys.stderr)


async def run_report(settings: Settings, client: httpx.AsyncClient, scanner: Agent, comparer: Agent, today: str) -> int:
    """Do the whole scan-compare-publish run, raising on any failure."""
    history = await load_history(client, settings.repo, settings.bot_login)
    if any(entry.payload.date == today for entry in history.entries):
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
        payload.comparison = await compare(comparer, previous, payload, [e.payload for e in history.entries[1:]])
        apply_first_scanned(payload, previous.payload)

    body, comments = render(payload, notices=history.warnings)
    await post_report(client, settings.repo, report_title(today), body, comments)

    cost = estimate_cost(messages)
    if cost is not None:
        print(f"Estimated scan cost (list price, excluding comparison): ${cost:.2f}")
    return 0


def failure_body(settings: Settings, today: str, exc: Exception) -> str:
    """Describe a failed run without the token, the payload marker or more than a short message."""
    message = str(exc).replace(settings.token, "***")[:FAILURE_MESSAGE_CHARS].replace("```", "'''")
    lines = [
        FAILURE_MARKER,
        f"The tech debt scan of {settings.repo} failed on {today} (UTC).",
        "",
        f"`{type(exc).__name__}`",
        "",
        "```",
        message,
        "```",
    ]
    if settings.server_url and settings.run_id:
        lines += ["", f"Run: {settings.server_url}/{settings.repo}/actions/runs/{settings.run_id}"]
    return "\n".join(lines)


async def report_failure(settings: Settings, client: httpx.AsyncClient, today: str, exc: Exception) -> None:
    """Open a failure issue, or comment on the open one, so a failed monthly run is not silent."""
    body = failure_body(settings, today, exc)
    existing = await find_open_failure_issue(client, settings.repo, settings.bot_login, HISTORY_SCAN_LIMIT)
    if existing is not None:
        await create_comment(client, settings.repo, existing, body)
        print(f"Commented on open failure issue #{existing}")
    else:
        issue = await create_issue(client, settings.repo, failure_title(today), body)
        print(f"Created failure issue #{issue['number']}")


async def execute(settings: Settings, client: httpx.AsyncClient, scanner: Agent, comparer: Agent, today: str) -> int:
    """Run the monthly scan and return the process exit code.

    A same-day rerun is refused with exit code 1 and no issue. Any other failure opens (or comments on)
    a failure issue and still returns a non-zero code, even if the failure issue cannot be written.
    """
    try:
        return await run_report(settings, client, scanner, comparer, today)
    except Exception as exc:  # noqa: BLE001 - every failure must end in a failure issue and a non-zero exit
        print(
            f"Error: tech debt scan failed: {type(exc).__name__}: {str(exc).replace(settings.token, '***')}",
            file=sys.stderr,
        )
        try:
            await report_failure(settings, client, today, exc)
        except Exception as report_exc:  # noqa: BLE001
            message = str(report_exc).replace(settings.token, "***")
            print(f"Error: could not write the failure issue: {type(report_exc).__name__}: {message}", file=sys.stderr)
        return 1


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
        server_url=os.environ.get("GITHUB_SERVER_URL"),
        run_id=os.environ.get("GITHUB_RUN_ID"),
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
    async with make_github_client(settings.token) as client:
        return await execute(settings, client, scanner, comparer, today_utc())


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
