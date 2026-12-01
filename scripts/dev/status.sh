#!/usr/bin/env bash
# Shows the status of the local development setup and lists actions the user should take.
#
# Checks the graphify knowledge graph (tool, git hooks, freshness of the code graph, the LLM-based
# results and the wiki), the project environment, the repository git hooks, the generated AI
# instruction rules and branch promotion. Read-only: it changes no files and does not fetch from
# GitHub, so branch comparisons use the state from the last `git fetch`.
#
# The same script is used in swedeb-api (make) and swedeb_frontend (pnpm); it picks the commands
# from the files in the repository root.
#
# Each line is `ok`, `action` (something to do, with the command) or `note` (good to know).
# Exits 0, or 1 when STATUS_STRICT=1 is set and at least one action is listed.

set -u
cd "$(git rev-parse --show-toplevel 2>/dev/null || pwd)" || exit 2

if [[ -f pyproject.toml ]]; then
  project="swedeb-api"
  cmd_install_graphify="make install-graphify"
  cmd_install_hooks="make install-hooks"
  cmd_update="make update-graphify"
  cmd_semantic="make semantic-graphify"
  cmd_wiki="make graphify-wiki"
  cmd_claude_rules="make claude-rules"
  promotion_order=(dev staging main)
else
  project="swedeb_frontend"
  cmd_install_graphify='uv tool install "graphifyy[all]", then pnpm install-hooks'
  cmd_install_hooks="pnpm install-hooks"
  cmd_update="pnpm graphify:update"
  cmd_semantic="pnpm graphify:semantic"
  cmd_wiki="pnpm graphify:wiki"
  cmd_claude_rules="pnpm claude-rules"
  promotion_order=(dev test staging main)
fi

if [[ -t 1 ]]; then
  green=$'\e[32m' yellow=$'\e[33m' blue=$'\e[34m' bold=$'\e[1m' dim=$'\e[2m' reset=$'\e[0m'
else
  green="" yellow="" blue="" bold="" dim="" reset=""
fi

actions=0
notes=0

section() { printf '\n%s%s%s\n' "$bold" "$1" "$reset"; }
ok() { printf '  %sok%s      %s\n' "$green" "$reset" "$1"; }
action() {
  actions=$((actions + 1))
  printf '  %saction%s  %s\n' "$yellow" "$reset" "$1"
  [[ -n "${2:-}" ]] && printf '          %s-> %s%s\n' "$dim" "$2" "$reset"
  return 0
}
note() {
  notes=$((notes + 1))
  printf '  %snote%s    %s\n' "$blue" "$reset" "$1"
  [[ -n "${2:-}" ]] && printf '          %s-> %s%s\n' "$dim" "$2" "$reset"
  return 0
}

# Prints the modification time of a file in seconds since the epoch, or 0 when it does not exist.
mtime() { if [[ -e "$1" ]]; then stat -c %Y "$1"; else echo 0; fi; }
when() { date -d "@$1" '+%Y-%m-%d %H:%M'; }

graph_dir="graphify-out"
graph="$graph_dir/graph.json"
last_commit=$(git log -1 --format=%ct 2>/dev/null || echo 0)

printf '%s%s status%s %s(read-only; branch data as of the last git fetch)%s\n' "$bold" "$project" "$reset" "$dim" "$reset"

# --- graphify ------------------------------------------------------------------------------
section "graphify knowledge graph (optional)"
if ! command -v graphify >/dev/null 2>&1; then
  note "graphify is not installed or not on PATH; agents fall back to normal search" "$cmd_install_graphify"
