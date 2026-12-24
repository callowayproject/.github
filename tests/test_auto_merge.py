"""
Checks of which pull requests are merged automatically, against a stub `gh`.

Run with: uv run --no-project --with pytest --with pyyaml --with actionlint-py pytest tests
"""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).parent.parent / ".github" / "workflows" / "auto-merge.yaml"
SOURCE = yaml.safe_load(WORKFLOW.read_text())
JOBS = SOURCE["jobs"]
DEPENDABOT, PRE_COMMIT_CI = "dependabot[bot]", "pre-commit-ci[bot]"
ENABLE = "pr merge 7 --auto --merge --match-head-commit head"
DISABLE = "pr merge 7 --disable-auto"
MERGE = "pr merge 7 --merge --match-head-commit head"

# Logs each `gh pr` call. Answers `gh api` from the JSON file named after the path, through --jq.
STUB_GH = r"""#!/bin/bash
if [ "$1" = pr ]; then echo "$*" >> "$RUNNER_TEMP/gh.log"; exit; fi
shift
while [ $# -gt 0 ]; do
  case "$1" in
    --paginate) ;;
    --jq) shift; filter=$1;;
    *) path=${1%%\?*};;
  esac
  shift
done
file="$RUNNER_TEMP/api/${path//\//_}.json"
[ -f "$file" ] || { echo "HTTP 404: $path" >&2; exit 1; }
jq -r "$filter" "$file"
"""


def commit(author: str, sha: str = "head", committer: str = "web-flow", verified: bool = True, message: str = "") -> dict:
    """A commit as the API returns it. GitHub's own commits, bots' included, have web-flow as the committer."""
    return {
        "sha": sha,
        "author": {"login": author, "type": "Bot" if author.endswith("[bot]") else "User"},
        "committer": {"login": committer},
        "commit": {"message": message, "verification": {"verified": verified}},
    }


@pytest.fixture
def run_job(tmp_path: Path):
    """Run the shell steps of a job the way GitHub does. Returns the calls to `gh pr`."""
    api = tmp_path / "api"
    api.mkdir()
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(STUB_GH)
    gh.chmod(0o755)

    def run(job: str, answers: dict, updates: str = "") -> list[str]:
        for path, answer in answers.items():
            (api / f"{path.replace('/', '_')}.json").write_text(json.dumps(answer))
        values = {
            "github.token": "token",
            "github.repository": "o/r",
            "github.event.pull_request.number": "7",
            "github.event.pull_request.base.ref": "master",
            "github.event.pull_request.head.sha": "head",
            "github.event.sha || github.event.workflow_run.head_sha": "head",
            "steps.metadata.outputs.updated-dependencies-json": updates,
        }
        for step in JOBS[job]["steps"]:
            if "run" not in step:
                continue
            env = {**SOURCE["env"], **JOBS[job].get("env", {}), **step.get("env", {})}
            env = {name: re.sub(r"\$\{\{ (.*?) }}", lambda match: values[match[1]], text) for name, text in env.items()}
            env |= {"PATH": f"{gh.parent}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path)}
            env |= {"GITHUB_OUTPUT": str(tmp_path / "output")}
            command = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]]
            result = subprocess.run(command, env=env, capture_output=True, text=True)
            print(result.stdout, result.stderr)
        log = tmp_path / "gh.log"
        return log.read_text().splitlines() if log.exists() else []

    return run


def update(previous: str, new: str, kind: str, name: str = "a") -> dict:
    """The fields that the workflow reads from an entry in fetch-metadata's updated-dependencies-json."""
    update_type = f"version-update:semver-{kind}" if kind else ""
    return {"dependencyName": name, "updateType": update_type, "prevVersion": previous, "newVersion": new}


REQUIRED = [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "Tests passed"}]}}]


def dependabot_answers(message: str = "", commits: list | None = None, enabled_by: str = "", rules: list = REQUIRED) -> dict:
    commits = commits if commits is not None else [commit(DEPENDABOT, message=message)]
    return {
        "repos/o/r/pulls/7": {"auto_merge": {"enabled_by": {"login": enabled_by}} if enabled_by else None},
        "repos/o/r/pulls/7/commits": commits,
        "repos/o/r/commits/head": commits[-1],
        "repos/o/r/rules/branches/master": rules,
    }


