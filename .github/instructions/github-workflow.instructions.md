---
description: "Use when asked to create a GitHub issue and commit changes, prepare commit messages, or document a change for issue plus commit workflow."
name: "GitHub Workflow"
---
# GitHub Workflow

- Use the fast path by default: check status once, understand the scoped files, and avoid extra repo scans unless the change is unclear.
- Stage only files relevant to the requested task; never use `git add .`.
- Leave unrelated user changes unstaged and mention them in the handoff.
- Prefer one atomic Conventional Commit unless the user explicitly asks to split commits.
- Use commit format `<type>(<scope>): <description>` with imperative mood, lowercase description, no trailing period, and subject under 72 characters.
- Include `Closes #<issue>` or `Fixes #<issue>` when the commit should close the related issue.
- In pull request bodies, link an issue with a plain `Closes #<issue>` or `Refs #<issue>` line. Do not explain when or whether the issue closes; pull requests into `dev` do not close issues, so close the issue yourself after the merge when asked.
- For issue creation, keep the body concise with three sections: `Problem`, `Solution`, and `Files`.
- If `gh issue create` is needed, prefer `--body-file - <<'EOF'` to avoid shell substitution problems.
- Use the repository's feature-branch-to-`dev` flow. Promotions proceed sequentially from `dev` to `staging` and then `main`; `test` is not part of the order. Do not treat a promotion as an ordinary feature PR.
- Follow applicable repository templates and workflows when present. Do not assume scripts or templates copied from another project exist here.