else
  ok "graphify $(graphify --version 2>/dev/null | awk '{print $NF}') installed"

  # graphify reports each hook as "installed", "installed (out of date...)" or "not installed...".
  # Upgrading graphify does not rewrite the hook files, so they stay out of date until reinstalled.
  hook_status=$(graphify hook status 2>/dev/null | grep -E '^post-(commit|checkout|merge|rewrite):' || true)
  missing_hooks=$(awk -F': ' 'NF && $2 !~ /^installed/ {print $1}' <<< "$hook_status" | tr '\n' ' ')
  outdated_hooks=$(awk -F': ' '$2 ~ /^installed \(out of date/ {print $1}' <<< "$hook_status" | tr '\n' ' ')
  if [[ -z "$hook_status" ]]; then
    action "graphify git hooks not installed" "$cmd_install_hooks"
  fi
  if [[ -n "$missing_hooks" ]]; then
    action "graphify git hooks missing: ${missing_hooks% }" "$cmd_install_hooks"
  fi
  if [[ -n "$outdated_hooks" ]]; then
    action "graphify git hooks out of date: ${outdated_hooks% }" "$cmd_install_hooks"
  fi
  if [[ -n "$hook_status" && -z "$missing_hooks$outdated_hooks" ]]; then
    ok "graphify git hooks installed (code graph rebuilds after commit, checkout, merge, rebase)"
  fi

  lock="$graph_dir/.rebuild.lock"
  rebuild_running=false
  if [[ -f "$lock" ]] && kill -0 "$(head -1 "$lock" 2>/dev/null)" 2>/dev/null; then
    rebuild_running=true
    note "a background graph rebuild is running"
  fi

  if [[ ! -f "$graph" ]]; then
    action "no graph yet ($graph is missing)" "$cmd_update"
  else
    graph_time=$(mtime "$graph")
    if (( graph_time < last_commit )) && ! $rebuild_running; then
      action "code graph ($(when "$graph_time")) is older than the latest commit ($(when "$last_commit"))" "$cmd_update"
    else
      ok "code graph is up to date ($(when "$graph_time"))"
    fi

    log="${HOME}/.cache/graphify-rebuild.log"
    if [[ -f "$log" ]] && (( $(mtime "$log") > graph_time )) && tail -n 40 "$log" | grep -qE 'Traceback|[Ee]rror'; then
      note "the last background rebuild logged an error" "see $log"
    fi

    # The LLM step is the only one that extracts Markdown documents. It is optional and costs LLM
    # calls, so a missing or old run is a note, not an action.
    semantic_time=$(mtime "$graph_dir/.graphify_analysis.json")
    if (( semantic_time == 0 )); then
      note "documents have not been indexed (no LLM-based run yet; optional)" "$cmd_semantic"
    else
      # Count only files graphify indexes: .graphifyignore uses .gitignore syntax, so git can apply it.
      changed_docs=$(git log --since="@$semantic_time" --format= --name-only -- '*.md' 2>/dev/null | sort -u | while read -r f; do
        [[ -f "$f" ]] && echo "$f"
      done | { git -c core.excludesFile=.graphifyignore check-ignore --no-index --verbose --non-matching --stdin 2>/dev/null || true; } \
        | awk -F'\t' '$1 == "::" {n++} END {print n + 0}')
      if (( changed_docs > 0 )); then
        note "$changed_docs Markdown file(s) committed since the last LLM-based run ($(when "$semantic_time"))" "$cmd_semantic"
      else
        ok "documents indexed; no Markdown changes since the last LLM-based run ($(when "$semantic_time"))"
      fi
    fi

    unnamed=$(python3 -I - "$graph" "$graph_dir/.graphify_labels.json" 2>/dev/null <<'EOF'
import json, sys
graph = json.load(open(sys.argv[1]))
try:
    labels = json.load(open(sys.argv[2]))
except OSError:
    labels = {}
communities = {node.get("community") for node in graph.get("nodes", [])}
unnamed = sum(1 for c in communities if labels.get(str(c), f"Community {c}") == f"Community {c}")
print(unnamed, len(communities))
EOF
    )
    read -r unnamed total_communities <<< "${unnamed:-}"
    # Code-only rebuilds regroup communities and leave new ones unnamed, so unnamed communities are
    # expected until an LLM-based run names them.
    if [[ "${unnamed:-}" =~ ^[0-9]+$ && "${total_communities:-}" =~ ^[0-9]+$ ]]; then
      if (( unnamed > 0 )); then
        note "$unnamed of $total_communities communities have no name (named by the LLM-based run)" "$cmd_semantic"
      else
        ok "all $total_communities communities are named"
      fi
    fi

    wiki="$graph_dir/wiki/index.md"
    if [[ ! -f "$wiki" ]]; then
      action "the wiki has not been built" "$cmd_wiki"
    elif (( $(mtime "$wiki") < graph_time )); then
      action "the wiki ($(when "$(mtime "$wiki")")) is older than the graph" "$cmd_wiki"
    else
      ok "wiki is up to date"
    fi
  fi

  snapshots=$(find "$graph_dir" -maxdepth 1 -type d -name '20[0-9][0-9]-[0-9][0-9]-[0-9][0-9]' 2>/dev/null | wc -l)
  if (( snapshots > 0 )); then
    note "$snapshots dated backup folder(s) in $graph_dir/" "delete them if not needed: rm -r $graph_dir/20??-??-??"
  fi
