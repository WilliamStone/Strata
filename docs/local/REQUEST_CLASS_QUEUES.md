# Request-work classes and configurable queues (local design)

Status: proposed; primary user objective. No production scheduler change yet.

## What must be classified

Classify by expected work this request adds, principally uncached prefill tokens,
not by HTTP character count, context-window size or total prompt length. A long
conversation that matches a long prefix can be a short job. Output budget and
current cache residency may be additional inputs, but must be named separately
from the work estimate.

The engine is authoritative about reusable prefixes across GPU/RAM snapshots and
SSD. The server's token list and `slot_held` mirror are useful, but cannot see
every resident checkpoint. Therefore the minimum complete design is a
non-mutating engine query: give a token sequence, get `{total, reusable, work,
basis, confidence}` for a candidate slot without admitting it or changing LRU.
Where that is not available, a server estimate is allowed as a temporary
fallback; it must be labelled estimated and its known undercount of persistent
cache reuse must be visible in metrics. Picking a class from a post-admission
reuse report is too late.

## Scheduling model

There are N physical engine batch slots, owned by the existing server. A class
names a bounded queue and an allowed set of slots. The class assignment uses
configurable work thresholds; output length/limits are separate optional rules.
Config is validated at start: every request gets exactly one class, every class
has a non-empty slot set, and fallback behavior is explicit.

Example shape (names/values are a starting policy, not final defaults):

```json
{
  "request_queues": {
    "enabled": true,
    "metric": "uncached_prompt_tokens",
    "classes": [
      {"name": "interactive", "max_work": 2048, "slots": [0]},
      {"name": "bulk", "min_work": 2049, "slots": [1, 2, 3], "max_wait_s": 60}
    ],
    "age_to_front": true,
    "borrow_idle_slots": true
  }
}
```

The special value `-1` for a maximum and omissions define half-open classes; a
catch-all rule is required. Slots can be exclusive or capacity-shared as an
explicit policy. Hard partition is the predictable baseline. Optional borrowing
lets a class use another class's idle slot after a configurable delay, but must
return it when the owner wakes. Weighted quotas, if added, use deficit round
robin within each bounded worker/queue, not a global priority that can starve.

Within a queue default to arrival order; shortest-work-first is optional and
needs aging. `max_wait_s` promotes or widens eligible slots rather than changing
the user's class. Report each promotion. Bound queue count/length; reject or
leave the existing queue mechanism when full rather than silently moving work.

## Integrating with the current server

Today `STRATA_ADMIT_SHORT_FIRST` only orders new requests competing for the
single set of control lines, by raw prompt length; it neither reserves slots
nor measures uncached work. Reuse the existing admission lock/conditions and
slot ownership bookkeeping rather than adding another dispatcher racing it.

Required path for a request: tokenize -> query work estimate -> enqueue in its
class -> when eligible, take control lines and reserve an allowed free slot ->
read/execute -> release slot -> wake eligible owners/waiters. The class must be
captured with the waiter; retries and yields must not reclassify by a different
metric or steal another class's reserved slot. Pure decode continuations already
hold a slot and stay on it. Cancellation, engine restart and wait deadlines
remove the waiter and wake potential borrowers.

A queue that cannot run yet must not hold the global control lines. Only the
selected job takes them. A slot busy with another class is not free; borrowing
must be atomically recorded so the owner cannot be admitted into a stolen slot.
Existing coalesced pre-slot requests need an explicit owner/class and are never
silently reassigned. Keep single-request behavior unchanged.

## API, observability and tests

Expose effective config, queued/running counts, estimated work distribution,
queue wait, promotion/borrow count and slot utilisation per class. A dry-run
route endpoint may report class/estimate/slots without enqueueing. Config is
startup-validated; live changes, if supported later, are generation-numbered and
never reclassify queued entries.

Deterministic tests with a fake engine/clock cover: long prompt with large cached
prefix is short; no reuse is long; persistence-only hit is not missed when the
engine estimator is active; class boundaries; slot reservation races; short
flood cannot starve long beyond its policy; borrow is returned; cancellation and
engine restart; retry does not duplicate entries; no policy regression to plain
`--parallel` when disabled. Then measure latency percentiles and throughput on
the idle Windows engine; do not claim a speedup before those runs.


## Implemented slice (2026-12-23)

`terminal/serve/request_queues.py` is a validated, opt-in startup policy.
The server reads it from the run config's `request_queues` object after the
engine has reported its batch slots. Omitted, disabled, or every existing
config without the key leaves the original scheduler, solo path and
`STRATA_ADMIT_SHORT_FIRST` behavior unchanged. An enabled invalid config is a
startup error rather than a silent fallback.

Example:

```json
"request_queues": {
  "enabled": true,
  "metric": "uncached_prompt_tokens",
  "classes": [
    {"name": "interactive", "min_work": 0, "max_work": 2048, "slots": [0]},
    {"name": "bulk", "min_work": 2049, "max_work": null, "slots": [1, 2, 3]}
  ]
}
```

Classes are inclusive integer work ranges partitioning `0..infinity`; every
physical slot belongs to exactly one class. `uncached_prompt_tokens` is
`len(prompt) - reusable_prefix`, not the raw prompt length. The present
server hook estimates the reusable prefix from complete streams held in its
own slots (`_request_queue_class`). The model records it as an estimate; it
does not credit checkpoints, parked conversations outside slots, or the SSD
tier. Work from an active decode is also not included yet. Engine-authoritative
work reporting is still required for accurate queue assignment with persistent
cache hits.

When enabled, `pick_slot` considers only free slots owned by the class, and
the solo path is allowed only if slot 0 belongs to that class. A request whose
class slots are all busy waits and gives back the global control lines. This
is the hard-partition baseline: no borrowing, bounded queues, class-captured
wait entries, weighted service, metrics or cache-tier integration are claimed.
The class is now captured once when the request acquires control; slot-mirror
changes, yields and retries do not reclassify it. Replacing the conservative
estimate with the engine work query remains the next implementation step. Do not describe this
slice as a complete scheduling/cache system or claim a performance gain yet.
