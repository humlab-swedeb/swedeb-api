
SHELL := /bin/bash

CORPUS_VERSION		  ?= v1.4.1
METADATA_VERSION      ?= v1.1.3

SOURCE_FOLDERS=api_swedeb tests
PACKAGE_FOLDER=api_swedeb
PYTEST_ARGS=--durations=0 tests 

sqlite-db: 
	@uv run python -m sqlite3 data/metadata/riksprot_metadata.$(METADATA_VERSION).db
	
sqlite-test-db: 
	@uv run python -m sqlite3 tests/test_data/metadata/riksprot_metadata.$(METADATA_VERSION).db 

#--cov=$(PACKAGE_FOLDER) --cov-report=xml --cov-report=html tests
semantic-release-dryrun:
	@npx semantic-release --dry-run

act-release-dryrun:
	@act push -j release --dryrun

semantic-release-dryrun-verbose:
	@DEBUG=semantic-release:* npx semantic-release --dry-run --no-ci

prepare-release-assets:
	@./.github/scripts/prepare-release-assets.sh 0.5.0-test

force-release-action:
	@git commit --amend -m "fix: force trigger release action"
	@git push --force-with-lease

.PHONY: trigger-staging
trigger-staging:
	@gh workflow run staging.yml --ref staging

.PHONY: workflow-status
workflow-status:
	@gh workflow view staging.yml --web

workflow-logs:
	@gh workflow run staging.yml --ref staging
	@sleep 5
	@gh run list --workflow staging.yml --branch staging --limit 1
	@gh run view --web

staging-deploy:
	@./manage-target staging deploy

staging-api-logs:
	@./manage-target staging podman logs swedeb-api-staging

staging-celery-worker-logs:
	@./manage-target staging podman logs swedeb-celery-worker-staging

staging-multiprocessing-worker-logs:
	@./manage-target staging podman logs swedeb-multiprocessing-worker-staging
	

staging-podman-stats:
	@./manage-target staging podman stats --no-stream

staging-podman-inspect:
	@./manage-target staging podman inspect swedeb-api-staging

staging-mem-usage:
	@./manage-target staging podman exec swedeb-api-staging python -c 'from api_swedeb.core.load import _memory_usage; _memory_usage()'

.PHONY: lint tidy isort black test pylint

run:       
	@uv run uvicorn main:app --reload

.PHONY: lint tidy isort black
lint: tidy ruff pylint check-claude-rules check-instruction-refs

.PHONY: claude-rules check-claude-rules check-instruction-refs
# Generates .claude/rules/ from .github/instructions/ (applyTo becomes paths). Edit the sources, never the generated files.
claude-rules:
	@python3 scripts/dev/sync_claude_rules.py

check-claude-rules:
	@python3 scripts/dev/sync_claude_rules.py --check

# Links and backticked paths in the AI instruction files must point at files that exist.
check-instruction-refs:
	@python3 scripts/ci/check_instruction_references.py

################################################################################
# Git hooks and graphify
################################################################################

# Installs the pre-commit hook and, when graphify is installed, its git hooks.
.PHONY: install-hooks
install-hooks:
	@uv run pre-commit install
	@$(MAKE) --no-print-directory install-graphify-hooks

# graphify is a uv tool (~/.local/bin/graphify), installed outside the project .venv.
.PHONY: install-graphify
install-graphify:
	@uv tool install "graphifyy[all]" --force
	@$(MAKE) --no-print-directory install-graphify-hooks
	@echo "✓ graphify installed and git hooks set up"

# Installs graphify's post-commit, post-checkout, post-merge and post-rewrite hooks, which
# rebuild the local knowledge graph in graphify-out/ in the background (code only, no LLM).
# Skipped with a notice when graphify is not installed. `graphify hook install` also writes a
# .gitattributes merge driver for graph.json, which only matters when graph.json is committed;
# graphify-out/ is git-ignored here. So when .gitattributes is untracked and holds nothing but
# that line, the file and the merge driver's two Git config entries are removed again.
.PHONY: install-graphify-hooks
install-graphify-hooks:
	@if ! command -v graphify >/dev/null 2>&1; then \
		echo "graphify not found on PATH; skipping graphify git hooks (run make install-graphify)"; \
		exit 0; \
	fi; \
	graphify hook install; \
	if [ -f .gitattributes ] && ! git ls-files --error-unmatch .gitattributes >/dev/null 2>&1 \
		&& ! grep -qv 'merge=graphify' .gitattributes; then \
		rm -f .gitattributes; \
		git config --unset merge.graphify.name || true; \
		git config --unset merge.graphify.driver || true; \
	fi

