# Swedeb API – Agent Guide

FastAPI backend for Swedish parliamentary debates (1867–present, SWERIK project data), backed by IMS Open Corpus Workbench (CWB) through the `ccc` package and by prebuilt speech and document-term matrix (DTM) files.

> Rules for documentation are in `docs/AGENTS.md`, rules for tests in `tests/AGENTS.md`, and the full list of scoped instruction files in `.github/AGENTS.md`.

## Architecture

- Routers in `api_swedeb/api/v1/endpoints/`. `tool_router.py` groups the KWIC, word trends, n-grams and speeches routers under `/v1/tools`; `metadata_router.py` serves `/v1/metadata`; `downloads_router.py` serves downloads. `api_swedeb/app.py` registers them.
- Services in `api_swedeb/api/services/`. One `AppContainer` (`api_swedeb/api/container.py`) is built at startup and owns every service. Routes get services with `Depends(get_*_service)` from `api_swedeb/api/dependencies.py`.
- Shared query parameters (`CommonQueryParams`) are in `api_swedeb/api/params.py`. Pydantic schemas in `api_swedeb/schemas/`, mappers in `api_swedeb/mappers/`, corpus, CWB and DTM logic in `api_swedeb/core/`.
- Long-running KWIC, n-gram and speech downloads run as tickets through Celery (`api_swedeb/celery_app.py`, `api_swedeb/celery_tasks.py`).
- `CorpusLoader` reads speeches only from the prebuilt bootstrap corpus (`speech.bootstrap_corpus_folder`). `api_swedeb/workflows/` holds the offline code that builds it; do not put runtime code there.
- `api_swedeb/legacy/` is empty apart from `__init__.py`. The archived ZIP-backed speech lookup was removed. Do not add code there.

## Documentation and Code

- Current code, configuration, tests, workflows and the generated OpenAPI definition (`/docs`, `/redoc`) decide how the system behaves. If a document disagrees with them, follow the code and report the difference.
- `docs/proposals/` describes planned or past design work, not current behavior. `docs/archive/` is historical background only.

## Cross-Cutting Rules

- **Thin routers**: a route gets a service, calls it, maps the result to a schema and returns it. Business logic belongs in services or `api_swedeb/core/`; mappers stay pure (data in, schema out).
- **No pass-through wrappers**: do not add a utility function that only calls one service method. A helper must hold real logic and be used by more than one route or service.
- **New services**: add the service to `AppContainer` and a `get_*_service` function to `dependencies.py`. Reuse existing ones first.
- **Configuration**: call `get_config_store().configure_context(source='config/config.yml')` before resolving any value, then read values with `ConfigValue("dot.path").resolve()`. Never use the module-level `configure_context` alias: it is bound at import time and tests cannot patch it. YAML supports the custom tags `!jj`, `!join` and `!path_join`; environment variables with the `PYRIKSPROT_` prefix override values.
- **Configuration keys**: when adding a key, update `config/config.yml` and `tests/templates/config.yml.jinja` (the test session renders its config from this template). Update `tests/config.yml` too; the load-test script uses it.
- **CWB**: build CQP queries through `api_swedeb/core/cwb/compiler.py`; never write query strings by hand in routers or services. CWB access must fail at once when the registry or data folder is invalid.
- **Errors and logging**: raise `fastapi.HTTPException` for client errors; log with `loguru.logger`.
- **Data versions**: corpus and metadata versions are set separately in `config/config.yml` (`metadata.version`, `provenance.corpus_version`). Do not mix files from different versions.

## Workflow Commands

- `make run` or `uv run uvicorn main:app --reload` — local server.
- `uv run pytest tests/` (or `make test`) — test suite. Run targeted tests for the changed area first; run broader tests when a change crosses layers.
- `make tidy` (Black + isort, line length 120) before every commit. `make lint` adds ruff, pylint and the instruction checks.
- `make coverage`, `make profile-kwic-pyinstrument` (output in `tests/output/`).
- When completing work tracked by a task or phase plan, update its tracker, checklist and status in the same change.

## Common Implementation Tasks

