#!/usr/bin/env bash
# Run the Phase 1 deployment checks (V-15 in
# docs/proposals/done/NGRAM_KWIC_WORKER_ISOLATION/NGRAM_KWIC_WORKER_ISOLATION_PHASE_1_TASK_PLAN.md)
# against a deployed stack, using curl for the API and podman for the containers.
#
# Run it on the host as the service user, when no other tickets are running. It submits
# two large N-gram tickets and one KWIC ticket, and kills one shard child of the first
# N-gram ticket on purpose. The second N-gram ticket is left running when the script ends.
#
# Steps:
#   1. Submit N-gram ticket A and wait until it is partial.
#   2. Wait for A's first partial aggregate with two pages, then page through it (#442):
#      pages read at one aggregate version are sorted and do not overlap.
#   3. Submit a KWIC ticket; it reaches ready while A is still running (PH1-AC-3).
#   4. Submit N-gram ticket B while A runs; it stays queued in Redis (prefetch of one).
#   5. The worker runs podman's init (catatonit, shown as /run/podman-init) as PID 1 and at
#      most NUM_PROCESSES shard children (PH1-AC-2).
#   6. Kill one shard child of A; A reaches error within KILL_TIMEOUT and the worker
#      starts B (PH1-AC-4).
# The task plan kills a child of a third ticket; killing A's child after step 5 covers the
# same criterion without waiting for A to finish.
#
# Usage:
#   scripts/verify_ngram_isolation.sh [log-file]
#
# Environment overrides:
#   API_URL           API base URL                  (default: http://127.0.0.1:8198)
#   NGRAM_CONTAINER   N-gram worker container       (default: swedeb-ngrams-worker)
#   REDIS_CONTAINER   Redis container               (default: swedeb-redis)
#   NGRAM_QUEUE       N-gram Celery queue           (default: ngrams)
#   NUM_PROCESSES     ngrams.num_processes          (default: 8)
#   NGRAM_SEARCH_A    first N-gram search           (default: och)
#   NGRAM_SEARCH_B    second N-gram search          (default: att)
#   KWIC_SEARCH       KWIC search                   (default: demokrati)
#   PARTIAL_TIMEOUT   seconds for A to become partial (default: 300)
#   KWIC_TIMEOUT      seconds for KWIC to be ready    (default: 600)
#   KILL_TIMEOUT      seconds for A to reach error    (default: 30)
#   NEXT_TIMEOUT      seconds for B to start          (default: 120)
#
# Exit status: the number of failed checks.

set -u

API_URL="${API_URL:-http://127.0.0.1:8198}"
NGRAM_CONTAINER="${NGRAM_CONTAINER:-swedeb-ngrams-worker}"
REDIS_CONTAINER="${REDIS_CONTAINER:-swedeb-redis}"
NGRAM_QUEUE="${NGRAM_QUEUE:-ngrams}"
NUM_PROCESSES="${NUM_PROCESSES:-8}"
NGRAM_SEARCH_A="${NGRAM_SEARCH_A:-och}"
NGRAM_SEARCH_B="${NGRAM_SEARCH_B:-att}"
KWIC_SEARCH="${KWIC_SEARCH:-demokrati}"
PARTIAL_TIMEOUT="${PARTIAL_TIMEOUT:-300}"
KWIC_TIMEOUT="${KWIC_TIMEOUT:-600}"
KILL_TIMEOUT="${KILL_TIMEOUT:-30}"
NEXT_TIMEOUT="${NEXT_TIMEOUT:-120}"
LOG="${1:-$HOME/verify-ngram-isolation-$(date +%Y%m%d-%H%M%S).log}"

TOOLS="$API_URL/v1/tools"
FAILURES=0
MAX_CHILDREN=0

exec > >(tee -a "$LOG") 2>&1

log() { printf '%s %s\n' "$(date +%H:%M:%S)" "$*"; }
pass() { log "PASS: $*"; }
fail() { log "FAIL: $*"; FAILURES=$((FAILURES + 1)); }
die() { log "ABORT: $*"; log "log: $LOG"; exit 100; }

# Prints the value of top-level JSON field $2 in the compact JSON $1, without quotes.
json_field() {
    printf '%s' "$1" | grep -o "\"$2\":[^,}]*" | head -n 1 | sed -e "s/^\"$2\"://" -e 's/^"//' -e 's/"$//'
}

post_json() {
    curl -sS --fail-with-body -X POST -H 'Content-Type: application/json' -d "$2" "$TOOLS/$1"
}

status_of() {
    json_field "$(curl -sS "$TOOLS/$1/status/$2")" status
}

# Prints "pid ppid args" for every process in the N-gram worker container.
worker_processes() {
    podman top "$NGRAM_CONTAINER" pid ppid args | awk 'NR > 1'
}

