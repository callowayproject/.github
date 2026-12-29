#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["project-forge==0.6.0", "pyyaml"]
# ///
"""
Set up repositories with the shared GitHub workflows. See the README.

The setup pull request records the pattern revision and the answers it used, in a comment in its
description. A later run renders that revision again as the common ancestor of the repository's files
and the current pattern. So changes made by hand are told apart from pattern updates, and are kept.
"""

import argparse
import difflib
import json
import re
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable
from datetime import UTC, datetime
from fnmatch import fnmatch
from pathlib import Path

import yaml

OWNER = "callowayproject"
BRANCH_PREFIX = "rollout/github-"
REVIEW_WORKFLOW = ".github/workflows/pr-review.yaml"
TEST_WORKFLOW = ".github/workflows/test.yaml"
BUILD_WORKFLOW = ".github/workflows/build-python.yaml"
REQUIRED_CHECK = "Tests passed"
# The release App, which pushes version bumps.
RELEASE_APP_ID = 6383024
RELEASE_APP_SLUG = "callowayproject-release"
MKDOCS_WORKFLOWS = ".github/workflows/publish-docs*"
VITEPRESS_WORKFLOW = ".github/workflows/docs.yaml"
PATTERN_DOCS_BUILD = "mkdocs build --strict"

LABEL = {
    "name": "review-fork-pr",
    "color": "5319e7",
    "description": "Request one automated review of a fork's pull request",
}
# GitHub blocks pull_request_target in public repositories by default.
POLICY = {
    "name": "Fork PR reviews",
    "enforcement": "active",
    "conditions": {"workflow_path": {"include": [REVIEW_WORKFLOW], "exclude": []}},
    "rules": [
        {
            "type": "restrict_action_events",
            "parameters": {"allowed_events": ["pull_request", "pull_request_target"]},
        }
    ],
}
RULESET = {
    "name": "Require tests",
    "target": "branch",
    "enforcement": "active",
    "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
    "bypass_actors": [{"actor_id": RELEASE_APP_ID, "actor_type": "Integration", "bypass_mode": "always"}],
    "rules": [
        {
            "type": "required_status_checks",
            "parameters": {
                "strict_required_status_checks_policy": False,
                "do_not_enforce_on_create": False,
                # 15368 is GitHub Actions.
                "required_status_checks": [{"context": REQUIRED_CHECK, "integration_id": 15368}],
            },
        }
    ],
}


class RolloutError(Exception):
    """Something the user has to look at."""


def run(*command: str, cwd: Path | None = None, stdin: str | None = None) -> str:
    """Run a command and return its output. Any failure is an error."""
    result = subprocess.run(command, cwd=cwd, input=stdin, capture_output=True, text=True)
    if result.returncode:
        raise RolloutError(f"`{' '.join(command[:4])}` failed: {(result.stderr or result.stdout).strip()}")
    return result.stdout


def api_pages(path: str) -> list:
    """Get every page of a list."""
    return json.loads(run("gh", "api", "--paginate", "--slurp", f"{path}?per_page=100"))


def api_write(method: str, path: str, body: dict) -> None:
    run("gh", "api", "-X", method, path, "--input", "-", stdin=json.dumps(body))


# The list of repositories


def check_answers(name: str, answers: object) -> dict:
    """Return the answers for one repository, or explain what is wrong with them."""

    def is_strings(value: object) -> bool:
        return isinstance(value, list) and all(isinstance(item, str) and item for item in value)

    if not isinstance(answers, dict):
        raise RolloutError(f"[{name}] must be a table")
    checks = {
        "default_branch": (lambda v: v in ("main", "master"), '"main" or "master"'),
        "package_name": (lambda v: isinstance(v, str) and bool(v), "a string"),
        "python_versions": (lambda v: is_strings(v) and bool(v), 'a list of strings, such as ["3.13", "3.14"]'),
        "reviews_only": (lambda v: isinstance(v, bool), "true or false"),
        "container": (lambda v: isinstance(v, bool), "true or false"),
        "skip": (is_strings, "a list of strings"),
        "docs_build": (lambda v: isinstance(v, str) and bool(v), "a string"),
        "vitepress": (lambda v: isinstance(v, str) and bool(v), 'a directory, such as "."'),
        "applied": (lambda v: isinstance(v, str) and bool(re.fullmatch("[0-9a-f]{40}", v)), "a full commit hash"),
    }
    if unknown := answers.keys() - checks.keys():
        raise RolloutError(f"[{name}] has unknown keys: {', '.join(sorted(unknown))}")
    required = (
        ["default_branch"] if answers.get("reviews_only") else ["default_branch", "package_name", "python_versions"]
    )
    for key in required:
        if key not in answers:
            raise RolloutError(f"[{name}] needs {key}")
    if "vitepress" in answers and "docs_build" in answers:
        raise RolloutError(f"[{name}] docs_build is for the MkDocs workflows, which vitepress replaces")
    for key, value in answers.items():
        is_valid, expected = checks[key]
        if not is_valid(value):
            raise RolloutError(f"[{name}] {key} must be {expected}")
    return answers


