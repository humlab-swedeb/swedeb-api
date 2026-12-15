#!/usr/bin/env bash
# Rebuilds the graphify graph including the LLM-based (semantic) results: document extraction and
# community names. Code is still parsed locally (AST). Ends by rebuilding the wiki.
#
# LLM settings. Each value is taken from the environment if set, otherwise from its KEY=value line
# in .env at the repository root (git-ignored). The names match those Shape Shifter uses.
#   REPO_SCRIPTS_DEFAULT_PROVIDER_TYPE      must be "openai" (any server with the OpenAI chat API)
#   REPO_SCRIPTS_DEFAULT_PROVIDER_BASE_URL  server base URL, usually ending in /v1
#   REPO_SCRIPTS_DEFAULT_MODEL              model id as the server names it
#   REPO_SCRIPTS_DEFAULT_PROVIDER_KEY       API key; "none" is sent if empty
# They are passed to graphify's "openai" backend as OPENAI_BASE_URL, GRAPHIFY_OPENAI_MODEL and
# OPENAI_API_KEY, for the graphify commands in this script only. The key is never printed.
#
# Options (environment variables). graphify skips unchanged files through its cache by default.
#   GRAPHIFY_REEXTRACT=1     re-extract everything, ignore the cache
#   GRAPHIFY_MODE=deep       more aggressive inferred-edge extraction
#   GRAPHIFY_RELABEL=1       rename all communities, not only unnamed ones
#   GRAPHIFY_CONCURRENCY=N   parallel LLM requests (graphify default: 4; use 1 for a local LLM)
#   GRAPHIFY_ALLOW_PARTIAL=1 save the graph even if some LLM chunks failed or it lost nodes
#                            (graphify refuses this by default; check the log first)
#   GRAPHIFY_ALLOW_SHRINK=1  save the graph even if it has fewer nodes than the saved one after
#                            deduplication (graphify refuses this by default, even with
#                            GRAPHIFY_ALLOW_PARTIAL; LLM results vary from run to run)
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

if ! command -v graphify >/dev/null 2>&1; then
  echo "error: graphify not found on PATH (install with: uv tool install \"graphifyy[all]\")" >&2
  exit 1
fi

# Prints the value of one setting: from the environment, else from .env.
setting() {
  local v
  v=$(printenv "$1" || true)
  if [[ -z "$v" && -f .env ]]; then
    v=$(sed -nE "s/^[[:space:]]*(export[[:space:]]+)?$1[[:space:]]*=[[:space:]]*(.*)$/\2/p" .env | tail -n 1)
  fi
  printf '%s' "$v" | sed -E 's/[[:space:]]+$//; s/^"(.*)"$/\1/; s/^'"'"'(.*)'"'"'$/\1/'
}

provider=$(setting REPO_SCRIPTS_DEFAULT_PROVIDER_TYPE)
base_url=$(setting REPO_SCRIPTS_DEFAULT_PROVIDER_BASE_URL)
model=$(setting REPO_SCRIPTS_DEFAULT_MODEL)
api_key=$(setting REPO_SCRIPTS_DEFAULT_PROVIDER_KEY)

if [[ "$provider" != "openai" ]]; then
  echo "error: REPO_SCRIPTS_DEFAULT_PROVIDER_TYPE is '$provider'; only 'openai' is supported" >&2
  exit 1
fi
if [[ -z "$base_url" || -z "$model" ]]; then
  echo "error: set REPO_SCRIPTS_DEFAULT_PROVIDER_BASE_URL and REPO_SCRIPTS_DEFAULT_MODEL (environment or .env)" >&2
  exit 1
fi

export GRAPHIFY_VIZ_NODE_LIMIT=0 GRAPHIFY_NO_BACKUP=1
export OPENAI_BASE_URL="$base_url" GRAPHIFY_OPENAI_MODEL="$model" OPENAI_API_KEY="${api_key:-none}"

concurrency=()
[[ -n "${GRAPHIFY_CONCURRENCY:-}" ]] && concurrency=(--max-concurrency "$GRAPHIFY_CONCURRENCY")
extract_opts=("${concurrency[@]}")
[[ -n "${GRAPHIFY_MODE:-}" ]] && extract_opts+=(--mode "$GRAPHIFY_MODE")
[[ -n "${GRAPHIFY_REEXTRACT:-}" ]] && extract_opts+=(--force)
[[ -n "${GRAPHIFY_ALLOW_PARTIAL:-}" ]] && extract_opts+=(--allow-partial)
[[ -n "${GRAPHIFY_ALLOW_SHRINK:-}" ]] && extract_opts+=(--allow-dedup-shrink)
label_opts=("${concurrency[@]}")
[[ -z "${GRAPHIFY_RELABEL:-}" ]] && label_opts+=(--missing-only)

echo "Using $model at $base_url"
graphify extract . --backend openai "${extract_opts[@]}"
graphify label . --backend openai "${label_opts[@]}"
graphify export wiki
echo "Semantic graph and wiki rebuilt in graphify-out/"