# The messages are of real pull requests, shortened. The updates are what fetch-metadata 3.1.0 returned for them.
GITPYTHON = "Bump gitpython from 3.1.50 to 3.2.1\n\nBumps [gitpython](https://github.com/x/y) from 3.1.50 to 3.2.1.\n"
SAFE = [update("3.1.50", "3.2.1", "minor")]
GROUP = "Bump the uv group\n\nUpdates `a` from 1.0.0 to 1.0.1\n- [x](y)\n\nUpdates `b` from {} to {}\n"
PATCH = update("1.0.0", "1.0.1", "patch")


@pytest.mark.parametrize(
    ["message", "updates", "enabled"],
    [
        pytest.param(GITPYTHON, SAFE, True, id="minor"),
        pytest.param("Bumps [a](b) from v4.37.7 to v4.37.8.", [update("v4.37.7", "4.37.8", "patch")], True, id="patch"),
        pytest.param("Bumps [a](b) from 4 to 5.", [update("4", "5", "major")], False, id="major"),
        pytest.param("Bumps [a](b) from 0.1.0 to 0.2.0.", [update("0.1.0", "0.2.0", "minor")], True, id="0.x minor"),
        pytest.param(GROUP.format("7.1.0", "7.2.0"), [PATCH, update("7.1.0", "7.2.0", "minor", "b")], True, id="group"),
        pytest.param(
            GROUP.format("25.5.0", "26.1.0"), [PATCH, update("25.5.0", "26.1.0", "major", "b")], False, id="group with major"
        ),
        # fetch-metadata's update-type output is semver-patch here: it leaves out the unknown one.
        pytest.param(GROUP.format("x", "y"), [PATCH, update("", "2.0", "", "b")], False, id="group with unknown"),
        pytest.param(
            GROUP.format("0.63b1", "0.65b0"), [PATCH, update("0.63b1", "0.65b0", "minor", "b")], False, id="pre-release"
        ),
        pytest.param(
            "Update black requirement from >=23.3.0 to >=26.3.1", [update("23.3.0", "26.3.1", "major")], False, id="range, major"
        ),
        pytest.param(
            "Update pydantic requirement from >=2.11.9 to >=2.13.0", [update("2.11.9", "2.13.0", "minor")], True, id="range, minor"
        ),
        # This allows a new major version, and fetch-metadata calls it minor.
        pytest.param(
            "Update a requirement from >=2.1,<3 to >=2.1,<4", [update("2.1,<3", "2.1,<4", "minor")], False, id="range with a limit"
        ),
        pytest.param("Bumps [a](b) to 2.1.", [update("", "2.1", "minor")], False, id="indirect, old version unknown"),
        pytest.param("Bumps [a](b) from 4a8f to 4bc1.", [update("4a8f", "4bc1", "minor")], False, id="commit hash"),
        # fetch-metadata falls back to the title, which people can edit.
        pytest.param("Updates a.", [update("3.0", "3.1", "minor")], False, id="versions only in the title"),
        pytest.param(GITPYTHON, [], False, id="no updates"),
        pytest.param(GITPYTHON, None, False, id="fetch-metadata failed"),
    ],
)
def test_which_updates_turn_auto_merge_on(run_job, message: str, updates: list | None, enabled: bool):
    calls = run_job("dependabot", dependabot_answers(message), "" if updates is None else json.dumps(updates))
    assert calls == ([ENABLE] if enabled else [])


@pytest.mark.parametrize(
    "commits",
    [
        pytest.param([commit(DEPENDABOT, "old"), commit("someone")], id="person pushed"),
        pytest.param([commit("someone")], id="person replaced the commit"),
        pytest.param([commit(DEPENDABOT, committer="someone")], id="person's signed commit with Dependabot as author"),
        pytest.param([commit(DEPENDABOT, verified=False)], id="not verified"),
        pytest.param([commit(DEPENDABOT, "old"), commit(DEPENDABOT)], id="two commits, of which fetch-metadata reads one"),
        pytest.param([commit(DEPENDABOT, "newer")], id="pushed to since the event"),
    ],
)
def test_other_commits_turn_auto_merge_off(run_job, commits: list):
    for item in commits:
        item["commit"]["message"] = GITPYTHON
    answers = dependabot_answers(commits=commits, enabled_by="github-actions[bot]")
    assert run_job("dependabot", answers, json.dumps(SAFE)) == [DISABLE]