def load_repos(path: Path) -> dict[str, dict]:
    try:
        return {name: check_answers(name, answers) for name, answers in tomllib.loads(path.read_text()).items()}
    except (OSError, ValueError, RolloutError) as error:
        raise RolloutError(f"{path}: {error}") from error


# The pattern


class Pattern:
    """Renders the `github` pattern at any revision."""

    def __init__(self, directory: Path):
        self.directory = directory
        run("gh", "repo", "clone", f"{OWNER}/patterns", str(directory / "patterns"))
        self.revision = run("git", "log", "-1", "--format=%H", "--", "github", cwd=directory / "patterns").strip()

    def checkout(self, revision: str) -> Path:
        path = self.directory / revision
        if not path.exists():
            run("git", "worktree", "add", "--detach", str(path), revision, cwd=self.directory / "patterns")
        return path

    def render(self, name: str, answers: dict, revision: str) -> dict[str, str]:
        """Return the text of each file that this repository takes from the pattern, by path."""
        values = {
            "project_name": name,
            "repo_name": name,
            "package_name": answers.get("package_name", name),
            "default_branch": answers["default_branch"],
            "python_versions": ", ".join(answers.get("python_versions", [])),
        }
        if answers.get("container"):
            values["container"] = "yes"
        if vitepress := answers.get("vitepress"):
            values["vitepress_directory"] = vitepress
        output = Path(tempfile.mkdtemp(dir=self.directory))
        data = [arg for key, value in values.items() for arg in ("-d", key, value)]
        composition = self.checkout(revision) / "github" / "pattern.toml"
        run("project-forge", "build", str(composition), "--use-defaults", "-o", str(output), *data)

        root = output / name
        files = {str(p.relative_to(root)): tidy(p.read_text()) for p in sorted(root.rglob("*")) if p.is_file()}
        if REVIEW_WORKFLOW not in files:
            raise RolloutError(f"the pattern at {revision[:7]} has no {REVIEW_WORKFLOW}")
        if answers.get("reviews_only"):
            return {REVIEW_WORKFLOW: files[REVIEW_WORKFLOW]}

        # The pattern has both docs builders, and a repository takes one.
        other_docs = MKDOCS_WORKFLOWS if answers.get("vitepress") else VITEPRESS_WORKFLOW
        files = {path: text for path, text in files.items() if not fnmatch(path, other_docs)}

        if docs_build := answers.get("docs_build"):
            if not any(PATTERN_DOCS_BUILD in text for text in files.values()):
                raise RolloutError(f"docs_build is set, but the pattern no longer runs `{PATTERN_DOCS_BUILD}`")
            files = {path: text.replace(PATTERN_DOCS_BUILD, docs_build) for path, text in files.items()}
        return {path: text for path, text in files.items() if not is_skipped(path, answers)}


def is_skipped(path: str, answers: dict) -> bool:
    return any(fnmatch(path, glob) for glob in answers.get("skip", []))


def tidy(text: str) -> str:
    """Drop trailing whitespace, which the pattern has and pre-commit hooks remove."""
    return "\n".join(line.rstrip() for line in text.rstrip().splitlines()) + "\n"


