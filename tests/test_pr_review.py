"""
Checks of which events start a review, and of the shell steps, against a stub `gh`.

Run with: uv run --no-project --with pytest --with pyyaml --with actionlint-py pytest tests
"""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).parent.parent / ".github" / "workflows" / "pr-review.yaml"
JOB = yaml.safe_load(WORKFLOW.read_text())["jobs"]["review"]
STEPS = {step["name"]: step for step in JOB["steps"]}
FETCH = "Fetch the diff, the commit list and the linked issues"

# Logs each call, and answers like the API does.
STUB_GH = r"""#!/bin/bash
echo "$*" >> "$RUNNER_TEMP/gh.log"
case "$*" in
  *collaborators/*) echo "$PERMISSION";;
  *DELETE*) exit "${DELETE_STATUS:-0}";;
  *vnd.github.diff*) [ -n "$NO_DIFF" ] && exit 1; for ((i = 0; i < ${FILES:-1}; i++)); do echo "diff --git a/$i b/$i"; done;;
  *compare/*) echo "abc1234 A commit";;
  *html+json*) echo "$BODY";;
  *repos/o/r/issues/1*) echo "# One";;
  *repos/o/r/issues/2*) exit 1;;
  "pr comment"*) cat "${@: -1}";;
  *) echo "Unexpected call: $*" >&2; exit 1;;
esac
"""


def event(**changes: str) -> dict:
    """The values that the conditions read, by default of a push to a same-repo pull request."""
    return {
        "github.repository": "o/r",
        "github.run_id": "99",
        "github.event_name": "pull_request",
        "github.event.action": "synchronize",
        "github.event.label.name": "",
        "github.event.sender.type": "User",
        "github.event.pull_request.number": "7",
        "github.event.pull_request.user.type": "User",
        "github.event.pull_request.head.repo.full_name": "o/r",
        **{f"github.{name.replace('__', '.')}": value for name, value in changes.items()},
    }


FORK = {"event__pull_request__head__repo__full_name": "someone/r"}
LABELED = {
    "event_name": "pull_request_target",
    "event__action": "labeled",
    "event__label__name": "review-fork-pr",
}


def evaluate(expression: str, values: dict):
    """Evaluate a GitHub expression that uses only names, strings, ==, !=, && and ||."""
    code = re.sub(r"github\.[\w.]+", lambda match: repr(values[match[0]]), expression)
    return eval(code.replace("&&", " and ").replace("||", " or "))


@pytest.mark.parametrize(
    ["changes", "starts"],
    [
        pytest.param({}, True, id="same-repo push"),
        pytest.param({"event__sender__type": "Bot"}, False, id="bot pushes to a same-repo PR"),
        pytest.param({"event__pull_request__user__type": "Bot"}, False, id="bot's PR"),
        pytest.param(FORK, False, id="fork push"),
        pytest.param({**FORK, **LABELED}, True, id="label on a fork PR"),
        pytest.param({**FORK, **LABELED, "event__label__name": "bug"}, False, id="other label on a fork PR"),
        pytest.param({**FORK, **LABELED, "event__action": "unlabeled"}, False, id="label removed"),
        pytest.param({**FORK, **LABELED, "event__action": "synchronize"}, False, id="push to a labeled fork PR"),
        pytest.param({**FORK, **LABELED, "event__action": "opened"}, False, id="fork PR opened"),
        pytest.param({**FORK, **LABELED, "event__sender__type": "Bot"}, False, id="bot labels a fork PR"),
        pytest.param({**FORK, **LABELED, "event__pull_request__user__type": "Bot"}, False, id="label on a bot's fork PR"),
        pytest.param(LABELED, False, id="label on a same-repo PR"),
        pytest.param({**FORK, **LABELED, "event_name": "issue_comment"}, False, id="another event"),
    ],
)
def test_which_events_start_a_review(changes: dict, starts: bool):
    assert evaluate(JOB["if"], event(**changes)) is starts


@pytest.mark.parametrize(
    ["changes", "group"],
    [
        pytest.param({}, "pr-review-7", id="a push replaces the review in progress"),
        pytest.param({"event__sender__type": "Bot"}, "pr-review-99", id="a bot's push does not"),
        pytest.param(LABELED, "pr-review-99", id="nor does a label on a same-repo PR"),
        pytest.param({**FORK, **LABELED, "event__label__name": "bug"}, "pr-review-99", id="nor another label on a fork"),
    ],
)
def test_what_replaces_a_review_in_progress(changes: dict, group: str):
    prefix, expression = re.fullmatch(r"(.*)\$\{\{ (.*) }}", JOB["concurrency"]["group"]).groups()
    assert prefix + evaluate(expression, event(**changes)) == group


