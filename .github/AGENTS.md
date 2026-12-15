# `.github/` — Agent Guide

This directory holds Copilot and Codex instruction files, workflow definitions and release scripts.

> Shared rules are in the root [`AGENTS.md`](../AGENTS.md). Read that file first. This file adds the instruction index below, which tools that do not attach rules by path (such as Codex) need.

## Instruction file index

Read the matching file before working in its area.

### Code

| File | When to read it |
|---|---|
| `instructions/coding-practices.instructions.md` | Any code change (loaded for every file) |
| `instructions/python.instructions.md` | Editing Python in `api_swedeb/` or `main.py` |
| `instructions/test-writing.instructions.md` | Writing or changing tests under `tests/` |
| `instructions/tooling.instructions.md` | Editing the Makefile, scripts, hooks or workflows; using graphify |

### Documentation

| File | When to read it |
|---|---|
| `instructions/writing-style.instructions.md` | Writing any docs, comments, docstrings, issue or PR text |
| `instructions/readme.instructions.md` | Editing `README.md` |
| `instructions/design.instructions.md` | Editing `docs/DESIGN.md` |
| `instructions/diagrams.instructions.md` | Creating or editing Mermaid diagrams |
| `instructions/development.instructions.md` | Editing `docs/DEVELOPMENT.md` |
| `instructions/testing.instructions.md` | Editing `docs/TESTING.md` |
| `instructions/operations.instructions.md` | Editing `docs/OPERATIONS.md` |

### Planning and workflow

| File | When to read it |
|---|---|
| `instructions/github-workflow.instructions.md` | Creating a GitHub issue or preparing a commit |
| `instructions/proposal-document-structure.instructions.md` | Creating or editing documents in `docs/proposals/` |
| `instructions/proposal-writing-guide.instructions.md` | Writing or updating design proposals |
| `instructions/phase-plan.instructions.md` | Creating or updating a phased implementation plan |
| `instructions/task-plan.instructions.md` | Creating or updating a task plan for one phase |
