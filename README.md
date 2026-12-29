# callowayproject/.github

Shared GitHub Actions workflows and rollout tooling for the callowayproject repositories.

## Set up a repository

`rollout/rollout.py` sets up a repository with the `github` pattern from
[callowayproject/patterns](https://github.com/callowayproject/patterns). It needs [uv](https://docs.astral.sh/uv/) and
a `gh` login that administers the repository.

```shell
uv run rollout/rollout.py click-docs           # Show what would change
uv run rollout/rollout.py click-docs --diff    # Also show the changes to files in full
uv run rollout/rollout.py click-docs --apply   # Make the changes
uv run rollout/rollout.py --all                # The same, for every repository in the list
```

### Add a repository

1. Add a table to `rollout/repos.toml`, named after the repository:

   | Key | Meaning |
   |---|---|
   | `default_branch` | `"main"` or `"master"` |
   | `package_name` | The Python package that is imported. Not needed with `reviews_only`. |
   | `python_versions` | The versions to test, such as `["3.13", "3.14"]`. Leave out those past their [end of life](https://devguide.python.org/versions/). Not needed with `reviews_only`. |
   | `reviews_only` | `true` adds only the review workflow, its label and its Actions policy. Use it where there are no tests. |
   | `vitepress` | Optional. The directory with the docs' `package.json`, such as `"."`. The repository then publishes VitePress docs, instead of the pattern's MkDocs workflows. |
   | `container` | Optional. `true` also publishes the repository's `Dockerfile` to ghcr.io with each release. |
   | `skip` | Optional. The pattern's files that this repository does not take, such as `[".github/workflows/publish-docs*"]`. Its own versions, if any, stay as they are. |
   | `docs_build` | Optional. The command that builds the docs into `site/`, if it is not `mkdocs build --strict`. It runs with `uv run`. |
   | `applied` | Only for a repository that was set up without the script: the full hash of the commit in `patterns` that its files are based on. |

2. Run the script without `--apply`, and read what would change.
3. Run it with `--apply`. It changes the settings and opens the setup pull request.
4. Check the pull request. Its description lists the lines of the repository's own that the pattern replaces. Push fixes
   to its branch, then merge it.
5. Add the PyPI trusted publisher that the script names, if the package is on PyPI. The script cannot do this.
6. With `vitepress`, check that GitHub Pages serves the root of the `gh-pages` branch. The first run of the docs workflow
   creates the branch.
7. Run the script with `--apply` again. It makes `Tests passed` a required check, which only the release App can bypass.
   If open pull requests lack the check, the script lists them and waits: update their branches first.
   If classic branch protection would stop the release App from pushing, the script says how to fix it.

The secrets belong to the organization, so there are none to set.

### Run it again

A run changes only what is missing. When the pattern or the answers have changed, it opens a new pull request with that
change, and keeps what was changed by hand since the last one. Where both changed the same lines, it leaves the file
alone and shows the pattern's change for you to apply. It deletes a file that has left the pattern, unless it was
changed by hand. It never pushes to a setup pull request that is already open.

It works this out from a comment in the description of the last merged setup pull request, so do not remove that.

## Shared workflows

The workflows in `.github/workflows` are called from the repositories at `@main`, so a merge here takes effect in all of
them at once. The comment at the top of each one says how to call it. The `github` pattern holds the calling workflows.

| Workflow | What it does |
|---|---|
| `pr-review.yaml` | Reviews pull requests |
| `auto-merge.yaml` | Merges safe dependency pull requests |
| `bump-version-preview.yaml` | Comments the version that a pull request would release |
| `bump-version.yaml` | Bumps the version after a merge, and starts the repository's `build-python.yaml` |
| `release-github.yaml` | Creates the GitHub release |
| `release-container.yaml` | Publishes the container, where there is one |
| `codeql.yaml` | Scans the code with CodeQL |
| `docs-vitepress.yaml` | Publishes VitePress docs and their previews |

Tests and the PyPI publish step stay in each repository. PyPI's trusted publishing does not work from a shared workflow.

## Tests

```shell
uv run --no-project --with pytest --with pyyaml --with actionlint-py --with project-forge==0.6.0 pytest tests
```