- **Endpoint**: schema in `api_swedeb/schemas/` → service method → dependency (if new) → router → tests in `tests/api_swedeb/api/` with mocked services. Read `.github/instructions/python.instructions.md`.
- **Speech retrieval**: work in `api_swedeb/core/speech_store.py`, `api_swedeb/core/speech_repository.py` and `api_swedeb/workflows/prebuilt_speech_index/`.
- **Performance**: profile first. See "CWB and performance" in `.github/instructions/python.instructions.md`.
- **New files**: Claude Code loads a path rule when it reads a matching file, which may not happen when a task only creates files. Before creating Python code, a test, a script, a workflow or a document under `docs/`, read the matching file in `.github/instructions/`: `python`, `test-writing`, `tooling`, or the document's own rule listed in `docs/AGENTS.md`.
- **Proposals**: read `.github/instructions/proposal-writing-guide.instructions.md` and use `docs/templates/PROPOSAL_TEMPLATE.md`. Place proposals in `docs/proposals/`.
- **Phase plan** or **task plan**: use `.github/instructions/phase-plan.instructions.md` or `.github/instructions/task-plan.instructions.md`.

## Git Workflow and Releases

- Feature branches merge into `dev` through pull requests. Promotions run in order `dev` → `staging` → `main`, each as a pull request from one branch into the next (for example `dev` into `staging`). The `test` branch is not part of the promotion order.
- Commits use Conventional Commits (`feat:`, `fix:`, `docs:`, `chore:`); add a `BREAKING CHANGE:` footer when needed, because semantic-release derives the version from it. semantic-release runs in `release.yml` on pushes to `main`: it commits the version bump, tags `v<version>` and creates the GitHub release, but builds no image. Pin a version on the deploy server with `BACKEND_TAG=v<version>` and `FRONTEND_TAG=v<version>`.
- For now, images are built on the deploy server, not by GitHub Actions: the GHCR image workflows (`staging.yml`, `test.yml`) are disabled in GitHub, so pushing to `staging` builds nothing and `release.yml` builds no image. GHCR publishing will be re-enabled later; until then, do not treat `.github/scripts/build-and-push-image.sh` or the workflow triggers as the deployment path. On the server, `make fetch` downloads the build and deploy tooling, then `make deploy EXPECT_COMMIT=<sha>` builds the image with `docker/standalone/build-image` and rolls it out. `<sha>` is the commit of the backend branch or tag being built (`BACKEND_TAG`, default `staging`); the build stops when that commit does not start with it. See `docker/standalone/Makefile`.
- Before creating an issue or preparing a commit, read `.github/instructions/github-workflow.instructions.md`.

## Scoped Instructions

`.github/instructions/` is the source for rules about particular files and tasks. VS Code Copilot matches them to files with `applyTo`; in some session types the agent gets only a list and has to read the rule itself. `.claude/rules/` is generated from it for Claude Code (`applyTo` becomes `paths`). Edit only the sources, then run `make claude-rules`. `make check-claude-rules check-instruction-refs` checks the generated files and the paths in instruction files without changing anything; the pre-commit hook (`make install-hooks`) and CI run the same checks. `github-workflow` has no `applyTo` because it applies to a task, not to files, so it is not converted: read it directly before creating an issue or preparing a commit. `writing-style` also applies to PR text and issues, which no file pattern matches: read it directly for those.

In a Claude Code session started in another repository, with this one added through `--add-dir` or `/add-dir`, Claude Code does not attach the path rules in `.claude/rules/` for files here. This file loads there only when `CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD=1` is set. Before reading or editing a file in this repository from such a session, read the matching `.github/instructions/` file directly; `.github/AGENTS.md` lists them.

## graphify

graphify-out/ holds a local knowledge graph of the codebase. It is git-ignored. It is a navigation aid: if it conflicts with source or tests, trust the source. graphify is optional; when it is not installed (`command -v graphify` finds nothing), skip this section.

- When graphify-out/graph.json exists and you need to find code or learn how parts of it relate, run `graphify query "<question>"` before your first grep, search or source-file read. Then read raw files only for lines the graph or an earlier read located. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts.
- You do not need the graph when you already know which files to read, for questions about documentation, configuration, CI or AI instruction files, or to search for exact text.
- Put these two rules in every subagent prompt that explores code.
- Before your first graph query in a session, check that the graph is usable:
  - If `graphify hook status` reports a hook as `not installed`, tell the user and suggest `make install-hooks`. Do not install hooks yourself.
  - If graphify-out/graph.json is missing, or older than the latest commit (compare its modification time with `git log -1 --format=%ct`), run `make update-graphify` first. A stale graph usually means the hooks are missing or a background rebuild failed; mention it to the user.
- Git hooks rebuild the graph after each commit. Run `make update-graphify` yourself only when you need to query code you changed but have not committed.
- Run `make semantic-graphify` (LLM calls) only when the user asks.
- `make status` is a read-only check of graphify, the git hooks, the generated rules and branch promotion; it lists the command for each action needed.
- For the wiki, the graph report and ambiguous node names, see "graphify" in `.github/instructions/tooling.instructions.md`.
