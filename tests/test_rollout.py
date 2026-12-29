"""
Runs the rollout script against a stub `gh` whose repositories are local Git repositories.

Run with: uv run --no-project --with pytest --with pyyaml --with project-forge==0.6.0 pytest tests/test_rollout.py
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "rollout" / "rollout.py"

# Keeps the state of the API in state.json, and logs each write. A path in `errors` fails.
STUB_GH = r"""#!{python}
import json, os, subprocess, sys
from pathlib import Path

root = Path(os.environ["STUB_ROOT"])
state = json.loads((root / "state.json").read_text())
args = sys.argv[1:]

def log(entry):
    with (root / "writes.log").open("a") as file:
        file.write(entry + "\n")

if args[:2] == ["repo", "clone"]:
    name = args[2].split("/")[1]
    sys.exit(subprocess.run(["git", "clone", "-q", *args[5:], f"file://{{root}}/{{name}}", args[3]]).returncode)
if args[:2] == ["pr", "list"]:
    if "pr list" in state["errors"]:
        sys.exit("HTTP 502")
    print(json.dumps(state["prs"]))
elif args[:2] == ["pr", "create"]:
    options = dict(zip(args[2::2], args[3::2]))
    log("pr create")
    state["prs"].append({{
        "number": 100 + len(state["prs"]), "url": "https://example.test/pr", "state": "OPEN",
        "title": options["--title"],
        "headRefName": options["--head"], "baseRefName": options["--base"], "isCrossRepository": False,
        "body": sys.stdin.read(),
    }})
    print("https://example.test/pr")
else:
    assert args[0] == "api"
    path = next(arg for arg in args if arg.startswith("repos/")).split("?")[0].split("/", 3)[3:]
    path = path[0] if path else ""
    if path in state["errors"]:
        sys.exit("HTTP 502")
    method = args[args.index("-X") + 1] if "-X" in args else "GET"
    collection, _, item = path.rpartition("/") if path.rpartition("/")[2].isdigit() else (path, "", "")
    if method == "GET":
        if path.endswith("/protection") and path not in state["api"]:
            sys.exit("gh: Branch not protected (HTTP 404)")
        answer = state["api"][collection]
        if item:
            answer = answer[int(item)]
        elif collection == "actions/policies":
            answer = {{"policies": [{{"id": i, "name": x["name"]}} for i, x in enumerate(answer)]}}
        elif collection == "rulesets":
            answer = [{{"id": i, "name": x["name"]}} for i, x in enumerate(answer)]
        print(json.dumps([answer] if "--slurp" in args else answer))
    else:
        log(f"{{method}} {{path}}".strip())
        body = json.loads(sys.stdin.read())
        if path:
            state["api"][path].append(body)
        else:
            state["api"][path].update(body)
(root / "state.json").write_text(json.dumps(state))
"""

PATTERN_TOML = """template_location = "{{ repo_name }}"
[[questions]]
name = "project_name"
type = "str"
default = ""
[[questions]]
name = "package_name"
type = "str"
default = ""
[[questions]]
name = "repo_name"
type = "str"
default = ""
[[questions]]
name = "default_branch"
type = "str"
default = "main"
[[questions]]
name = "python_versions"
type = "str"
default = "3.14"
[[questions]]
name = "container"
type = "str"
default = ""
[[questions]]
name = "vitepress_directory"
type = "str"
default = "."
"""

TEST_WORKFLOW = """name: Test
on:
  pull_request:
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        python-version: {{ python_versions.split(", ")|tojson }}
    steps:
    - uses: actions/checkout@v7

    - name: Run Tests
      run: uv run pytest

  tests-passed:
    name: Tests passed
    needs: test
    runs-on: ubuntu-latest
    steps:
    - run: "true"