def lost_lines(old: str, new: str) -> list[str]:
    """Return the lines that a replacement removes, except for older versions of the same actions."""

    def comparable(text: str) -> list[str]:
        return [re.sub(r"(\buses: [^@\s]+)@\S+", r"\1", line) for line in text.splitlines()]

    old_lines, matcher = old.splitlines(), difflib.SequenceMatcher(None, comparable(old), comparable(new), False)
    changed = (old_lines[i1:i2] for tag, i1, i2, _, _ in matcher.get_opcodes() if tag != "equal")
    return [line for lines in changed for line in lines if line.strip()]


def diff(old: str, new: str, path: str) -> str:
    lines = difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{path}", f"b/{path}")
    return "".join(lines)


def merge(current: str, base: str, new: str) -> str | None:
    """Apply the change from base to new to the current text. Return None if they conflict."""
    with tempfile.TemporaryDirectory() as directory:
        paths = []
        for name, text in (("current", current), ("base", base), ("new", new)):
            paths.append(Path(directory, name))
            paths[-1].write_text(text)
        result = subprocess.run(["git", "merge-file", "-p", *map(str, paths)], capture_output=True, text=True)
    if result.returncode < 0 or result.returncode > 127:
        raise RolloutError(f"`git merge-file` failed: {result.stderr.strip()}")
    if result.returncode:
        return None
    try:
        yaml.safe_load(result.stdout)
    except yaml.YAMLError:
        return None
    return result.stdout


class Files:
    """What the pattern changes in a repository's files."""

    def __init__(self, checkout: Path, base: dict[str, str], new: dict[str, str], answers: dict):
        self.write: dict[str, str | None] = {}  # None deletes the file.
        self.diffs: list[str] = []
        self.summary: list[str] = []
        self.details: list[str] = []  # Of what the repository loses, or does not get.
        self.conflicts: list[str] = []

        for path, text in new.items():
            file = checkout / path
            current = tidy(file.read_text()) if file.exists() else None
            if current == text or (path in base and base[path] == text):
                continue
            if path not in base:
                if current is None:
                    self._write(path, "", text, "add")
                    continue
                lost, gained = lost_lines(current, text), lost_lines(text, current)
                action = f"replace, losing {len(lost)} lines and gaining {len(gained)}"
                self._write(path, current, text, action if lost or gained else "update the versions of actions")
                if lost:
                    self._detail(f"{path}: replaced. These lines go away", "\n".join(f"-{line}" for line in lost))
            elif current == base[path]:
                self._write(path, current, text, "update")
            else:
                merged = None if current is None else merge(current, base[path], text)
                if merged is None:
                    state = "deleted here" if current is None else "changed by hand in the same place"
                    self.conflicts.append(f"{path}: {state}, so this pattern update was left out")
                    self._detail(self.conflicts[-1], diff(base[path], text, path))
                elif merged != current:
                    self._write(path, current, merged, "update, keeping the changes made by hand")

        for path in sorted(base.keys() - new.keys()):
            if not (checkout / path).exists() or is_skipped(path, answers):
                continue
            if tidy((checkout / path).read_text()) == base[path]:
                self._write(path, base[path], None, "delete, because the pattern no longer has it")
            else:
                self.conflicts.append(
                    f"{path}: no longer in the pattern, but changed by hand. Delete it if nothing uses it"
                )
                self.details.append(f"- {self.conflicts[-1]}")

    def _write(self, path: str, old: str, new: str | None, action: str) -> None:
        self.write[path] = new
        self.diffs.append(diff(old, new or "", path))
        self.summary.append(f"{path}: {action}")

    def _detail(self, title: str, text: str) -> None:
        self.details.append(f"<details><summary>{title}</summary>\n\n````diff\n{text.rstrip()}\n````\n\n</details>")


# A repository


def differs(wanted: object, actual: object) -> bool:
    """Tell whether a setting differs from what we want. The API adds keys of its own."""
    if isinstance(wanted, dict):
        return not isinstance(actual, dict) or any(differs(v, actual.get(k)) for k, v in wanted.items())
    if isinstance(wanted, list):
        return (
            not isinstance(actual, list)
            or len(wanted) != len(actual)
            or any(differs(*pair) for pair in zip(wanted, actual, strict=True))
        )
    return wanted != actual


