"""
Checks of the shared release workflows, and of their shell steps against stub commands.

Run with: uv run --no-project --with pytest --with pyyaml --with actionlint-py pytest tests
"""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).parent.parent / ".github" / "workflows"

# Bumps from 1.0.0 to 1.1.0, and logs the commands that change something.
STUBS = r"""
git() { if [ "$1" = describe ]; then echo "1.0.0-3-gabc"; else echo "git $*" >> "$LOG"; fi; }
bump-my-version() {
  case "$*" in
    "show current_version") if grep -q "^bump " "$LOG"; then echo 1.1.0; else echo 1.0.0; fi;;
    "show --increment minor new_version") echo 1.1.0;;
    "bump --dry-run"*) [ -z "$BROKEN" ];;
    bump*) echo "$*" >> "$LOG"; [ -z "$BROKEN" ];;
    *) echo "Unexpected call: $*" >&2; exit 1;;
  esac
}
"""


def load(name: str) -> dict:
    """Load a workflow. BaseLoader keeps every scalar a string, so `on` is not read as a boolean."""
    return yaml.load((WORKFLOWS / name).read_text(), Loader=yaml.BaseLoader)


def run_step(tmp_path: Path, workflow: str, job: str, step_id: str, code: int = 0, **env: str) -> tuple[list, dict]:
    """Run a step with stubs. Return the commands that change something, and the step's outputs."""
    [step] = [step for step in load(workflow)["jobs"][job]["steps"] if step.get("id") == step_id]
    log, output = tmp_path / "log", tmp_path / "output"
    log.touch()
    output.touch()
    # GitHub runs `shell: bash` with these options.
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", STUBS + step["run"]],
        env={**os.environ, "LOG": str(log), "GITHUB_OUTPUT": str(output), **env},
        capture_output=True,
        text=True,
    )
    assert result.returncode == code, result.stdout + result.stderr
    return log.read_text().splitlines(), dict(line.split("=", 1) for line in output.read_text().splitlines())


def test_every_workflow_passes_actionlint():
    files = sorted(str(path) for path in WORKFLOWS.iterdir())
    # ponytail: actionlint 1.7.12 does not know `queue` yet. Remove the exception when it does.
    ignore = ["-ignore", 'unexpected key "queue" for "concurrency" section']
    result = subprocess.run(["actionlint", "-no-color", *ignore, *files], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("path", sorted(WORKFLOWS.iterdir()), ids=lambda path: path.name)
def test_every_workflow_is_only_callable_and_grants_nothing_by_default(path: Path):
    workflow = load(path.name)
    assert list(workflow["on"]) == ["workflow_call"]
    assert workflow["permissions"] == {}


def test_a_release_pushes_the_bump_and_names_the_new_tag(tmp_path: Path):
    calls, outputs = run_step(tmp_path, "bump-version.yaml", "bump-version", "bump-version", RELEASE_KIND="minor")
    assert calls == ["bump --allow-dirty --verbose minor", "git push", "git push --tags"]
    assert outputs == {"tag_name": "1.1.0", "build_package": "true"}


@pytest.mark.parametrize("kind", ["no-release", ""])
def test_no_release_pushes_nothing(tmp_path: Path, kind: str):
    calls, outputs = run_step(tmp_path, "bump-version.yaml", "bump-version", "bump-version", RELEASE_KIND=kind)
    assert calls == []
    assert outputs == {"build_package": "false"}


def test_a_failed_bump_pushes_nothing(tmp_path: Path):
    calls, outputs = run_step(
        tmp_path, "bump-version.yaml", "bump-version", "bump-version", code=1, RELEASE_KIND="minor", BROKEN="1"
    )
    assert "git push" not in calls
    assert outputs == {}


@pytest.mark.parametrize(["kind", "new"], [("minor", "1.1.0"), ("no-release", "1.0.0")])
def test_the_preview_shows_the_versions_and_changes_nothing(tmp_path: Path, kind: str, new: str):
    calls, outputs = run_step(tmp_path, "bump-version-preview.yaml", "preview-version", "preview", RELEASE_KIND=kind)
    assert calls == []
    assert outputs == {"current": "1.0.0", "new": new}


def test_a_preview_of_a_bump_that_would_fail_fails(tmp_path: Path):
    run_step(
        tmp_path, "bump-version-preview.yaml", "preview-version", "preview", code=1, RELEASE_KIND="minor", BROKEN="1"
    )


def test_the_bump_pushes_with_the_app_token():
    job = load("bump-version.yaml")["jobs"]["bump-version"]
    uses = [step.get("uses", "").split("@")[0] for step in job["steps"]]
    token = job["steps"][uses.index("actions/create-github-app-token")]
    checkout = job["steps"][uses.index("actions/checkout")]
    # git push uses the credentials that checkout saves, for commits and tags alike.
    assert checkout["with"]["token"] == f"${{{{ steps.{token['id']}.outputs.token }}}}"
    # The default token must not be able to push.
    assert job["permissions"] == {"contents": "read"}
    # The App pushes the bump, and unlike GITHUB_TOKEN its pushes start workflows.
    assert job["if"] == "github.event.sender.type != 'Bot'"


def test_a_release_starts_the_build_as_its_own_run_of_the_new_tag():
    [step] = load("bump-version.yaml")["jobs"]["start-build"]["steps"]
    # `gh` replaced by `echo` shows the command that would run.
    script = 'gh() { echo "$@"; }\n' + step["run"]
    result = subprocess.run(["bash", "-e", "-c", script], env={"TAG": "1.2.3"}, capture_output=True, text=True)
    assert result.stdout.split() == ["workflow", "run", "build-python.yaml", "--ref", "1.2.3", "-f", "ref=1.2.3"]


@pytest.mark.parametrize("name", ["release-github", "release-container"])
def test_release_jobs_check_out_the_requested_ref(name: str):
    steps = load(f"{name}.yaml")["jobs"][name]["steps"]
    [checkout] = [step for step in steps if step.get("uses", "").startswith("actions/checkout@")]
    assert checkout["with"]["ref"] == "${{ inputs.ref }}"
