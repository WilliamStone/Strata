# Configurable RAM + SSD cache policy (local design)

Status: proposed; default off. Builds on upstream spill primitives; does not
replace checkpoint correctness or the request scheduler.

## Objective and types

The existing SSD spill is a pressure overflow: write an image when RAM evicts it
and decide by a reread-versus-copy cost test. The local policy makes the SSD an
independent tier and decides what is worth keeping/writing across restarts.

Separate what changes with every token from what is immutable history:

- **active tip**: the live conversation, owned by execution; never policy-evicted;
- **sealed tip**: immutable recent end snapshot, expensive to recreate and likely
  to be continued; keep several generations in RAM when possible and write them
  in the background;
- **ordinary checkpoint**: interior history, useful but normally replaceable by
  a closer/newer persistent point.

The unit for all three is a whole cross-stage snapshot, identified stably without
using a pointer or an ephemeral file number.

## State and invariants

Each entry has one state: RAM only, RAM+SSD, writing-to-SSD, SSD only, or failed
write. Transitions are serialized by the policy owner. Only successful atomic
writes may create SSD residency. RAM eviction requires a verified SSD resident
unless the entry is ordinary history explicitly eligible for discard. Active
state is never removed. A completed SSD copy is immutable; a newer snapshot
with different identity is a new generation, never an overwrite.

Cache identity must include model/config/layout, conversation lineage and token
depth. File names, marks and statistics are not trusted as evidence that a file
is valid: restore goes through the full multi-stage reader validation.

## Decision inputs

No policy action should be triggered only by a guessed TTL. Keep the following
observations per entry:

- token depth and exact bytes by stage, including checkpoint/KV share;
- creation/sealing time, last successful hit, hit count and last use path;
- a measured or conservatively bounded avoided prefill cost, and write/read
  throughput already observed by upstream `SpillCost`;
- class (active is not a candidate), any pending async write, persistence state.

Evict the lowest expected benefit per reserved byte among eligible entries,
using aging so unused entries eventually lose. TTL is an upper bound/aging
term, not the only protection. Recently sealed tips receive an initial boost,
not eternal protection. Hits refresh value but cannot indefinitely pin old
bulk history. If reuse estimates are unavailable, use token/work value only as
a heuristic and expose it as such.

## Limits, config and staging

Configure RAM target, hard RAM ceiling, SSD cap and free-disk floor, protected
tip generations, background write watermarks, aging/aging half-life, TTL cap,
and weights for tip/history/reuse. Defaults are conservative and all values are
runtime-visible. No environment-only hidden thresholds.

Writeback is lazy and incremental: seal -> queue background write after a
watermark/period, do not block the request producing the tip. Under pressure
the writer gets priority. Do not preempt a request with large synchronous I/O.
Use bounded background queue, reserve space before writes, and apply backpressure
to producers rather than growing RAM without limit.

Policy metadata/index is versioned and persisted atomically alongside data;
on restart rescan/revalidate files and reconcile against the actual index.
Orphans/temp files are ignored and reclaimed only when safe. Concurrent engines
use per-owner leases/locks; a read-only peer can recover a finished file but
cannot mutate its owner. The existing upstream folder layout should be wrapped,
not duplicated.

## Stop and failures

Graceful stop must have a real path from server through launcher: stop routing
new work, optionally drain, write dirty high-value entries within a configured
deadline, fsync and report counts/errors, then exit. Hard kill remains a last
resort. Never claim flushed entries when the deadline expires. A LOAD/restore
failure is not a hit; a full disk disables new writes without sacrificing RAM.
Stats report savings, write amplification, rejects, orphan cleanup and failures.

## Upstream seam and order

Put pure selection/state code in new local-policy files and unit-test it with a
clock and fake storage. Keep upstream changes to observation and action hooks
around its existing snapshot/spill code. Feature switch default off. Land the
single-stage policy adapter first; multi-stage entries plug in once the format
work is accepted. Do not fork `ConversationSpill` wholesale.

