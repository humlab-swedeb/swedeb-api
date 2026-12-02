# Cost-Based Admission and Routing for KWIC and N-Gram Queries

## Status

- Proposed feature / change request
- Scope: how the server classifies KWIC and N-gram queries by estimated cost at submission, and where it sends or rejects them
- Goal: cheap queries never wait behind an expensive one, and expensive queries use a bounded share of the host
- Split out of [Query Execution Architecture](./QUERY_EXECUTION_ARCHITECTURE/QUERY_EXECUTION_ARCHITECTURE.md) (former section 2). It replaces the single submit-time hit limit deferred to [#451](https://github.com/humlab-swedeb/swedeb-api/issues/451).

## Summary

Classify each query at submission from the existing DTM hit estimate. Run cheap N-gram queries on the current worker and expensive ones on a separate, bounded worker, so a search for a frequent word cannot hold up everyone else's searches. The most expensive queries are rejected only while the system is under heavy load, measured by how many tickets are waiting, and the client is told to try again later; otherwise they run on the expensive lane. Decide only after the queue-wait measurements in the parent proposal show that cheap queries wait behind expensive ones.

## Problem

These facts were verified against the code on `dev` on 2026-12-02, unless they are marked as assumptions.

- **The server admits every query.** `/kwic/estimate` and `/ngrams/estimate` return a DTM-based hit estimate that respects the metadata filters, but only the frontend uses it: it highlights estimates of 10,000 hits or more. The submit routes do not read it.
- **The pending limit counts tickets, not cost.** `cache.max_pending_jobs: 8` limits how many tickets are pending, however expensive each is.
- **N-gram tickets run one at a time.** The N-gram worker consumes the `ngrams` queue with `--pool=solo --concurrency=1`. While it runs a search for a frequent word (`och` at width 3 takes about 110 s on production), every other N-gram ticket waits. On 2026-11-29, before containment, a 3-second ticket waited about 18 minutes behind a 1079-second one. How often this happens now has not been measured.
- **KWIC has the same shape.** The `multiprocessing` worker that runs KWIC tickets is also a single solo worker. Whether expensive KWIC queries delay cheap ones is not measured.

## Scope

- Cost classes from the DTM estimate, including a rule for phrase queries.
- A bounded expensive lane for N-gram queries.
- Load-dependent rejection of the most expensive queries.
- Telling the client which class a query landed in.

## Non-Goals

- Making queries cheaper, result reuse, the host resource budget and fair scheduling within a lane. These are in [Query Execution Architecture](./QUERY_EXECUTION_ARCHITECTURE/QUERY_EXECUTION_ARCHITECTURE.md).
- A KWIC expensive lane, until measurements show KWIC needs one. The same design applies.
- Changing query results or ticket contracts for accepted queries.
- Frontend redesign beyond showing the class and rejection messages.

## Proposed Design

### Cost classes

At submission, before a ticket is created, estimate the query's hits with the same service method that serves `/ngrams/estimate` and place it in a class:

- **cheap**: below `expensive_hit_threshold`; dispatched as now;
- **expensive**: at or above it; dispatched to the expensive lane;
- **too expensive**: at or above `reject_hit_threshold`; dispatched to the expensive lane like an expensive query, except under heavy load, when it is rejected (see below).

The estimate counts single tokens only. For a phrase, use the rarest token's estimate as an upper bound. When no estimate is available, for example for a word outside the DTM vocabulary or a regex, treat the query as expensive, so an unknown cost cannot block the cheap lane. Set the thresholds from measured costs. The configuration keys are proposed names; they do not exist yet.

### Bounded expensive lane

- Add an expensive N-gram queue next to `celery.ngrams_queue` and choose between them where the N-gram router dispatches the ticket.
- Run a second N-gram worker that consumes only that queue, with Celery concurrency 1, a prefetch of one, the existing stall timeout and hard ceiling, and its own process count, set through a `PYRIKSPROT_` environment override.
- Limit how many expensive tickets may be pending. Above the limit, reject new expensive submissions with HTTP 429 and `Retry-After`, as `max_pending_jobs` already does.

One expensive ticket runs at a time, with a fixed number of processes, and the queue in front of it is bounded. Cheap tickets keep the existing worker to themselves.

### Rejection only under heavy load

A query's cost alone never gets it rejected. A too-expensive query is rejected only while the system is under heavy load:

- **Heavy load** means the number of tickets waiting in the expensive lane, queued or not yet started, is at or above `heavy_load_pending`. Read it from the shared ticket state, which already counts pending tickets globally, or from the length of the lane's broker queue. `heavy_load_pending` is below the lane's pending limit, so load is shed from the most expensive queries first.
- **Response:** HTTP 429 with `Retry-After` and a message that the service is busy, that the search can be retried later, and that narrowing it, for example with a year range or a speaker filter, lets it run now. No ticket is created.
- **Normal load:** the query runs on the expensive lane like any expensive query.

Leaving `reject_hit_threshold` unset turns this off. Set it, and `heavy_load_pending`, from measured costs and queue waits.

### Client response

Add the cost class to the ticket-accepted response, so the frontend can tell the user that a large search is queued and may take minutes. Existing fields stay unchanged.

## Alternatives Considered

### A single submit-time hit limit ([#451](https://github.com/humlab-swedeb/swedeb-api/issues/451))

It protects the service by rejecting searches that users can run today, even when the service is idle. A bounded lane keeps those searches working, and load-dependent rejection only turns them away while they would wait anyway.

### Priority on one queue

Celery priorities only reorder waiting messages. With one solo worker, a running expensive ticket still blocks everything behind it.

### A fair scheduler that interleaves shards from several tickets

It also lets expensive tickets share the lane. It is far more complex and is decided separately, from measurements, in section 7 of the parent proposal. Two lanes are the simple form and come first.

### No routing; rely on faster execution

Faster execution shortens every ticket, but a frequent word still costs minutes more than a rare one. The two complement each other.

## Risks And Tradeoffs

- **Threshold tuning.** Too low, and the expensive lane becomes the normal lane; too high, and an expensive query still blocks the cheap lane.
- **Estimate accuracy.** The estimate counts hits, not n-gram work: wide windows, phrases and regex queries cost more or less than it suggests.
- **Memory.** Another worker container. The N-gram worker used about 4.7 GB at rest on production. Both lanes' children must fit in the host budget next to the KWIC pool.
- **Waiting within the lane.** Expensive tickets still queue behind each other. The pending limit bounds how long.
- **Rejections.** Under heavy load, some searches that work today are turned away. The response must say that it is temporary, when to retry, and how to narrow the search. Whether a search is accepted then depends on other users' activity, which users cannot see.
- **Load signal.** A pending count read at submission can change before the ticket starts. Over- or under-shedding by one ticket is acceptable; the lane's pending limit stays the hard bound.

## Testing And Validation

- Queries just below and above each threshold land in the expected class; phrase and no-estimate queries follow the agreed rules.
- Expensive tickets are dispatched to the expensive queue and cheap ones to the existing queue.
- With the expensive lane busy, a cheap N-gram ticket starts and completes without waiting for it (worker-backed test).
- Above the pending limit, expensive submissions get 429 with `Retry-After` and leave no ticket behind.
- Under heavy load, a too-expensive submission gets 429 with `Retry-After` and leaves no ticket behind; below `heavy_load_pending`, the same submission is accepted on the expensive lane.
- Results for accepted queries are unchanged.

## Acceptance Criteria

- `P-AC-1`: Every N-gram submission is assigned a cost class before a ticket is created, from the DTM estimate and the agreed phrase and no-estimate rules.
- `P-AC-2`: Expensive N-gram tickets run on a separate worker with its own process cap, and a cheap ticket submitted while an expensive one runs starts without waiting for it.
- `P-AC-3`: The number of pending expensive tickets is limited, and submissions above the limit get HTTP 429 with `Retry-After`.
- `P-AC-4`: A too-expensive query is rejected with HTTP 429 and `Retry-After`, before any ticket is created, only while the expensive lane has at least `heavy_load_pending` waiting tickets; otherwise it is accepted. With no `reject_hit_threshold` configured, no query is rejected for its cost.
- `P-AC-5`: The ticket-accepted response states the cost class, and accepted queries return the same results as before.

## Planning Handoff

- **Confirmed decisions:** classify from the existing DTM estimate; a bounded expensive lane for N-gram first; too-expensive queries rejected only under heavy load, as a temporary 429; replaces #451.
- **Prerequisite:** queue-wait measurements under representative load (parent proposal, section 7) show cheap N-gram tickets waiting behind expensive ones.
- **Constraints to preserve:** ticket contracts and result semantics for accepted queries; the API and workers share the broker and the ticket-artifact volume; new configuration keys go in `config/config.yml`, `tests/templates/config.yml.jinja` and `tests/config.yml`.
- **Expected validation:** class boundaries, routing, a cheap ticket completing while the lane is busy, the pending limit, rejection only under heavy load, and unchanged results.

## Open Questions

1. What are the expensive and too-expensive hit thresholds, and the `heavy_load_pending` level? Resolve from measured costs and queue waits before implementation.
2. Should heavy load also count the cheap lane, or host CPU, rather than only the expensive lane's waiting tickets? Resolve from the queue-wait measurements.
3. Should the expensive lane's process count be lower than the cheap lane's, and how do both fit in the host budget? Resolve with the host budget in the parent proposal.
4. Does KWIC need its own expensive lane? Resolve from KWIC queue-wait measurements.

## Final Recommendation

Measure queue waits first. If cheap N-gram searches wait behind expensive ones, classify submissions by their DTM estimate and give expensive N-gram tickets their own bounded worker, with a pending limit. Reject the most expensive queries only while that lane is under heavy load, and tell users to retry later or narrow the search.
