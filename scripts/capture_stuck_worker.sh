#!/usr/bin/env bash
# Capture diagnostics for a stuck Celery ticket worker before it is restarted.
#
# Read-only: it inspects containers, processes, Redis queues and logs, and writes
# everything to a timestamped folder. It never restarts or changes anything.
# Run it on the production host as the service user. Steps that need root
# (kernel log, py-spy) use sudo and are skipped if sudo is not available.
#
# Usage:
#   scripts/capture_stuck_worker.sh [output-dir]
#
# Environment overrides (defaults are found by name pattern):
#   WORKER_CONTAINER  ticket worker container   (default: *multiprocessing-worker*)
#   API_CONTAINER     API container             (default: swedeb-api*)
#   REDIS_CONTAINER   Redis container           (default: swedeb-redis*)
#   SINCE             log window for journalctl (default: -6h)
#   QUEUES            Redis queues to measure   (default: "multiprocessing celery")
#   PY_SPY_WHEEL      py-spy wheel to extract the binary from
#                     (default: newest py_spy-*.whl in the script folder, the
#                     current folder, $HOME or $HOME/Downloads)
#
# py-spy: if `py-spy` is on PATH it is used. Otherwise the binary is extracted
# from the wheel into a temporary folder; nothing is installed.

set -u

SINCE="${SINCE:--6h}"
QUEUES="${QUEUES:-multiprocessing celery}"
OUT="${1:-$HOME/stuck-worker-$(date +%Y%m%d-%H%M%S)}"
mkdir -p "$OUT"

find_container() {
    podman ps -a --format '{{.Names}}' | grep -E "$1" | head -n 1
}

WORKER_CONTAINER="${WORKER_CONTAINER:-$(find_container 'multiprocessing-worker')}"
API_CONTAINER="${API_CONTAINER:-$(find_container '^swedeb-api')}"
REDIS_CONTAINER="${REDIS_CONTAINER:-$(find_container '^swedeb-redis')}"

have_sudo=false
if sudo -n true 2>/dev/null || sudo -v; then
    have_sudo=true
fi

# Finds a py-spy binary on PATH, or extracts it from a wheel. Prints its path.
resolve_py_spy() {
    if command -v py-spy >/dev/null 2>&1; then
        command -v py-spy
        return 0
    fi
    local wheel="${PY_SPY_WHEEL:-}"
    if [[ -z "$wheel" ]]; then
        local script_dir
        script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
        wheel=$(ls -t "$script_dir"/py_spy-*.whl ./py_spy-*.whl "$HOME"/py_spy-*.whl \
            "$HOME"/Downloads/py_spy-*.whl 2>/dev/null | head -n 1)
    fi
    [[ -n "$wheel" && -f "$wheel" ]] || return 1
    local dir
    dir="$(mktemp -d)"
    python3 - "$wheel" "$dir" <<'PY' || return 1
import sys, zipfile
wheel, dest = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(wheel) as zf:
    member = next(n for n in zf.namelist() if n.endswith(".data/scripts/py-spy"))
    with zf.open(member) as src, open(f"{dest}/py-spy", "wb") as dst:
        dst.write(src.read())
PY
    chmod +x "$dir/py-spy"
    echo "$dir/py-spy"
}

PY_SPY="$(resolve_py_spy || true)"

# Runs a command, writes its output to <file>, and keeps going on failure.
capture() {
    local file="$1"
    shift
    echo "==> $file"
    {
        echo "\$ $*"
        echo "# $(date -Is)"
        "$@" 2>&1
        echo "# exit: $?"
    } >"$OUT/$file"
}

{
    echo "captured: $(date -Is)"
    echo "host: $(hostname)"
    echo "worker container: ${WORKER_CONTAINER:-<not found>}"
    echo "api container: ${API_CONTAINER:-<not found>}"
    echo "redis container: ${REDIS_CONTAINER:-<not found>}"
    echo "log window: $SINCE"
    echo "sudo: $have_sudo"
    echo "py-spy: ${PY_SPY:-<not found>}"
} >"$OUT/00-summary.txt"
cat "$OUT/00-summary.txt"

# 1. Kernel OOM kills: the first question for a hung pool.
if $have_sudo; then
    capture 01-kernel-oom.txt bash -c "sudo journalctl -k --since '$SINCE' --no-pager | grep -iE 'oom|killed process' || echo 'no OOM entries'"
else
    echo "skipped: needs sudo" >"$OUT/01-kernel-oom.txt"
fi

# 2. Container status and uptime: did the API or a worker restart?
capture 02-containers.txt podman ps -a --format '{{.Names}}\t{{.Status}}\t{{.CreatedAt}}'
capture 03-stats.txt podman stats --no-stream --all
capture 04-host-memory.txt bash -c "free -h; echo; uptime"

# 3. Worker process tree: parent alive, number of children, memory and age of each.
if [[ -n "${WORKER_CONTAINER:-}" ]]; then
    capture 05-worker-processes.txt podman top "$WORKER_CONTAINER" pid ppid hpid rss etime state args
    capture 06-worker-inspect.txt podman inspect --format \
        '{{.State.Status}} started={{.State.StartedAt}} restarts={{.RestartCount}} oomkilled={{.State.OOMKilled}}' \
        "$WORKER_CONTAINER"

    # 4. py-spy dump for every Python process in the worker (host PIDs).
    hpids=$(podman top "$WORKER_CONTAINER" hpid args 2>/dev/null | awk 'NR>1 && /python|celery/ {print $1}')
    if $have_sudo && [[ -n "$PY_SPY" ]]; then
        for hpid in $hpids; do
            capture "07-py-spy-$hpid.txt" sudo "$PY_SPY" dump --pid "$hpid"
        done
    else
        echo "skipped: needs sudo and py-spy (on PATH or PY_SPY_WHEEL). Host PIDs: $hpids" \
            >"$OUT/07-py-spy-skipped.txt"
    fi

    # 5. Worker log.
    capture 08-worker-log.txt podman logs --timestamps --since "${SINCE#-}" "$WORKER_CONTAINER"
fi

if [[ -n "${API_CONTAINER:-}" ]]; then
    capture 09-api-inspect.txt podman inspect --format \
        '{{.State.Status}} started={{.State.StartedAt}} restarts={{.RestartCount}} oomkilled={{.State.OOMKilled}}' \
        "$API_CONTAINER"
    capture 10-api-log.txt bash -c "podman logs --timestamps --since '${SINCE#-}' '$API_CONTAINER' 2>&1 | tail -n 2000"
fi

# 6. Redis: waiting messages per queue, and messages reserved but not acknowledged.
if [[ -n "${REDIS_CONTAINER:-}" ]]; then
    for queue in $QUEUES; do
        capture "11-redis-llen-$queue.txt" podman exec "$REDIS_CONTAINER" redis-cli LLEN "$queue"
    done
    capture 12-redis-unacked.txt podman exec "$REDIS_CONTAINER" redis-cli HLEN unacked
fi

# 7. Systemd view of the services.
capture 13-systemd.txt bash -c "systemctl --user list-units --all --no-pager | grep -iE 'swedeb|worker|redis'"

echo
echo "Done. Output in: $OUT"
echo "Restore service afterwards with: systemctl --user restart multiprocessing-worker.service"