def find_by_name(api: str, collection: str, wanted: dict) -> bool | None:
    """Return whether the named ruleset or policy is as we want it, or None if there is none."""
    pages = api_pages(f"{api}/{collection}")
    items = [item for page in pages for item in (page["policies"] if isinstance(page, dict) else page)]
    for item in items:
        if item["name"] == wanted["name"]:
            return not differs(wanted, json.loads(run("gh", "api", f"{api}/{collection}/{item['id']}")))
    return None


def reports_required_check(workflow: Path) -> bool:
    """Tell whether a test workflow reports the required check on every pull request."""
    try:
        # BaseLoader keeps every scalar a string, so `on` is not read as a boolean.
        content = yaml.load(workflow.read_text(), Loader=yaml.BaseLoader)
    except (OSError, ValueError, yaml.YAMLError):
        return False
    if not isinstance(content, dict) or not isinstance(content.get("jobs"), dict):
        return False
    triggers = content.get("on")
    if isinstance(triggers, dict):
        # A filter would leave some pull requests without the check.
        runs_on_all = "pull_request" in triggers and not triggers["pull_request"]
    else:
        runs_on_all = triggers == "pull_request" or (isinstance(triggers, list) and "pull_request" in triggers)
    names = [job.get("name") for job in content["jobs"].values() if isinstance(job, dict)]
    return runs_on_all and REQUIRED_CHECK in names


def read_marker(name: str, pr: dict) -> tuple[str, dict]:
    """Return the pattern revision and the answers that a merged setup pull request applied."""
    match = re.search(r"<!-- rollout (.*?) -->", pr["body"] or "")
    try:
        marker = json.loads(match[1]) if match else None
        if not isinstance(marker, dict) or not re.fullmatch("[0-9a-f]{40}", marker["pattern"]):
            raise ValueError("no pattern revision")
        return marker["pattern"], check_answers(name, marker["answers"])
    except (KeyError, TypeError, ValueError, RolloutError) as error:
        raise RolloutError(
            f"cannot tell what was applied: the `rollout` comment in the description of {pr['url']} is damaged. "
            "Restore it from the description's edit history"
        ) from error