fi

# --- repository setup ----------------------------------------------------------------------
section "Repository setup"
if [[ "$project" == "swedeb-api" ]]; then
  if [[ -x .venv/bin/python ]]; then
    ok "project .venv exists"
  else
    action "the project .venv is missing" "uv sync --extra dev"
  fi
else
  if [[ -d node_modules ]]; then
    ok "node_modules exists"
  else
    action "node_modules is missing" "pnpm install"
  fi
fi
hooks_dir=$(git rev-parse --git-path hooks)
if [[ -f "$hooks_dir/pre-commit" ]] && grep -q "pre-commit" "$hooks_dir/pre-commit"; then
  ok "pre-commit hook installed"
else
  action "pre-commit hook is not installed" "$cmd_install_hooks"
fi
if python3 -I scripts/dev/sync_claude_rules.py --check >/dev/null 2>&1; then
  ok ".claude/rules/ matches .github/instructions/"
else
  action ".claude/rules/ does not match .github/instructions/" "$cmd_claude_rules"
fi
dirty=$(git status --porcelain --untracked-files=no | wc -l)
branch=$(git branch --show-current)
if (( dirty > 0 )); then
  note "on ${branch:-detached HEAD} with $dirty uncommitted change(s) to tracked files"
else
  ok "on ${branch:-detached HEAD}, no uncommitted changes to tracked files"
fi

# --- branches and promotion ----------------------------------------------------------------
section "Branches (as of the last git fetch)"
ahead() { git rev-list --count "$1..$2" 2>/dev/null || echo "?"; }
# The promotion order is set per repository above. A branch missing from origin is skipped, and
# the branches on each side of it are compared directly.
promotion=()
missing=()
for b in "${promotion_order[@]}"; do
  if git rev-parse -q --verify "origin/$b" >/dev/null; then promotion+=("$b"); else missing+=("$b"); fi
done
if (( ${#missing[@]} > 0 )); then
  note "not found locally: ${missing[*]/#/origin/}" "git fetch origin (skip if the branch does not exist)"
fi
if (( ${#promotion[@]} > 1 )); then
  for (( i = 0; i < ${#promotion[@]} - 1; i++ )); do
    from=${promotion[$i]} to=${promotion[$((i + 1))]}
    # Promotions can rewrite commits (squash, rebase), so a commit missing from $to may already be
    # there as content. Report a promotion only when $from has commits not in $to and the files differ.
    n_commits=$(ahead "origin/$to" "origin/$from")
    n_files=$(git diff --name-only "origin/$to" "origin/$from" 2>/dev/null | wc -l)
    if [[ "$n_commits" == "0" ]]; then
      ok "$to contains everything in $from"
    elif (( n_files == 0 )); then
      ok "$to has the same files as $from"
    else
      note "$from has commits not in $to, and $n_files file(s) differ" "promote with a $from -> $to pull request when ready"
    fi
  done
  for b in "${promotion[@]}"; do
    if git rev-parse -q --verify "$b" >/dev/null && [[ "$(ahead "$b" "origin/$b")" != "0" ]]; then
      note "local $b is behind origin/$b" "git fetch origin $b:$b (or git pull on that branch)"
    fi
  done
fi

printf '\n%s%d action(s), %d note(s)%s\n' "$bold" "$actions" "$notes" "$reset"
if [[ "${STATUS_STRICT:-}" == "1" ]] && (( actions > 0 )); then
  exit 1
fi
exit 0