# Prints the PIDs of shard children. The Celery worker is the child of PID 1, the fork
# server is the Celery worker's child running multiprocessing.forkserver, and shard
# children are the fork server's children (they share its command line).
shard_children() {
    worker_processes | awk '
        { pid[NR] = $1; ppid[NR] = $2; line[NR] = $0; if ($2 == 1) celery = $1 }
        END {
            for (r in pid) if (ppid[r] == celery && line[r] ~ /multiprocessing\.forkserver/) fs = pid[r]
            if (fs == "") exit
            for (r in pid) if (ppid[r] == fs) print pid[r]
        }'
}

sample_children() {
    local n
    n=$(shard_children | wc -l)
    [ "$n" -gt "$MAX_CHILDREN" ] && MAX_CHILDREN=$n
}

queue_length() {
    podman exec "$REDIS_CONTAINER" redis-cli LLEN "$NGRAM_QUEUE" | tr -d '[:space:]'
}

# Polls ticket $2 of tool $1 until its status is one of $3 (space-separated) or $4 seconds pass.
# Sets st to the last status and fails on timeout. Samples the shard-child count on every
# poll, so it must not run in a subshell.
wait_for_status() {
    local tool=$1 id=$2 wanted=$3 timeout=$4 start
    start=$(date +%s)
    while :; do
        st=$(status_of "$tool" "$id")
        sample_children
        case " $wanted " in *" $st "*) return 0 ;; esac
        if [ $(($(date +%s) - start)) -ge "$timeout" ]; then return 1; fi
        sleep 2
    done
}

ngram_body() {
    printf '{"search":"%s","width":3,"target":"word","mode":"sliding","filters":{}}' "$1"
}

# --- Preflight -------------------------------------------------------------------------

log "V-15 deployment checks against $API_URL; log: $LOG"
for c in "$NGRAM_CONTAINER" "$REDIS_CONTAINER"; do
    podman container exists "$c" || die "container $c not found"
done
code=$(curl -sS -o /dev/null -w '%{http_code}' "$TOOLS/ngrams/status/does-not-exist") \
    || die "API not reachable at $API_URL"
[ "$code" = 404 ] || die "expected 404 for an unknown ticket, got $code"
[ "$(queue_length)" = 0 ] || die "queue $NGRAM_QUEUE is not empty; run when no tickets are queued"
[ -z "$(shard_children)" ] || die "$NGRAM_CONTAINER already has shard children; run when idle"

# --- 1. N-gram ticket A ----------------------------------------------------------------

resp=$(post_json ngrams/query "$(ngram_body "$NGRAM_SEARCH_A")") || die "submit A failed: $resp"
A=$(json_field "$resp" ticket_id)
log "submitted N-gram A ($NGRAM_SEARCH_A): $A"
wait_for_status ngrams "$A" "partial ready error" "$PARTIAL_TIMEOUT" \
    || die "A not partial after ${PARTIAL_TIMEOUT}s (status $st)"
[ "$st" = partial ] || die "A reached $st before the checks could run; use a larger NGRAM_SEARCH_A"
log "A is partial"

# --- 2. Paging a partial ticket (#442) -------------------------------------------------

# A ticket turns partial before its first aggregate is written; until then page 1 is empty
# (aggregate_version 0) and page 2 is out of range. Wait for an aggregate with two pages.
page() { curl -sS "$TOOLS/ngrams/page/$A?page=$1&page_size=50&sort_by=window_count&sort_order=desc"; }
page_start=$(date +%s)
v1=0; v2=; tp=0
while :; do
    p1=$(page 1)
    v1=$(json_field "$p1" aggregate_version); tp=$(json_field "$p1" total_pages)
    if [ "${v1:-0}" -ge 1 ] && [ "${tp:-0}" -ge 2 ]; then
        p2=$(page 2); v2=$(json_field "$p2" aggregate_version)
        [ "$v1" = "$v2" ] && break
    fi
    [ "$(json_field "$p1" status)" = partial ] || break
    [ $(($(date +%s) - page_start)) -ge "$PARTIAL_TIMEOUT" ] && break
    sleep 2
done
if [ "$(json_field "$p1" status)" != partial ]; then
    fail "#442: A has no partial page: $(printf '%s' "$p1" | head -c 300)"
elif [ "${v1:-0}" -lt 1 ] || [ "${tp:-0}" -lt 2 ]; then
    fail "#442: no partial aggregate with two pages after ${PARTIAL_TIMEOUT}s (version ${v1:-?}, pages ${tp:-?})"
elif [ "$v1" != "$v2" ]; then
    fail "#442: could not read two pages at the same aggregate version ($v1, $v2)"