"""

PATTERN = {
    "test.yaml": TEST_WORKFLOW,
    "pr-review.yaml": "name: Review\non:\n  pull_request:\njobs: {}\n",
    "publish-docs.yaml": "name: Docs\non:\n  push:\n"
    "jobs:\n  docs:\n    steps:\n    - run: uv run mkdocs build --strict\n",
}
WORKFLOWS = ".github/workflows"
CHECK = {"__typename": "CheckRun", "name": "Tests passed"}


def git(directory: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=directory, check=True, capture_output=True, text=True).stdout


class GitHub:
    """The stub's repositories and API state."""

    def __init__(self, root: Path):
        self.root = root
        (root / "bin").mkdir()
        gh = root / "bin" / "gh"
        gh.write_text(STUB_GH.format(python=sys.executable))
        gh.chmod(0o755)
        self.save(
            {
                "api": {
                    "": {"default_branch": "main", "allow_auto_merge": False},
                    "labels": [],
                    "rulesets": [],
                    "actions/policies": [],
                },
                "prs": [],
                "errors": [],
            }
        )
        for name in ("patterns", "demo"):
            (root / name).mkdir()
            git(root / name, "init", "-q", "-b", "main")
            # The script pushes to a branch that is not checked out.
        self.config()
        self.pattern(PATTERN)
        self.commit("demo", {"README.md": "Demo\n"})

    def config(self, text: str = 'package_name = "demo"\npython_versions = ["3.13", "3.14"]\n', name: str = "demo"):
        (self.root / "repos.toml").write_text(f'[{name}]\ndefault_branch = "main"\n{text}')

    def pattern(self, files: dict) -> str:
        directory = "github/{{ repo_name }}/" + WORKFLOWS
        return self.commit(
            "patterns", {"github/pattern.toml": PATTERN_TOML, **{f"{directory}/{k}": v for k, v in files.items()}}
        )

    def commit(self, repo: str, files: dict) -> str:
        """Commit files, or their removal when the content is None."""
        for name, text in files.items():
            path = self.root / repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.unlink() if text is None else path.write_text(text)
        git(self.root / repo, "add", "-A")
        git(self.root / repo, "commit", "-q", "--allow-empty", "-m", "A commit")
        return git(self.root / repo, "rev-parse", "HEAD").strip()

    def read(self, name: str, ref: str = "main") -> str:
        return git(self.root / "demo", "show", f"{ref}:{WORKFLOWS}/{name}")

    def save(self, state: dict):
        (self.root / "state.json").write_text(json.dumps(state))

    @property
    def state(self) -> dict:
        return json.loads((self.root / "state.json").read_text())

    def add_pr(self, **values):
        state = self.state
        state["prs"].append(
            {
                "number": 7,
                "url": "https://example.test/7",
                "state": "OPEN",
                "title": "Something",
                "headRefName": "something",
                "baseRefName": "main",
                "isCrossRepository": False,
                "body": "",
                "statusCheckRollup": [],
                **values,
            }
        )
        self.save(state)

    def merge(self):
        """Merge the setup pull request."""
        state = self.state
        git(self.root / "demo", "merge", "-q", "--no-ff", "--no-edit", state["prs"][-1]["headRefName"])
        state["prs"][-1]["state"] = "MERGED"
        self.save(state)

    def fail(self, path: str):
        self.save({**self.state, "errors": [path]})

    @property
    def writes(self) -> list:
        log = self.root / "writes.log"
        return log.read_text().splitlines() if log.exists() else []

    def run(self, *args: str, code: int = 0) -> str:
        env = {**os.environ, "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}", "STUB_ROOT": str(self.root)}
        command = [sys.executable, str(SCRIPT), "--config", str(self.root / "repos.toml"), *args]
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        assert result.returncode == code, result.stdout + result.stderr
        return result.stdout + result.stderr


@pytest.fixture
def github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitHub:
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Tester")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "tester@example.test")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    return GitHub(tmp_path)


def test_a_dry_run_shows_the_changes_and_makes_none(github: GitHub):
    output = github.run("demo")

    assert "allow_auto_merge" in output
    assert "review-fork-pr" in output
    assert "WEAKENS A GITHUB DEFAULT" in output
    assert f"{WORKFLOWS}/test.yaml" in output
    assert "pypi.org/manage/project/demo/settings/publishing" in output
    assert github.writes == []
    assert "rollout" not in git(github.root / "demo", "branch")