@pytest.fixture
def run(tmp_path: Path):
    """Run a step the way GitHub does. Its result has the calls to gh in `calls`."""
    for name in ("bin", "workspace", "temp"):
        (tmp_path / name).mkdir()
    gh = tmp_path / "bin" / "gh"
    gh.write_text(STUB_GH)
    gh.chmod(0o755)

    def run_step(name: str, **env: str) -> subprocess.CompletedProcess:
        step_env = {
            "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path / "temp"),
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "SENDER": "someone",
            "REPO_API_PATH": "repos/o/r",
            "LABEL_API_PATH": "repos/o/r/issues/7/labels/review-fork-pr",
            "PR_API_PATH": "repos/o/r/pulls/7",
            "COMPARE_API_PATH": "repos/o/r/compare/base...head",
            "PR_URL": "url",
            "HEAD_SHA": "head",
            "RUN_URL": "run",
            **env,
        }
        command = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", STEPS[name]["run"]]
        result = subprocess.run(command, cwd=tmp_path / "workspace", env=step_env, capture_output=True, text=True)
        log = tmp_path / "temp" / "gh.log"
        result.calls = log.read_text().splitlines() if log.exists() else []
        return result

    return run_step


CHECK = "Check who added the label, and remove it"


@pytest.mark.parametrize("permission", ["admin", "write"])
def test_label_by_somebody_with_write_access_is_used_up(run, permission: str):
    result = run(CHECK, PERMISSION=permission)
    assert result.returncode == 0, result.stderr
    assert "-X DELETE repos/o/r/issues/7/labels/review-fork-pr" in result.calls[-1]


@pytest.mark.parametrize("permission", ["read", "none", ""])
def test_label_by_anybody_else_stops_the_run(run, permission: str):
    # GitHub reports the triage role as read.
    result = run(CHECK, PERMISSION=permission)
    assert result.returncode == 1
    assert "::error::Not reviewed" in result.stdout
    assert not any("DELETE" in call for call in result.calls)


def test_label_that_is_already_gone_does_not_stop_the_run(run):
    assert run(CHECK, PERMISSION="write", DELETE_STATUS="1").returncode == 0


def test_label_check_is_first_and_runs_for_every_fork():
    step = JOB["steps"][0]
    assert step["name"] == CHECK
    assert step["if"] == "github.event_name == 'pull_request_target'"


def test_diff_and_commits_are_those_of_the_events_head(run):
    result = run(FETCH, BODY="")
    assert result.returncode == 0, result.stderr
    # The pull request's own endpoints follow its current head, so only the description may come from there.
    assert [call for call in result.calls if "pulls/7" in call and "html+json" not in call] == []
    assert sum("repos/o/r/compare/base...head" in call for call in result.calls) == 2
    env = STEPS[FETCH]["env"]
    assert env["COMPARE_API_PATH"].endswith(
        "/compare/${{ github.event.pull_request.base.sha }}...${{ github.event.pull_request.head.sha }}"
    )


@pytest.mark.parametrize("env", [{"NO_DIFF": "1"}, {"FILES": "0"}, {"FILES": "301"}])
def test_missing_or_very_large_diff_stops_the_run(run, env: dict):
    result = run(FETCH, BODY="", **env)
    assert result.returncode == 1
    assert "::error::Not reviewed" in result.stdout


def test_review_is_posted_with_the_commit_and_the_unread_issues(run, tmp_path: Path):
    link = '<a href="https://github.com/o/r/issues/{}">'
    assert run(FETCH, BODY=link.format(1) + link.format(2), FILES="300").returncode == 0
    assert "Run both" in (tmp_path / "output").read_text()

    execution = tmp_path / "execution.json"
    execution.write_text(json.dumps([{"type": "result", "result": "interim"}, {"type": "result", "result": "final"}]))
    comment = run("Post the review", EXECUTION_FILE=str(execution)).stdout
    assert comment.startswith("final\n")
    assert "- https://github.com/o/r/issues/2" in comment
    assert comment.endswith("[Automated review](run) of head\n")


def test_fork_code_is_never_checked_out():
    [checkout] = [step for step in JOB["steps"] if step.get("uses", "").startswith("actions/checkout@")]
    assert checkout["with"] == {"ref": "${{ github.event.pull_request.base.sha }}", "persist-credentials": False}


def test_scripts_contain_no_expressions():
    assert [name for name, step in STEPS.items() if "${{" in step.get("run", "")] == []


def test_token_and_tools_are_limited():
    assert JOB["permissions"] == {"contents": "read", "issues": "read", "pull-requests": "write"}
    inputs = STEPS["Review"]["with"]
    assert inputs["allow_fork_prs"] == "true"
    assert not {"allowed_non_write_users", "allowed_bots", "track_progress"} & set(inputs)
    assert "--restricted" in inputs["claude_args"]
    assert "--tools Skill,Agent,Read,Grep,Glob\n" in inputs["claude_args"]
    assert '--disallowedTools "Read(./.git/**)"' in inputs["claude_args"]


def test_workflow_passes_actionlint():
    result = subprocess.run(["actionlint", "-no-color", str(WORKFLOW)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ["result", "shown"],
    [
        ({"result": "API Error: 429\nslow down"}, "::error::API Error: 429 slow down"),
        ({"subtype": "error_max_turns"}, "::error::error_max_turns"),
    ],
)
def test_a_failed_review_says_why(tmp_path: Path, result: dict, shown: str):
    log = [{"type": "system"}, {"type": "result", **result}]
    (tmp_path / "claude-execution-output.json").write_text(json.dumps(log))
    script = STEPS["Show why the review failed"]["run"]
    env = {**os.environ, "RUNNER_TEMP": str(tmp_path)}
    answer = subprocess.run(["bash", "-eo", "pipefail", "-c", script], env=env, capture_output=True, text=True)
    assert answer.stdout.strip() == shown, answer.stderr
