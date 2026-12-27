"""
Checks of the shared VitePress docs workflow.

Run with: uv run --no-project --with pytest --with pyyaml --with actionlint-py pytest tests
"""

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).parent.parent / ".github" / "workflows" / "docs-vitepress.yaml"
JOBS = yaml.safe_load(WORKFLOW.read_text())["jobs"]


def test_only_the_default_branch_changes_the_live_docs():
    assert " ".join(JOBS["live"]["if"].split()) == (
        "github.event_name != 'pull_request' && "
        "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
    )
    deploy = JOBS["live"]["steps"][-1]
    assert deploy["uses"].startswith("JamesIves/github-pages-deploy-action@")
    assert deploy["with"]["clean-exclude"] == "pr-preview/"
    assert deploy["with"]["force"] is False  # The default is a force push.


def test_a_preview_is_built_for_and_written_to_its_own_directory():
    steps = JOBS["preview"]["steps"]
    [build] = [step for step in steps if step["name"] == "Build the docs"]
    assert build["env"]["DOCS_BASE"].endswith("/pr-preview/pr-${{ github.event.number }}/")
    assert build["run"] == JOBS["live"]["steps"][-2]["run"]
    # Without another umbrella-dir, this action writes only to pr-preview/pr-<number>.
    assert steps[-1]["uses"].startswith("rossjrw/pr-preview-action@")
    assert steps[-1]["with"] == {"source-dir": "docs/.vitepress/dist"}
    assert "if" not in steps[-1]  # It also removes the preview when the pull request closes.


def test_a_fork_gets_no_preview():
    assert "github.event.pull_request.head.repo.full_name == github.repository" in JOBS["preview"]["if"]


def test_publishing_takes_turns():
    for job in JOBS.values():
        # Without `queue: max`, GitHub cancels all but the newest waiting job.
        assert job["concurrency"] == {"group": "gh-pages", "queue": "max"}