def test_applying_sets_up_the_repo_and_a_second_run_changes_nothing(github: GitHub):
    github.run("demo", "--apply")
    assert github.writes == ["PATCH", "POST labels", "POST actions/policies", "pr create"]
    assert github.state["api"][""]["allow_auto_merge"] is True
    branch = github.state["prs"][0]["headRefName"]
    assert '"3.13", "3.14"' in github.read("test.yaml", branch)

    # The setup pull request is still open: the check must not be required, and no other PR opened.
    output = github.run("demo", "--apply")
    assert "not required yet" in output
    assert len(github.writes) == 4

    github.merge()
    github.run("demo", "--apply")
    assert github.writes[4:] == ["POST rulesets"]
    [ruleset] = github.state["api"]["rulesets"]
    assert [actor["actor_id"] for actor in ruleset["bypass_actors"]] == [6383024]

    assert "Nothing to change" in github.run("demo", "--apply")
    assert len(github.writes) == 5


def test_reviews_only_adds_only_the_review_workflow(github: GitHub):
    github.config("reviews_only = true\n")
    output = github.run("demo", "--apply")

    assert github.writes == ["POST labels", "POST actions/policies", "pr create"]
    branch = github.state["prs"][0]["headRefName"]
    changed = git(github.root / "demo", "diff", "--name-only", "main", branch).split()
    assert changed == [f"{WORKFLOWS}/pr-review.yaml"]
    assert "pypi.org" not in output

    github.merge()
    assert "Nothing to change" in github.run("demo", "--apply")


def test_the_first_setup_pr_names_each_replaced_file_and_what_it_loses(github: GitHub):
    local = TEST_WORKFLOW.replace("@v7", "@v6").replace(
        "    - name: Run", "    - uses: codecov/codecov-action@v5\n    - name: Run"
    )
    github.commit("demo", {f"{WORKFLOWS}/test.yaml": local, f"{WORKFLOWS}/own.yaml": "name: Own\n"})
    github.run("demo", "--apply")

    body = github.state["prs"][0]["body"]
    assert "codecov/codecov-action@v5" in body
    assert "losing 2 lines and gaining 1" in body  # The other line is the matrix.
    assert "actions/checkout@v6" not in body  # An older version of the same action is not a local change.
    assert github.read("own.yaml", github.state["prs"][0]["headRefName"]) == "name: Own\n"


def test_a_skipped_file_stays_as_it_is_or_absent(github: GitHub):
    github.config('package_name = "demo"\npython_versions = ["3.14"]\nskip = [".github/workflows/publish-docs*"]\n')
    assert "publish-docs" not in github.run("demo", "--diff")


def test_a_repo_keeps_its_own_docs_builder(github: GitHub):
    github.config('package_name = "demo"\npython_versions = ["3.14"]\ndocs_build = "zensical build"\n')
    output = github.run("demo", "--diff")
    assert "uv run zensical build\n" in output
    assert "mkdocs" not in output


def setup_and_customise(github: GitHub, customise) -> str:
    """Merge the setup pull request, then change test.yaml by hand."""
    github.run("demo", "--apply")
    github.merge()
    text = customise(github.read("test.yaml"))
    github.commit("demo", {f"{WORKFLOWS}/test.yaml": text})
    github.run("demo", "--apply")  # Requires the check.
    assert github.writes.count("pr create") == 1
    return text


def test_customisations_after_the_merge_are_not_reverted(github: GitHub):
    setup_and_customise(github, lambda text: text.replace("uv run pytest", "uv run pytest --slow"))
    github.commit("demo", {f"{WORKFLOWS}/publish-docs.yaml": None})
    assert "Nothing to change" in github.run("demo", "--apply")


def test_a_pattern_update_merges_into_a_customised_file(github: GitHub):
    setup_and_customise(github, lambda text: text.replace("uv run pytest", "uv run pytest --slow"))
    github.pattern({"test.yaml": TEST_WORKFLOW.replace("checkout@v7", "checkout@v8")})
    github.run("demo", "--apply")

    merged = github.read("test.yaml", github.state["prs"][-1]["headRefName"])
    assert "checkout@v8" in merged
    assert "pytest --slow" in merged
    assert "test.yaml" in github.state["prs"][-1]["body"]