# Rebuilds the code part of the graph (AST only, no LLM). The git hooks normally do this after
# each commit, checkout, merge and rebase. GRAPHIFY_VIZ_NODE_LIMIT=0 skips graph.html, which is not used.
.PHONY: update-graphify
update-graphify:
	@GRAPHIFY_VIZ_NODE_LIMIT=0 GRAPHIFY_NO_BACKUP=1 graphify update $(CURDIR) --force
	@$(MAKE) --no-print-directory graphify-wiki

# Regenerates graphify-out/wiki/ from the current graph (local, no LLM). The git hooks do not run it.
.PHONY: graphify-wiki
graphify-wiki:
	@graphify export wiki

# Rebuilds the graph with the LLM-based results (document extraction, community names) and the wiki.
# Makes LLM calls. LLM settings come from REPO_SCRIPTS_DEFAULT_* in the environment or .env; options are
# environment variables, e.g. make semantic-graphify GRAPHIFY_CONCURRENCY=1. See the script header.
.PHONY: semantic-graphify
semantic-graphify:
	@scripts/dev/semantic-graphify.sh

# Read-only, offline check of graphify, the git hooks, the generated rules and branch promotion.
.PHONY: status
status:
	@scripts/dev/status.sh

tidy: black isort

isort:
	@uv run isort --profile black --float-to-top --line-length 120 --py 313 $(SOURCE_FOLDERS)

black: 
	@uv run black --version
	@uv run black --line-length 120 --target-version py313 --skip-string-normalization $(SOURCE_FOLDERS)

.PHONY: test coverage notes
test:
	@echo "Running tests..."
	@uv run pytest $(PYTEST_ARGS) tests

coverage:
	@echo "Running tests with coverage..."
	@uv run pytest --durations=0 --cov=$(PACKAGE_FOLDER) --cov-report=xml --cov-report=html --cov-branch tests/ || true

notes:
	@uv run pylint --notes=FIXME,XXX,TODO --disable=all --enable=W0511 -f colorized $(SOURCE_FOLDERS) || true

.PHONY: pylint 
pylint:
	@uv run pylint $(SOURCE_FOLDERS)

.PHONY: ruff
ruff:
	@uv run ruff check --output-format concise --fix $(SOURCE_FOLDERS)

.PHONY: vulture
vulture:
	@uv run vulture api_swedeb --min-confidence 80

requirements.txt: pyproject.toml
	@uv pip compile pyproject.toml -o requirements.txt

# requirements.txt-to-git: requirements.txt
# 	@git add requirements.txt \
# 		&& git commit -m "📌 updated requirements.txt" \
# 			&& git push

.PHONY: build-utils profile-utils-cprofile profile-utils-pyinstrument profile-ngrams-pyinstrument profile-zip-pyinstrument profile-archive-pyinstrument profile-word-trends-pyinstrument benchmark-storage-formats

build-utils:
	@echo "Building lib..."
	@uv run cythonize tests/profiling/utilities.pyx 
	@uv run python setup.py build_ext --inplace


profile-utils-pyinstrument: build-utils
	@echo "Profiling lib..."
	@uv run pyinstrument tests/profiling/profile_utilities.py

TIMESTAMP_IN_ISO_FORMAT=$(shell date -u +"%Y%m%dT%H%M%SZ")
NUM_PROCESSES ?= 1
profile-kwic-pyinstrument:
	@echo "Profiling KWIC..."
	@mkdir -p tests/output
	@PYTHONPATH=. pyinstrument --color --show-all \
		-o tests/output/$(TIMESTAMP_IN_ISO_FORMAT)_profile_kwic.html \
			tests/profile_kwic.py \
			--word och \
			--words-before 5 \
			--words-after 5 \
			--cut-off 200000 \
			--num-processes $(NUM_PROCESSES)

