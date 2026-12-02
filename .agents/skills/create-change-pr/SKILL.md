---
name: create-change-pr
description: Commit uncommitted Swedeb API work to a new branch and open a pull request into dev, using scripts/create_change_pr.py. Use when the user asks to publish local work through review. Do not use for promotion pull requests (dev into staging, staging into main) or for reviewing pull requests.
---

# Create a Change Pull Request

Move uncommitted work onto a branch and open a pull request into `dev`. The mechanical steps are in `scripts/create_change_pr.py`; this skill covers the decisions the script cannot make. The user must have asked to publish the change. This skill does not authorize merging the pull request.

## Steps

1. Read `git status --short` once and choose the paths that belong to the change. Read their diff.
2. Choose the commit type and subject (see below).
3. Run the smallest relevant checks first, for example `make tidy` and `uv run pytest <changed area>`. Record what you ran.
4. Run the script with `--dry-run` and read the printed plan, file list and pull request body.
5. Run it for real with `--no-merge`, then report the branch and pull request number.

```bash
uv run python scripts/create_change_pr.py \
  --type fix \
  --scope kwic \
  --subject "keep cut-off when building kwic ticket query" \
  --path api_swedeb/api/services/kwic_ticket_service.py \
  --path tests/api_swedeb/api/services/test_kwic_ticket_service.py \
  --validation "uv run pytest tests/api_swedeb/api/services -q: passed" \
  --no-merge \
  --dry-run
```

## Choosing paths

- Pass one `--path` per file or directory. The script refuses `.` and other blanket values; unrelated work must stay uncommitted.
- Use `--all` only when every pending change is one logical commit, and read the `--dry-run` file list first.
- Name a directory only when every pending file under it belongs to the change.
- Leave unrelated modified files out and mention them in the handoff. If two unrelated changes are mixed in the tree, run the workflow twice.

## Choosing type and subject

- `feat`, `fix`: behavior API callers can notice. `chore`: dependencies and tooling. `refactor`, `perf`, `style`: internal changes. `test`, `docs`, `build`, `ci`: as named.
- The subject is lowercase imperative mood with no trailing period, and the whole line, including `type(scope): `, stays within 72 characters. The script rejects violations.
- Add a `BREAKING CHANGE:` footer when needed; semantic-release reads it.

## Pull request body

- `--summary` defaults to the commit subject. Pass a real summary for anything larger than a one-line change.
- Pass `--release-note` and `--upgrade-notes` only when the impact is known.
- Pass each check actually run as `--validation`. Do not list checks that were not run.
- The script has no `--closes` option. To link an issue, end `--summary` with `Closes #<n>`. Merging into `dev` does not close the issue, because the default branch is `main`; after the merge, close it yourself and name the pull request number. Do not mention this in the pull request body.

## Flags not to use in this repository

The script was copied from another project and is not fully adapted:

- `--default-validation` writes a pylint line for folders that do not exist here. Use `--validation` instead.
- `--generate-description` is for backfilling pull request descriptions in another project and is not used here.
- Without `--no-merge` the script merges the pull request. Only merge when the user asks for it.
- Always target `dev`. The script refuses `staging` and `main` but not `test`.

## Boundaries

- Follow [github-workflow.instructions.md](../../../.github/instructions/github-workflow.instructions.md).
- Never commit credentials, `.env` files or connection strings.
- Do not overwrite, revert or stage pre-existing unrelated changes.
- Report the branch, commit, pull request number and the validation actually run. If a step fails, report the actual state; do not rewrite history or force-push to recover.