def test_a_conflicting_pattern_update_leaves_the_file_and_says_so(github: GitHub):
    customised = setup_and_customise(github, lambda text: text.replace("uv run pytest", "tox"))
    github.pattern(
        {
            "test.yaml": TEST_WORKFLOW.replace("uv run pytest", "uv run pytest -v"),
            "pr-review.yaml": PATTERN["pr-review.yaml"].replace("Review", "Reviews"),
        }
    )
    github.run("demo", "--apply")

    pr = github.state["prs"][-1]
    assert github.read("test.yaml", pr["headRefName"]) == customised
    assert "uv run pytest -v" in pr["body"]
    assert "Reviews" in github.read("pr-review.yaml", pr["headRefName"])


def test_a_file_that_left_the_pattern_is_deleted_unless_changed_by_hand(github: GitHub):
    github.run("demo", "--apply")
    github.merge()
    own = github.read("publish-docs.yaml") + "# Mine\n"
    github.commit("demo", {f"{WORKFLOWS}/publish-docs.yaml": own})
    github.pattern({"test.yaml": None, "publish-docs.yaml": None})
    output = github.run("demo", "--apply")

    pr = github.state["prs"][-1]
    assert f"{WORKFLOWS}/publish-docs.yaml: no longer in the pattern, but changed by hand" in output
    assert f"{WORKFLOWS}/test.yaml: delete" in pr["body"]
    files = git(github.root / "demo", "ls-tree", "-r", "--name-only", pr["headRefName"]).split()
    assert f"{WORKFLOWS}/test.yaml" not in files
    assert github.read("publish-docs.yaml", pr["headRefName"]) == own


def test_a_repo_takes_one_docs_builder(github: GitHub):
    github.pattern({"docs.yaml": "name: VitePress in {{ vitepress_directory }}\n"})
    output = github.run("demo", "--diff")
    assert "publish-docs.yaml" in output and "VitePress" not in output

    github.config('package_name = "demo"\npython_versions = ["3.14"]\nvitepress = "site"\n')
    output = github.run("demo", "--diff")
    assert "publish-docs.yaml" not in output and "VitePress in site" in output


def test_a_container_is_published_only_where_asked(github: GitHub):
    github.pattern({"build-python.yaml": "name: Build\njobs:\n  build: {}\n{% if container %}  container: {}\n{% endif %}"})
    assert "container: {}" not in github.run("demo", "--diff")
    github.config('package_name = "demo"\npython_versions = ["3.14"]\ncontainer = true\n')
    assert "container: {}" in github.run("demo", "--diff")


def test_changed_answers_update_the_files(github: GitHub):
    setup_and_customise(github, lambda text: text)
    github.config('package_name = "demo"\npython_versions = ["3.14"]\n')
    github.run("demo", "--apply")
    assert 'python-version: ["3.14"]' in github.read("test.yaml", github.state["prs"][-1]["headRefName"])


def test_a_repo_set_up_by_hand_starts_from_the_applied_revision(github: GitHub):
    sha = git(github.root / "patterns", "rev-parse", "HEAD").strip()
    github.config(f'package_name = "demo"\npython_versions = ["3.14"]\napplied = "{sha}"\n')
    github.commit("demo", {f"{WORKFLOWS}/test.yaml": "name: Very different\n"})
    github.run("demo", "--apply")
    assert "pr create" not in github.writes


def test_the_check_waits_for_open_prs_that_lack_it(github: GitHub):
    github.run("demo", "--apply")
    github.merge()
    github.add_pr(number=8, title="Has it", statusCheckRollup=[CHECK])
    github.add_pr(number=9, title="Lacks it")
    github.add_pr(number=10, title="Other branch", baseRefName="dev")

    output = github.run("demo", "--apply")
    assert "POST rulesets" not in github.writes
    assert "#9" in output
    assert "#8" not in output and "#10" not in output