def test_change_to_a_major_update_turns_auto_merge_off(run_job):
    answers = dependabot_answers("Bumps [a](b) from 4 to 5.", enabled_by="github-actions[bot]")
    assert run_job("dependabot", answers, json.dumps([update("4", "5", "major")])) == [DISABLE]


def test_failure_to_read_the_commits_turns_auto_merge_off(run_job):
    answers = dependabot_answers(GITPYTHON, enabled_by="github-actions[bot]")
    del answers["repos/o/r/pulls/7/commits"]
    assert run_job("dependabot", answers, json.dumps(SAFE)) == [DISABLE]


def test_auto_merge_that_a_person_turned_on_is_left_alone(run_job):
    answers = dependabot_answers("Bumps [a](b) from 4 to 5.", enabled_by="someone")
    assert run_job("dependabot", answers, json.dumps([update("4", "5", "major")])) == []


@pytest.mark.parametrize("rules", [[], [{"type": "deletion"}]])
def test_nothing_is_merged_where_the_tests_are_not_required(run_job, rules: list):
    # Without a required check, `gh pr merge --auto` merges at once.
    assert run_job("dependabot", dependabot_answers(GITPYTHON, rules=rules), json.dumps(SAFE)) == []


def pre_commit_answers(author: str = PRE_COMMIT_CI, commits: list | None = None, **changes) -> dict:
    pull = {
        "number": 7,
        "state": "open",
        "user": {"login": author, "type": "Bot" if author.endswith("[bot]") else "User"},
        "head": {"sha": "head", "repo": {"full_name": "o/r"}},
        **changes.get("pull", {}),
    }
    status = {"context": "pre-commit.ci - pr", "creator": {"login": PRE_COMMIT_CI}}
    states = changes.get("states", ["success", "pending"])  # Newest first.
    return {
        "repos/o/r/commits/head/pulls": [pull],
        "repos/o/r/pulls/7/commits": commits or [commit(PRE_COMMIT_CI)],
        "repos/o/r/commits/head/statuses": [{**status, "state": state, **changes.get("status", {})} for state in states],
        "repos/o/r/commits/head/check-runs": {"check_runs": [{"conclusion": c} for c in changes.get("tests", ["success"])]},
    }


@pytest.mark.parametrize(
    ["answers", "merged"],
    [
        pytest.param(pre_commit_answers(), True, id="both passed"),
        pytest.param(pre_commit_answers(states=["failure", "pending"]), False, id="own check failed"),
        pytest.param(pre_commit_answers(states=["error"]), False, id="own check had an error"),
        pytest.param(pre_commit_answers(states=["pending", "success"]), False, id="own check runs again"),
        pytest.param(pre_commit_answers(states=[]), False, id="own check has not reported"),
        pytest.param(pre_commit_answers(status={"creator": {"login": "someone"}}), False, id="status set by a person"),
        pytest.param(pre_commit_answers(tests=["failure"]), False, id="tests failed"),
        pytest.param(pre_commit_answers(tests=[None]), False, id="tests are running"),
        pytest.param(pre_commit_answers(tests=[]), False, id="tests have not reported"),
        pytest.param(pre_commit_answers(author="someone"), False, id="person's PR"),
        pytest.param(pre_commit_answers(pull={"state": "closed"}), False, id="closed"),
        pytest.param(pre_commit_answers(pull={"head": {"sha": "new", "repo": {"full_name": "o/r"}}}), False, id="has a newer commit"),
        pytest.param(pre_commit_answers(commits=[commit(PRE_COMMIT_CI, "old"), commit("someone")]), False, id="person pushed"),
        pytest.param(pre_commit_answers(commits=[commit("someone", "old"), commit(PRE_COMMIT_CI)]), False, id="bot pushed after a person"),
        # pre-commit.ci does not sign its fixes, so anybody could have made them.
        pytest.param(
            pre_commit_answers(commits=[commit(PRE_COMMIT_CI, "old"), commit(PRE_COMMIT_CI, committer=PRE_COMMIT_CI, verified=False)]),
            False,
            id="fixes, unsigned",
        ),
        pytest.param(pre_commit_answers(commits=[commit(PRE_COMMIT_CI, "old")]), False, id="head is not listed"),
    ],
)
def test_which_pre_commit_ci_pull_requests_are_merged(run_job, answers: dict, merged: bool):
    # Not with --auto: GitHub would not wait for pre-commit.ci after a later push.
    assert run_job("pre-commit-ci", answers) == ([MERGE] if merged else [])


