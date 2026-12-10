"""A generic template for creating review guidance toolsets from prompts and minimal structure.

Each tool module gets its own FunctionToolset rather than sharing one.
The agent will discover them all anyway with get_all_toolsets() export.

Guidance documents live in one of two packages:
    - ai_reviewer.skills: documents that double as OpenCode skills. metadata section is
      for OpenCode only — the agent never sees it, it is stripped via code before the
      guidance is returned to the LLM.
    - ai_reviewer.prompts: bot-orchestration-only documents (e.g. agent_context.md,
      agent_prompt.md) that are not necessary for OpenCode standards and run every time.
"""

import re
from importlib.resources import files

from pydantic_ai import FunctionToolset, RunContext

# Added to every guidance render when there is no pull request (whole-repo scans). The guidance
# documents are written for PR reviews; this tells the model how to read them for a scan.
SCAN_NOTE = (
    "Whole-repo scan: there is no pull request. Read 'the PR', 'the diff' and 'changed files' as the files "
    "you sampled from the given ref, and ignore any instruction about posting reviews, inline comments, "
    "diff line numbers or what is new in the PR."
)

_FRONTMATTER_RE = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)


def _strip_frontmatter(text: str) -> str:
    """Remove a leading YAML frontmatter block (used by OpenCode skills), if present."""
    return _FRONTMATTER_RE.sub("", text, count=1)


def make_review_tool(
    name: str,
    prompt_file: str,
    description: str,
    package: str = "ai_reviewer.skills",
) -> FunctionToolset:
    """
    Create a FunctionToolset with a single guidance tool that returns
    a prompt template.

    Args:
        name: Tool function name the LLM will see (e.g. "cdk_review_guidance").
        prompt_file: Path to the file
        description: Docstring/description the LLM sees for this tool.
        package: The package the prompt_file lives in. Defaults to
            "ai_reviewer.skills" for documents that double as OpenCode skills.
            Use "ai_reviewer.prompts" for bot-orchestration-only guidance.
    """
    ts = FunctionToolset()

    def guidance(ctx: RunContext, repository: str, pr_number: int | None = None) -> str:
        resource = files(package).joinpath(*prompt_file.split("/"))
        body = _strip_frontmatter(resource.read_text())
        if pr_number is None:
            return f"Target: {repository} (whole-repo scan)\n\n{SCAN_NOTE}\n\n{body}"
        return f"Target: {repository} / PR #{pr_number}\n\n{body}"

    # # Set the function's identity so Pydantic AI uses the correct tool name
    # and description in the schema it sends to the LLM based on defined values. Otherwise every function
    # would be called "guidance".
    guidance.__name__ = name
    guidance.__doc__ = description
    ts.add_function(guidance, name=name)
    return ts
