# Review outcome assessment

Two scripts that work out what happened to the AI reviewer's findings, and how people felt about the review. Nothing is posted to GitHub. Design: [`docs/specs/01-review-outcome-assessment.md`](../docs/specs/01-review-outcome-assessment.md).

1. `scrape_review_feedback.py` finds every PR labelled `ai-review` and saves, per PR, the AI review, the human comments after it and the code pushed since. It talks to GitHub only.
2. `analyse_review_feedback.py` reads that file and sends each PR to Claude on AWS Bedrock (through a pydantic-ai agent that returns a validated `PRAssessment`). It then checks the model's claims in Python and writes the reports. It talks to AWS only.

The scraped file and the reports contain private PR content (comments, commit messages, patches). They are git-ignored (`feedback.json`, `feedback_analysis/`). Do not commit or share them.

## Prerequisites

- `uv sync` from the repo root.
- Step 1: the [GitHub CLI](https://cli.github.com/) logged in (`gh auth login`) with access to the repos in the org you scrape. If the org enforces SSO, authorise your login for it. No Docker and no AWS needed.
- Step 2: AWS credentials that can call Bedrock `InvokeModel` in `eu-west-2`, and a Bedrock inference profile ARN. No GitHub token and no Docker needed.

## Step 1: scrape

```sh
uv run python scripts/scrape_review_feedback.py --out feedback.json
```

Progress goes to stderr. At the end it prints a summary listing PRs whose comments failed to load and PRs whose code changes were unavailable (for example after a force-push). Those PRs are still saved, with comments only.

| Flag | Default | Purpose |
|---|---|---|
| `--out FILE` | stdout | Where to write the JSON. Always set this. |
| `--org` | `co-cddo` | GitHub organisation to search. |
| `--label` | `ai-review` | PR label to search for (current labels only). |
| `--bot-login` | `gds-idea-ai-reviewer[bot]` | Author of the AI reviews. |

For another org (for example `gds-dtx`), run it again with `--org gds-dtx --out feedback-dtx.json`.

## Step 2: analyse

### Provide your AWS credentials

The analyser uses the same environment variables as the reviewer. Use an AWS profile (SSO or access keys) rather than pasting keys into the command line:

```sh
aws sso login --profile <your-bedrock-profile>      # if the profile uses SSO

export AWS_PROFILE=<your-bedrock-profile>
export AWS_REGION=eu-west-2                         # default
export BEDROCK_INFERENCE_PROFILE_ARN=<arn>
```

If you do not use a profile, the standard `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` variables work too.

The base model ID cannot be invoked on demand, so you need `BEDROCK_INFERENCE_PROFILE_ARN`. The ARNs are published to SSM, one per team:

```sh
export BEDROCK_INFERENCE_PROFILE_ARN=$(aws ssm get-parameter \
  --name /ai-reviewer/inference-profiles/<team> \
  --query Parameter.Value --output text --profile <your-bedrock-profile> --region eu-west-2)
```

Requests through your team's profile are billed to that team, so pick the right one.

| Variable | Default | Purpose |
|---|---|---|
| `AWS_PROFILE` | none | AWS profile to use. |
| `AWS_REGION` | `eu-west-2` | Bedrock region. |
| `BEDROCK_INFERENCE_PROFILE_ARN` | none | Required. Application inference profile to route requests through; the analyser stops with a message if it is unset or empty. |
| `MODEL_ID` | `anthropic.claude-sonnet-5-5` | Model (or `--model-id`). |

### Run a trial first

Each PR is one model call, now including patches, so try three before the full set:

```sh
uv run python scripts/analyse_review_feedback.py --in feedback.json --limit 3
```

Open `feedback_analysis/prs/*.md` and check each row against the PR on GitHub, using the links in the table. Then run all of them:

```sh
uv run python scripts/analyse_review_feedback.py --in feedback.json
```

The run prints an estimated cost at the end (list prices, not your AWS bill).

| Flag | Default | Purpose |
|---|---|---|
| `--in FILE` | required | JSON from step 1. |
| `--out-dir DIR` | `feedback_analysis` | Where outputs go. |
| `--limit N` | none | Assess only the first N eligible PRs. |
| `--concurrency N` | 4 | Parallel model calls. |
| `--force` | off | Assess everything again, ignoring stored results. |
| `--model-id` | `$MODEL_ID` or the default above | Bedrock model. |

## Outputs

In `--out-dir`:

| File | Contents |
|---|---|
| `per_pr.jsonl` | One verified record per PR. This is the audit trail, including every `adjustments` entry. |
| `prs/<owner>__<repo>__<number>.md` | One file per PR: findings table with links and quotes, then a "Reviewer feedback" section. |
| `report.md` | Counts, every finding (adjusted and doubtful ones first), and a "User satisfaction" section with the actual quotes. No LLM call is used to build it. |

How to read a finding:

- **Outcome:** `acted_on` (changed; the Notes column says `code confirmed` when a changed file or commit backs it up, or `stated only` when only a comment does), `disputed` (not acted on, with a reason: `ai_wrong` = incorrect, misread, already covered or intentional; `declined_valid` = fair point, chosen not to act; `deferred` = agreed, later), `not_addressed` or `no_signal`.
- **Evidence:** `stated` (a person said so in a comment or commit message), `change_matches` (a later patch fits the finding, nobody said so; this does not mean the AI caused it) or `none`.
- **Notes:** `adjusted` means Python downgraded or dropped something the model claimed. `quote_unverified` means the model's quote of the review was not found in it. `no action asked` means the review itself said nothing needed doing, so the finding is never shown as `not_addressed`; the report counts these apart. Quotes are matched ignoring Markdown marks (`**`, backticks, `_`, links).

## Rerunning

- A rerun skips PRs already stored at the current `SCHEMA_VERSION` and assesses only new ones. Records from an older version are assessed again, and their old lines are removed from `per_pr.jsonl` at the start of the run.
- If you scrape again later, PRs already in `per_pr.jsonl` are not reassessed, so their record will not reflect newer comments or commits. Use `--force`, or a new `--out-dir`.
- One failed PR does not stop the run. It is listed at the end, and a rerun retries it.
- The report covers only this run's selection, so `--limit 3` gives a three-PR report.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `gh: command not found` or auth error in step 1 | Install the GitHub CLI and run `gh auth login`. |
| A repo is missing from the scrape | Your `gh` login cannot read it, or its SSO is not authorised. |
| "search returned 1000 PRs, the cap" warning | `gh` caps search at 1000, so the scrape may be incomplete. |
| `ExpiredToken` or `UnrecognizedClientException` in step 2 | Your AWS session expired. Run `aws sso login` again. |
| `AccessDeniedException` / "on-demand throughput isn't supported" | `BEDROCK_INFERENCE_PROFILE_ARN` is not set, or your role cannot invoke that profile. |
| A PR is listed as changes unavailable | The compare against the reviewed commit failed (for example a force-push). Only its comments were assessed, and no finding is marked `not_addressed`. |