@pytest.mark.parametrize(
    "workflow",
    [
        "jobs: [",
        "- a list",
        "jobs: {test: null, other: text}\n",
        "on: {pull_request: {paths: [x]}}\njobs: {a: {name: Tests passed}}\n",
        "on: push\njobs: {a: {name: Tests passed}}\n",
    ],
)
def test_a_malformed_or_filtered_test_workflow_is_not_required(github: GitHub, workflow: str):
    github.run("demo", "--apply")
    github.merge()
    github.commit("demo", {f"{WORKFLOWS}/test.yaml": workflow})
    assert "not required yet" in github.run("demo", "--apply")
    assert "POST rulesets" not in github.writes


@pytest.mark.parametrize("path", ["", "labels", "rulesets", "actions/policies", "pr list", "branches/main/protection"])
def test_an_api_failure_is_not_read_as_not_set(github: GitHub, path: str):
    github.fail(path)
    assert "HTTP 502" in github.run("demo", "--apply", code=1)
    assert github.writes == []


def test_a_changed_ruleset_or_policy_is_reported_and_left_alone(github: GitHub):
    state = github.state
    state["api"]["rulesets"] = [{"name": "Require tests", "enforcement": "disabled"}]
    state["api"]["actions/policies"] = [{"name": "Fork PR reviews", "enforcement": "disabled"}]
    github.save(state)
    output = github.run("demo", "--apply")
    assert output.count("differs from") == 2
    assert "POST rulesets" not in github.writes and "POST actions/policies" not in github.writes


@pytest.mark.parametrize(
    "protection, reported",
    [
        ({}, False),
        ({"required_pull_request_reviews": {}}, True),
        ({"required_pull_request_reviews": {"bypass_pull_request_allowances": {"apps": [{"id": 1}]}}}, True),
        ({"required_pull_request_reviews": {"bypass_pull_request_allowances": {"apps": [{"id": 6383024}]}}}, False),
    ],
)
def test_classic_protection_that_stops_the_release_app_is_reported(github: GitHub, protection: dict, reported: bool):
    state = github.state
    state["api"]["branches/main/protection"] = protection
    github.save(state)
    output = github.run("demo", "--apply")
    assert ("callowayproject-release" in output) is reported
    assert not any("protection" in write for write in github.writes)


@pytest.mark.parametrize(
    "marker", ["", "<!-- rollout {broken -->", '<!-- rollout {"pattern": 3} -->', "<!-- rollout [] -->"]
)
def test_a_merged_setup_pr_with_a_lost_marker_is_an_error(github: GitHub, marker: str):
    github.add_pr(state="MERGED", headRefName="rollout/github-1", body=marker)
    assert "applied" in github.run("demo", "--apply", code=1)
    assert "pr create" not in github.writes


@pytest.mark.parametrize(
    "config",
    [
        "[demo",
        "demo = 3",
        "[demo]\n",
        '[demo]\ndefault_branch = "main"\npackage_name = "demo"\npython_versions = [3.10]\n',
        '[demo]\ndefault_branch = "main"\nreviews_only = "yes"\n',
        '[demo]\ndefault_branch = "main"\nreviews_only = true\nunknown = 1\n',
    ],
)
def test_a_malformed_list_is_explained(github: GitHub, config: str):
    (github.root / "repos.toml").write_text(config)
    output = github.run("demo", code=2)
    assert "repos.toml" in output
    assert "Traceback" not in output


def test_a_wrong_default_branch_is_an_error(github: GitHub):
    state = github.state
    state["api"][""]["default_branch"] = "trunk"
    github.save(state)
    assert "trunk" in github.run("demo", "--apply", code=1)
    assert github.writes == []


def test_all_continues_after_a_failure_and_an_unknown_repo_is_refused(github: GitHub):
    text = (github.root / "repos.toml").read_text()
    (github.root / "repos.toml").write_text(text.replace("[demo]", "[missing]") + text)
    output = github.run("--all", code=1)
    assert "missing: failed" in output
    assert "review-fork-pr" in output
    github.run("nonsense", code=2)


def test_the_real_list_is_valid_and_complete():
    result = subprocess.run([sys.executable, str(SCRIPT), "--list"], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert len(result.stdout.splitlines()) == 16
