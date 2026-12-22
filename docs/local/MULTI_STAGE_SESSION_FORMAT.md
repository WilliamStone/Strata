# Multi-stage session snapshots (local design)

Status: proposed; default off; upstream baseline `dcdffb052` (0.2.38).

## Contract

A checkpoint/tip is one logical conversation entry across every layer-split stage.
It is either completely restorable or rejected. The policy layer sees one entry with
one size, token depth, class and age; stage internals are not part of its interface.

The in-memory form already represents this: `SavedConversation` has the first
stage's `live`, `checkpoints` and `kv`, plus `stage_images` for the other stages.
The missing piece is a disk representation and acceptance of that form by the
conversation save/restore path.

## File format

Keep the current v1 single-stage encoding byte-for-byte unchanged. Write v2 only
when `stage_images` is non-empty; single-stage images stay v1. Readers accept
both. v1 readers must continue to reject multi-stage files rather than ignore
later stages.

The v2 header carries the existing model/config fingerprints and a layout
fingerprint: ordered stage boundaries, layer range, device count and all per-stage
geometry. A mismatch is an error, not a partial restore. The v2 body is:

1. stage count (bounded; must be >= 2);
2. for every stage in index order: the existing per-image payload (live state,
   checkpoints including `stage_parts` where applicable, KV, flags and trailing
   integrity marker);
3. an outer hash/length trailer.

Encoding and decoding live together in `conversation_file.cpp`. The encoder
never recurses through `stage_images` of an individual stage. Checks run on the
cumulative declared and actual byte counts before allocating: per state buffer,
per KV buffer, per stage, and in total. Integer overflow, truncated input, extra
trailing bytes, unsupported version and duplicate/missing stages are errors.
Canonical order is the engine's stage index, not a device ordinal.

## Save, read and restore

- Save only from a sealed/quiescent snapshot. Serialize to a temporary file in
  the destination directory, flush and atomically publish it as today. A crash
  leaves the previous complete file valid.
- Read into a temporary object. Verify identity, layout, every stage and the
  outer trailer, then validate restore feasibility. Publish/swap only after the
  complete validation succeeds. Any failure leaves the current live session and
  current RAM resident untouched.
- Admission limits apply to the whole entry. An SSD read may reinstate an SSD
  tier entry but never directly evict a RAM-resident conversation. RAM-load
  failure returns to RAM state unchanged and records a failed restore.
- A failed write never makes the source snapshot evictable. A successful disk
  write is still a separate, policy-owned decision before the RAM copy may go.
- Existing single-stage save/restore is unchanged and its tests remain green.

## Integration boundary

First implement format + direct save/read/restore tests using synthetic split
snapshots, independent of any cache policy. Then expose the same entry to the
SSD tier by removing its explicit empty-`stage_images` rejection. The existing
RAM snapshot code remains authoritative for split checkpoints; do not add a
second snapshot representation. Spill/policy code sees opaque serialized entry
metadata, never pointers into stage state.

## Required tests

Round trip at 1, 2 and >2 stages; every stage's GDN/PLE/KV/checkpoint content is
distinct; checkpoint `stage_parts` round trip; layout and config mismatch;
truncation at every structural boundary; bad hash; excessive counts/lengths;
trailing bytes; v1 files stay v1; failed read cannot mutate the destination;
failed atomic write preserves the old file; restore refusal leaves live state.
Add an opt-in engine integration check on the Windows machine later.