class Plan:
    """Compares a repository with its answers. Reads everything first, so a failure changes nothing."""

    def __init__(self, name: str, answers: dict, pattern: Pattern, directory: Path):
        self.name, self.answers, self.pattern = name, answers, pattern
        self.repo, self.api = f"{OWNER}/{name}", f"repos/{OWNER}/{name}"
        self.checkout = directory / name
        self.steps: list[tuple[str, Callable[[], None]]] = []
        self.notes: list[str] = []
        self.diffs: list[str] = []
        self.full = not answers.get("reviews_only")

        settings = json.loads(run("gh", "api", self.api))
        if settings["default_branch"] != answers["default_branch"]:
            raise RolloutError(f"the default branch is {settings['default_branch']}, not {answers['default_branch']}")
        run("gh", "repo", "clone", self.repo, str(self.checkout), "--", "--depth", "1")

        if self.full and not settings["allow_auto_merge"]:
            self._api_step("setting allow_auto_merge: false -> true", "PATCH", "", {"allow_auto_merge": True})
        if LABEL["name"] not in [label["name"] for page in api_pages(f"{self.api}/labels") for label in page]:
            self._api_step(f"label {LABEL['name']}: create", "POST", "/labels", LABEL)
        self._plan_policy()
        self._plan_files()
        if self.full:
            self._plan_ruleset()
            self._note_protection()

    def _api_step(self, description: str, method: str, path: str, body: dict) -> None:
        self.steps.append((description, lambda: api_write(method, self.api + path, body)))

    def _plan_policy(self) -> None:
        matches = find_by_name(self.api, "actions/policies", POLICY)
        if matches is None:
            description = (
                f'Actions policy "{POLICY["name"]}": create. WEAKENS A GITHUB DEFAULT: allows pull_request_target, '
                f"which runs with secrets on forks' pull requests, in {REVIEW_WORKFLOW} only"
            )
            self._api_step(description, "POST", "/actions/policies", POLICY)
        elif not matches:
            self.notes.append(f'Actions policy "{POLICY["name"]}" differs from the script\'s. Left as it is')

    def _plan_files(self) -> None:
        fields = "number,url,state,headRefName,isCrossRepository,body"
        prs = json.loads(
            run("gh", "pr", "list", "-R", self.repo, "--state", "all", "--limit", "10000", "--json", fields)
        )
        ours = [pr for pr in prs if pr["headRefName"].startswith(BRANCH_PREFIX) and not pr["isCrossRepository"]]
        if waiting := [pr["url"] for pr in ours if pr["state"] == "OPEN"]:
            # It may hold fixes made by hand, so never push to it again.
            self.notes.append(
                f"setup pull request is open: {waiting[0]}. To make it anew, close it and run this again"
            )
            self._note_publisher()
            return

        base = {}
        if merged := [pr for pr in ours if pr["state"] == "MERGED"]:
            revision, applied = read_marker(self.name, max(merged, key=lambda pr: pr["number"]))
            base = self.pattern.render(self.name, applied, revision)
        elif revision := self.answers.get("applied"):
            base = self.pattern.render(self.name, self.answers, revision)
        new = self.pattern.render(self.name, self.answers, self.pattern.revision)

        files = Files(self.checkout, base, new, self.answers)
        self.notes += files.conflicts
        self.diffs = files.diffs
        if files.write:
            summary = "".join(f"\n      {line}" for line in files.summary)
            self.steps.append((f"setup pull request: open, with{summary}", lambda: self._open_pr(files)))
            self._note_publisher()

    def _note_publisher(self) -> None:
        if self.full and not is_skipped(BUILD_WORKFLOW, self.answers):
            self.notes.append(f"before the next release, {self._publisher_step()}")

    def _publisher_step(self) -> str:
        return (
            "if this package is on PyPI, add a trusted publisher for the workflow `build-python.yaml` at "
            f"https://pypi.org/manage/project/{self.name}/settings/publishing/"
        )

    def _open_pr(self, files: Files) -> None:
        branch = BRANCH_PREFIX + datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        title = "Set up the shared review workflow" if not self.full else "Set up the shared GitHub workflows"
        for path, text in files.write.items():
            if text is None:
                (self.checkout / path).unlink()
                continue
            (self.checkout / path).parent.mkdir(parents=True, exist_ok=True)
            (self.checkout / path).write_text(text)
        run("git", "checkout", "-b", branch, cwd=self.checkout)
        run("git", "add", "--", *files.write, cwd=self.checkout)
        run("git", "commit", "-m", title, cwd=self.checkout)
        run("git", "push", "origin", branch, cwd=self.checkout)
        options = ("--base", self.answers["default_branch"], "--head", branch, "--title", title, "--body-file", "-")
        # `gh pr create` prints the address of the new pull request.
        url = run("gh", "pr", "create", "-R", self.repo, *options, stdin=self._body(files))
        print(f"    {url.strip()}")

    def _body(self, files: Files) -> str:
        source = f"https://github.com/{OWNER}/patterns/tree/{self.pattern.revision}/github"
        marker = json.dumps({"pattern": self.pattern.revision, "answers": self.answers})
        parts = [
            f"Applies the [`github` pattern]({source}). Files that the pattern does not have are left alone.",
            "\n".join(f"- {line}" for line in files.summary),
        ]
        if files.details:
            parts += [
                "## This repository's own differences\n\nCheck these, and push fixes to this branch. "
                "Later runs of the rollout script keep what is changed here or after the merge. "
                "Lines that the pattern adds back are only in the diff.",
                "\n".join(files.details),
            ]
        if self.full:
            parts.append("## After the merge\n\n- Run the rollout script again, to require the `Tests passed` check.")
            if not is_skipped(BUILD_WORKFLOW, self.answers):
                parts[-1] += f"\n- Before the next release, {self._publisher_step()}"
        parts.append(f"The rollout script reads this comment. Do not remove it.\n<!-- rollout {marker} -->")
        return "\n\n".join(parts) + "\n"

    def _plan_ruleset(self) -> None:
        name = f'ruleset "{RULESET["name"]}"'
        matches = find_by_name(self.api, "rulesets", RULESET)
        if matches is not None:
            if not matches:
                self.notes.append(f"{name} differs from the script's. Left as it is")
            return
        if not reports_required_check(self.checkout / TEST_WORKFLOW):
            self.notes.append(
                f"{name}: not required yet. {TEST_WORKFLOW} on the default branch does not report "
                f'"{REQUIRED_CHECK}" for every pull request. Run this again once the setup pull request has merged'
            )
            return

        fields = "number,title,state,url,baseRefName,statusCheckRollup"
        prs = json.loads(run("gh", "pr", "list", "-R", self.repo, "--limit", "1000", "--json", fields))
        lacking = [
            f"\n      #{pr['number']} {pr['title']}"
            for pr in prs
            if pr["state"] == "OPEN"
            and pr["baseRefName"] == self.answers["default_branch"]
            and REQUIRED_CHECK not in [check.get("name") for check in pr["statusCheckRollup"] or []]
        ]
        if lacking:
            self.notes.append(
                f'{name}: not required yet. These pull requests lack "{REQUIRED_CHECK}" and would wait for it '
                f"forever. Update their branches or close them, then run this again{''.join(lacking)}"
            )
            return
        description = (
            f'{name}: create. Requires "{REQUIRED_CHECK}" on the default branch; only the release App bypasses it'
        )
        self._api_step(description, "POST", "/rulesets", RULESET)

    def _note_protection(self) -> None:
        """Report classic branch protection that would reject the release App's version commits."""
        branch = self.answers["default_branch"]
        try:
            protection = json.loads(run("gh", "api", f"{self.api}/branches/{branch}/protection"))
        except RolloutError as error:
            if "(HTTP 404)" in str(error):  # Not protected.
                return
            raise
        reviews = protection.get("required_pull_request_reviews")
        if reviews is None:
            return
        apps = (reviews.get("bypass_pull_request_allowances") or {}).get("apps") or []
        if RELEASE_APP_ID not in [app.get("id") for app in apps]:
            self.notes.append(
                f"classic branch protection on {branch} requires a pull request, so the release App cannot push "
                f"version commits. At https://github.com/{self.repo}/settings/branches, edit the rule, and add "
                f'{RELEASE_APP_SLUG} under "Allow specified actors to bypass required pull requests"'
            )

    def show(self, with_diff: bool) -> None:
        for description, _ in self.steps:
            print(f"  change: {description}")
        for note in self.notes:
            print(f"  note:   {note}")
        if not self.steps:
            print("  Nothing to change.")
        if with_diff:
            print("".join(self.diffs))

    def apply(self) -> None:
        for description, step in self.steps:
            step()
            print(f"  done:   {description.splitlines()[0].split(':')[0]}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Set up repositories with the shared GitHub workflows.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("repo", nargs="?", help="a repository in the list")
    target.add_argument("--all", action="store_true", help="every repository in the list")
    target.add_argument("--list", action="store_true", help="only check and print the list")
    parser.add_argument("--apply", action="store_true", help="make the changes, instead of only showing them")
    parser.add_argument("--diff", action="store_true", help="show the changes to files in full")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("repos.toml"), help=argparse.SUPPRESS)
    args = parser.parse_args()

    try:
        repos = load_repos(args.config)
    except RolloutError as error:
        parser.error(str(error))
    if args.list:
        for name, answers in repos.items():
            print(f"{name}: {'reviews only' if answers.get('reviews_only') else 'full'}")
        return 0
    if args.repo and args.repo not in repos:
        parser.error(f"{args.repo} is not in {args.config}")

    failed = False
    with tempfile.TemporaryDirectory(prefix="rollout-") as temporary:
        directory = Path(temporary)
        (directory / "repos").mkdir()
        try:
            pattern = Pattern(directory)
        except RolloutError as error:
            sys.exit(f"The pattern: {error}")
        for name in [args.repo] if args.repo else repos:
            print(f"{name}{'' if args.apply else ' (dry run)'}")
            try:
                plan = Plan(name, repos[name], pattern, directory / "repos")
                plan.show(args.diff)
                if args.apply:
                    plan.apply()
            # An unexpected answer from the API is a failure too, and must not stop the other repositories.
            except (RolloutError, OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                failed = True
                print(f"  {name}: failed: {type(error).__name__}: {error}", file=sys.stderr)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
