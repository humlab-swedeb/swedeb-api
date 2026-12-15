---
description: "Use when editing the Makefile, repository scripts, Git hooks, CI workflows or agent hook files, or when using graphify."
name: "Tooling"
applyTo: "Makefile,scripts/**,.pre-commit-config.yaml,.github/workflows/**,.claude/settings.json,.codex/hooks.json"
---
# Tooling

## Hooks

- `make install-hooks` installs the pre-commit hook (`.pre-commit-config.yaml`) and, when graphify is installed, graphify's git hooks. graphify's hooks are `post-*` hooks and do not replace the pre-commit hook.
- Agent hooks: `.claude/settings.json` (Claude Code) and `.codex/hooks.json` (Codex) call graphify before searches and file reads. Each hook must do nothing when its tool is not installed, so that a machine without graphify keeps working. Keep that check when changing them.
- Do not run `graphify claude install`, `graphify vscode install` or `graphify codex install`. They overwrite the graphify section in `AGENTS.md`, or add one to `.github/copilot-instructions.md`, with graphify's standard text.

## graphify

The root `AGENTS.md` says when to query the graph and how to check that it is usable. graphify is a uv tool (`~/.local/bin/graphify`, installed with `make install-graphify`), not part of the project `.venv`.

Rebuilding:

- The git hooks rebuild the code part of the graph in the background after each commit, checkout, merge and rebase. The rebuild is AST-only and makes no LLM calls. Its log is `~/.cache/graphify-rebuild.log`.
- `make update-graphify` rebuilds the code graph and the wiki in graphify-out/wiki/. `make graphify-wiki` rebuilds only the wiki (local, no LLM).
- `make semantic-graphify` (`scripts/dev/semantic-graphify.sh`) adds the LLM-based results: Markdown documents and community names. It reads the LLM settings from `REPO_SCRIPTS_DEFAULT_*` in the environment or the git-ignored `.env`, and only supports OpenAI-compatible servers. Options are environment variables listed in the script header.
- `.graphifyignore` lists files graphify leaves out, on top of `.gitignore`. The LLM-based run sends every indexed document to the LLM, so keep secrets out of the graph.
- `make status` (`scripts/dev/status.sh`) shows whether the graph, the LLM-based results, the community names or the wiki need a rebuild. It is read-only and offline; keep it that way. The same script serves both Swedeb repositories.
- `GRAPHIFY_VIZ_NODE_LIMIT=0` skips graph.html, which this project does not use.

Reading:

- If a name matches several nodes, graphify lists them. Retry with `path/to/file.py::Symbol`, for example `graphify explain "api_swedeb/api/container.py::AppContainer"`.
- If `graphify path` finds no directed path, retry with `--undirected`.
- Use graphify-out/wiki/index.md, when it exists, for broad orientation. The git hooks do not rebuild the wiki, so it can lag behind recent commits. For specific questions, use `graphify query` or `graphify explain`, which read the current graph.
- Read graphify-out/GRAPH_REPORT.md only for a broad architecture review, or when queries do not give enough context.