def starts(event_name: str, **values) -> list[str]:
    """The jobs whose condition holds for an event."""
    values = {"github.event_name": event_name, **{f"github.event.{k.replace('__', '.')}": v for k, v in values.items()}}

    def holds(condition: str) -> bool:
        code = re.sub(r"github\.[\w.]+", lambda match: repr(values.get(match[0])), condition)
        return bool(eval(code.replace("&&", " and ").replace("||", " or ")))

    return [name for name, job in JOBS.items() if holds(job["if"])]


STATUS = {"context": "pre-commit.ci - pr", "state": "success", "sender__login": PRE_COMMIT_CI}
TESTS = {
    "workflow_run__event": "pull_request",
    "workflow_run__conclusion": "success",
    "workflow_run__head_commit__author__name": PRE_COMMIT_CI,
}


@pytest.mark.parametrize(
    ["event_name", "values", "jobs"],
    [
        ("pull_request_target", {"pull_request__user__login": DEPENDABOT, "pull_request__user__type": "Bot"}, ["dependabot"]),
        ("pull_request_target", {"pull_request__user__login": "coordt", "pull_request__user__type": "User"}, []),
        ("pull_request_target", {"pull_request__user__login": PRE_COMMIT_CI, "pull_request__user__type": "Bot"}, []),
        ("status", STATUS, ["pre-commit-ci"]),
        ("status", {**STATUS, "state": "failure"}, []),
        ("status", {**STATUS, "context": "codecov/patch"}, []),
        ("status", {**STATUS, "sender__login": "coordt"}, []),
        ("workflow_run", TESTS, ["pre-commit-ci"]),
        ("workflow_run", {**TESTS, "workflow_run__conclusion": "failure"}, []),
        ("workflow_run", {**TESTS, "workflow_run__head_commit__author__name": "Corey Oordt"}, []),
        ("push", {}, []),
    ],
)
def test_which_events_start_a_job(event_name: str, values: dict, jobs: list):
    assert starts(event_name, **values) == jobs


def test_metadata_is_read_only_for_dependabots_own_commit_and_cannot_stop_the_job():
    [step] = [step for step in JOBS["dependabot"]["steps"] if "uses" in step]
    assert re.fullmatch(r"dependabot/fetch-metadata@[0-9a-f]{40}", step["uses"])
    assert step["if"] == "steps.commit.outputs.by_dependabot == 'true'"
    assert step["continue-on-error"] is True
    # Turning auto-merge off must not depend on the steps before it.
    assert JOBS["dependabot"]["steps"][-1]["if"] == "${{ !cancelled() }}"


def test_no_code_is_checked_out_and_scripts_contain_no_expressions():
    steps = [step for job in JOBS.values() for step in job["steps"]]
    assert not any("checkout" in step.get("uses", "") for step in steps)
    assert [step["name"] for step in steps if "${{" in step.get("run", "")] == []


def test_token_is_limited():
    assert SOURCE["permissions"] == {}
    write = {"contents": "write", "pull-requests": "write"}
    assert JOBS["dependabot"]["permissions"] == write
    assert JOBS["pre-commit-ci"]["permissions"] == {**write, "checks": "read", "statuses": "read"}


def test_workflow_passes_actionlint():
    result = subprocess.run(["actionlint", "-no-color", str(WORKFLOW)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