# Benchmark: singleprocess vs. multiprocess KWIC on the full corpus.
# Override defaults via env vars, e.g.:
#   make benchmark-kwic BENCH_WORD=och BENCH_RUNS=1 BENCH_PROCS="4 8"
BENCH_WORD    ?= att
BENCH_RUNS    ?= 3
BENCH_PROCS   ?= 4 8
BENCH_CUTOFF  ?= 500000
BENCH_OUTPUT  ?= tests/output/$(TIMESTAMP_IN_ISO_FORMAT)_benchmark_kwic.json

benchmark-kwic:
	@echo "Benchmarking KWIC (word='$(BENCH_WORD)', runs=$(BENCH_RUNS), procs=$(BENCH_PROCS))..."
	@mkdir -p tests/output
	@uv run python scripts/benchmark_kwic.py \
		--config config/debug.config.yml \
		--word $(BENCH_WORD) \
		--runs $(BENCH_RUNS) \
		--processes $(BENCH_PROCS) \
		--cut-off $(BENCH_CUTOFF) \
		--output $(BENCH_OUTPUT)

profile-zip-pyinstrument:
	@echo "Profiling create_zip_stream(1970-1975)..."
	@mkdir -p tests/output
	@PYTHONPATH=. uv run pyinstrument --color --show-all --num-processes $(NUM_PROCESSES) \
		-o tests/output/$(TIMESTAMP_IN_ISO_FORMAT)_profile_zip_stream.html \
			tests/profiling/profile_zip_stream.py

# Profile the archive-task hot path (ZipArchiveWriter + get_speeches_text_batch).
# Override defaults via env vars, e.g.:
#   make profile-archive-pyinstrument WORD=skola START_YEAR=1867 END_YEAR=2022
WORD        ?= skola
START_YEAR  ?= 1867
END_YEAR    ?= 2022

profile-archive-pyinstrument:
	@echo "Profiling archive task for '$(WORD)' ($(START_YEAR)-$(END_YEAR))..."
	@mkdir -p tests/output
	@PYTHONPATH=. uv run pyinstrument --color --show-all \
		-o tests/output/$(TIMESTAMP_IN_ISO_FORMAT)_profile_archive_task.html \
			tests/profiling/profile_archive_task.py \
			--word $(WORD) --start-year $(START_YEAR) --end-year $(END_YEAR)

profile-word-trends-pyinstrument:
	@echo "Profiling word trends for '$(WORD)' ($(START_YEAR)-$(END_YEAR))..."
	@mkdir -p tests/output
	@PYTHONPATH=. uv run pyinstrument --color --show-all \
		-o tests/output/$(TIMESTAMP_IN_ISO_FORMAT)_profile_word_trends.html \
			tests/profiling/profile_word_trends.py \
			--word $(WORD) --start-year $(START_YEAR) --end-year $(END_YEAR)

# Profile compile_n_grams against the earlier pandas implementation; CQP setup is excluded.
NGRAM_WIDTH  ?= 2
NGRAM_MODE   ?= sliding
NGRAM_TARGET ?= word
NGRAM_CONFIG ?= config/config.yml

profile-ngrams-pyinstrument:
	@echo "Comparing n-gram implementations for 'information' (width=$(NGRAM_WIDTH), mode=$(NGRAM_MODE))..."
	@mkdir -p tests/output
	@PYTHONPATH=. uv run python tests/profiling/profile_n_grams.py \
		--config $(NGRAM_CONFIG) \
		--query '"information"' \
		--width $(NGRAM_WIDTH) \
		--mode $(NGRAM_MODE) \
		--target $(NGRAM_TARGET) \
		--output tests/output/$(TIMESTAMP_IN_ISO_FORMAT)_profile_n_grams.html

# Benchmark different storage formats for DTM sparse matrices
# Tests NPZ, memory-mapped NPZ, HDF5, and Feather formats
benchmark-storage-formats:
	@echo "Benchmarking DTM storage formats..."
	@mkdir -p tests/output
	@uv run --with h5py python tests/profiling/benchmark_storage_formats.py 2>&1 | tee tests/output/$(TIMESTAMP_IN_ISO_FORMAT)_storage_benchmark.log

# --- Bootstrap corpus build ---------------------------------------------------
# Required environment variables (set in .env or export before running):
#   TAGGED_FRAMES_FOLDER  - root folder of tagged-frames ZIPs (year sub-dirs)
#   BOOTSTRAP_CORPUS_ROOT - destination root for bootstrap_corpus output
#   CORPUS_VERSION        - corpus version string, e.g. v1.1.0
#   METADATA_VERSION      - metadata version string, e.g. v1.1.0
#   METADATA_DB           - path to riksprot SQLite DB for speaker enrichment
#   NUM_PROCESSES         - parallel workers (0 = sequential, default)