else
    log "#442: read pages 1 and 2 at aggregate version $v1 ($tp pages) after $(($(date +%s) - page_start))s"
    counts=$(printf '%s\n%s' "$p1" "$p2" | grep -o '"count":[0-9]*' | cut -d: -f2)
    overlap=$(comm -12 \
        <(printf '%s' "$p1" | grep -o '"ngram":"[^"]*"' | sort) \
        <(printf '%s' "$p2" | grep -o '"ngram":"[^"]*"' | sort) | wc -l)
    if ! printf '%s\n' "$counts" | sort -n -r -c 2>/dev/null; then
        fail "#442: pages 1 and 2 at version $v1 are not sorted by count"
    elif [ "$overlap" -ne 0 ]; then
        fail "#442: pages 1 and 2 at version $v1 share $overlap n-grams"
    else
        pass "#442: pages 1 and 2 of partial A at version $v1 are sorted and disjoint"
    fi
fi

# --- 3. KWIC while A runs (PH1-AC-3) ---------------------------------------------------

kwic_body=$(printf '{"search":"%s","lemmatized":false,"words_before":2,"words_after":2,"filters":{}}' "$KWIC_SEARCH")
resp=$(post_json kwic/query "$kwic_body") || die "submit KWIC failed: $resp"
K=$(json_field "$resp" ticket_id)
k_start=$(date +%s)
log "submitted KWIC ($KWIC_SEARCH): $K"
if wait_for_status kwic "$K" "ready error" "$KWIC_TIMEOUT"; then
    a_st=$(status_of ngrams "$A")
    if [ "$st" = ready ] && [ "$a_st" != ready ]; then
        pass "KWIC ready after $(($(date +%s) - k_start))s while A is $a_st"
    else
        fail "KWIC ended $st with A $a_st"
    fi
else
    fail "KWIC not ready after ${KWIC_TIMEOUT}s (status $st, A $(status_of ngrams "$A"))"
fi

# --- 4. A second N-gram ticket stays queued (prefetch of one) --------------------------

resp=$(post_json ngrams/query "$(ngram_body "$NGRAM_SEARCH_B")") || die "submit B failed: $resp"
B=$(json_field "$resp" ticket_id)
log "submitted N-gram B ($NGRAM_SEARCH_B): $B"
sleep 5
len=$(queue_length); b_st=$(status_of ngrams "$B"); a_st=$(status_of ngrams "$A")
if [ "$a_st" != partial ]; then
    fail "A is $a_st, not partial, so the queue check is not meaningful"
elif [ "$len" = 1 ] && [ "$b_st" = pending ]; then
    pass "B is queued: LLEN $NGRAM_QUEUE = 1, B pending while A runs"
else
    fail "expected LLEN $NGRAM_QUEUE = 1 and B pending, got LLEN $len and B $b_st"
fi

# --- 5. Process layout (PH1-AC-2) ------------------------------------------------------

sample_children
pid1=$(worker_processes | awk '$1 == 1')
log "PID 1: $pid1"
# RunInit=true runs podman's init (catatonit) as PID 1, shown as /run/podman-init.
case "$pid1" in
    *catatonit* | */run/podman-init*) pass "PID 1 is the podman init (catatonit)" ;;
    *) fail "PID 1 is not the podman init" ;;
esac
if [ "$MAX_CHILDREN" -ge 1 ] && [ "$MAX_CHILDREN" -le "$NUM_PROCESSES" ]; then
    pass "at most $MAX_CHILDREN shard children seen (limit $NUM_PROCESSES)"
else
    fail "max shard children seen: $MAX_CHILDREN (limit $NUM_PROCESSES)"
fi
log "worker processes:"
worker_processes | sed 's/^/    /'

# --- 6. Killed child (PH1-AC-4) --------------------------------------------------------

victim=$(shard_children | head -n 1)
if [ -z "$victim" ] || [ "$(status_of ngrams "$A")" != partial ]; then
    fail "no shard child of A to kill (A is $(status_of ngrams "$A"))"
else
    log "killing shard child $victim of A"
    podman exec "$NGRAM_CONTAINER" sh -c "kill -9 $victim"
    kill_start=$(date +%s)
    if wait_for_status ngrams "$A" "error ready" "$KILL_TIMEOUT" && [ "$st" = error ]; then
        pass "A reached error $(($(date +%s) - kill_start))s after the kill: $(json_field "$(curl -sS "$TOOLS/ngrams/status/$A")" error)"
    else
        fail "A is $st ${KILL_TIMEOUT}s after the kill"
    fi
    if wait_for_status ngrams "$B" "partial ready error" "$NEXT_TIMEOUT" && [ "$st" != error ]; then
        pass "the worker took B after A failed (B is $st, LLEN $NGRAM_QUEUE = $(queue_length))"
    else
        fail "B is $st ${NEXT_TIMEOUT}s after A failed"
    fi
fi

# --- Summary ---------------------------------------------------------------------------

log "tickets: A=$A KWIC=$K B=$B (B is left running)"
if [ "$FAILURES" -eq 0 ]; then log "all checks passed"; else log "$FAILURES check(s) failed"; fi
log "log: $LOG"
exit "$FAILURES"
