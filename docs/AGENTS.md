# `docs/` — Agent Guide

> Shared rules are in the root [`AGENTS.md`](../AGENTS.md). "Documentation and Code" there says what to do when a document and the code disagree.

## Scope map

Each main document has a defined scope. Do not add content to the wrong file. Before editing one of them, read its rules in `.github/instructions/`, and read [`writing-style.instructions.md`](../.github/instructions/writing-style.instructions.md) for any document.

| Document | What it covers | Rules |
|---|---|---|
| `README.md` (repo root) | Project overview, quick start, links to the other documents | `readme.instructions.md` |
| `DESIGN.md` | System structure, component responsibilities, key flows, external dependencies, constraints, major design decisions and tradeoffs | `design.instructions.md` |
| `DIAGRAMS.md` | Sequence, state and component diagrams of the active runtime | `diagrams.instructions.md` |
| `DEVELOPMENT.md` | Prerequisites, local setup and configuration, project structure, common commands, code quality checks, debugging | `development.instructions.md` |
| `TESTING.md` | Test strategy, test levels, fixture and mocking policy, supported commands, validation before merge, CI test runs | `testing.instructions.md` |
| `OPERATIONS.md` | Environments, runtime configuration and secrets, data layout, deployment and release flow, verification, rollback, observability, backup | `operations.instructions.md` |

Keep endpoint-by-endpoint API reference out of all of them; the generated OpenAPI docs cover it.

## Subdirectory notes

| Directory | Purpose |
|---|---|
| `docs/proposals/` | Design proposals, phase plans and task plans. Read `.github/instructions/proposal-document-structure.instructions.md` and `.github/instructions/proposal-writing-guide.instructions.md` before editing. Proposal diagrams move to `DIAGRAMS.md` once implemented. |
| `docs/templates/` | `PROPOSAL_TEMPLATE.md` for new proposals. |
| `docs/checklists/` | Post-deployment checklists (`SMOKE_TEST_CHECKLIST.md`). |
| `docs/RELEASE_RUNBOOK.md` | Step-by-step runbook for releasing the backend and frontend and deploying on the standalone host. Companion to `OPERATIONS.md`; keep it consistent with that file and the standalone Makefile. |
| `docs/FAQ.md` | Operator questions and commands for deployed environments. |
| `docs/archive/` | Historical reference only. |