TAGGED_FRAMES_FOLDER  ?= /home/roger/source/swedeb/sample-data/data/1867-2020/$(CORPUS_VERSION)/tagged_frames/
BOOTSTRAP_CORPUS_ROOT ?= /home/roger/source/swedeb/sample-data/data/1867-2020/$(CORPUS_VERSION)/speeches/bootstrap_corpus
METADATA_DB           ?= /home/roger/source/swedeb/sample-data/data/1867-2020/metadata/riksprot_metadata.$(METADATA_VERSION).db
NUM_PROCESSES         ?= 8

build-speech-corpus:
	@echo "Building bootstrap speech corpus..."
	@echo "  Source : $(TAGGED_FRAMES_FOLDER)"
	@echo "  Output : $(BOOTSTRAP_CORPUS_ROOT)"
	@rm -rf "$(BOOTSTRAP_CORPUS_ROOT)"
	@uv run python -m api_swedeb.workflows.scripts.build_speech_corpus_cli \
		--tagged-frames   "$(TAGGED_FRAMES_FOLDER)" \
		--output-root     "$(BOOTSTRAP_CORPUS_ROOT)" \
		--corpus-version  "$(CORPUS_VERSION)" \
		--metadata-version "$(METADATA_VERSION)" \
		--metadata-db "$(METADATA_DB)" \
		--num-processes   $(NUM_PROCESSES)

.PHONY: build-speech-corpus

TEST_TAGGED_FRAMES_FOLDER  = tests/test_data/$(CORPUS_VERSION)/tagged_frames/
TEST_BOOTSTRAP_CORPUS_ROOT = tests/test_data/$(CORPUS_VERSION)/speeches/bootstrap_corpus
TEST_METADATA_DB           = tests/test_data/metadata/riksprot_metadata.$(METADATA_VERSION).db

build-test-speech-corpus:
	@echo "Building bootstrap speech corpus..."
	@echo "  Source : $(TEST_TAGGED_FRAMES_FOLDER)"
	@echo "  Output : $(TEST_BOOTSTRAP_CORPUS_ROOT)"
	@rm -rf "$(TEST_BOOTSTRAP_CORPUS_ROOT)"
	@uv run python -m api_swedeb.workflows.scripts.build_speech_corpus_cli \
		--tagged-frames   "$(TEST_TAGGED_FRAMES_FOLDER)" \
		--output-root     "$(TEST_BOOTSTRAP_CORPUS_ROOT)" \
		--corpus-version  "$(CORPUS_VERSION)" \
		--metadata-version "$(METADATA_VERSION)" \
		--metadata-db "$(TEST_METADATA_DB)" \
		--num-processes 1

.PHONY: build-test-speech-corpus

clean-dev:
	@rm -rf .pytest_cache build dist .eggs *.egg-info
	@rm -rf .coverage coverage.xml htmlcov report.xml .tox
	@find . -type d -name '__pycache__' -exec rm -rf {} +
	@find . -type d -name '*pytest_cache*' -exec rm -rf {} +
	@find . -type d -name '.mypy_cache' -exec rm -rf {} +
	@rm -rf tests/output

.PHONY: release publish ready build tag bump.patch guard-clean-working-repository tidy-to-git

release: ready guard-clean-working-repository bump.patch tag publish

publish:
	@uv build
	@uv publish

ready: clean-dev tidy test lint requirements.txt build

build: requirements.txt
	@uv build

tag:
	@uv build
	@git push
	@git tag $(shell grep "^version \= " pyproject.toml | sed "s/version = //" | sed "s/\"//g") -a
	@git push origin --tags

bump.patch: requirements.txt
	@echo "Manual version bump required - update version in pyproject.toml"
	@git add pyproject.toml requirements.txt
	@git commit -m "📌 bump version patch"
	@git push

guard-clean-working-repository:
	@status="$$(git status --porcelain)"
	@if [[ "$$status" != "" ]]; then \
		echo "error: changes exists, please commit or stash them: " ; \
		echo "$$status" ; \
		exit 65 ; \
	fi
