"""Request-work classification for the opt-in request-class queues.

This module is deliberately free of engine/process state.  It decides which
work class an estimate belongs to and which batch slots that class may use.
It does not admit, reserve or evict anything: the server's existing admission
and slot-ownership code remains responsible for all transitions.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping


class QueueConfigError(ValueError):
    """A request-class configuration is invalid; never fall back silently."""


@dataclass(frozen=True)
class WorkEstimate:
    """Prompt size and the portion expected to be reused for this request.

    ``estimated=False`` is reserved for a future engine-provided estimate that
    can account for every cache tier.  The server-side held-prefix estimate is
    explicitly estimated: it cannot see checkpoints or the persistent SSD tier.
    """

    prompt_tokens: int
    reusable_tokens: int = 0
    estimated: bool = True
    basis: str = "server-held-prefix"

    def __post_init__(self) -> None:
        if isinstance(self.prompt_tokens, bool) or not isinstance(self.prompt_tokens, int) or self.prompt_tokens < 0:
            raise ValueError("prompt_tokens must be a non-negative integer")
        if (isinstance(self.reusable_tokens, bool) or not isinstance(self.reusable_tokens, int)
                or not 0 <= self.reusable_tokens <= self.prompt_tokens):
            raise ValueError("reusable_tokens must be between zero and prompt_tokens")
        if not isinstance(self.basis, str) or not self.basis:
            raise ValueError("basis must be a non-empty string")

    @property
    def prefill_tokens(self) -> int:
        """Expected prompt work; decode budget is intentionally not folded in."""
        return self.prompt_tokens - self.reusable_tokens

    @classmethod
    def from_observed_reuse(cls, prompt_tokens: int, reusable_tokens: int) -> "WorkEstimate":
        """Estimate from prefixes actually visible in server slot mirrors.

        A caller must take the longest genuine shared prefix, not the length of
        a resident conversation.  Unknown persistent reuse remains unclaimed.
        """
        return cls(prompt_tokens=prompt_tokens, reusable_tokens=reusable_tokens)


@dataclass(frozen=True)
class RequestClass:
    name: str
    slots: tuple[int, ...]
    min_work: int
    max_work: int | None

    def contains(self, work: int) -> bool:
        return work >= self.min_work and (self.max_work is None or work <= self.max_work)


class RequestQueuePolicy:
    """Validated, immutable classification and per-class physical slot sets.

    Classes form a contiguous partition of non-negative uncached prompt work.
    Slot sets are disjoint for now: a slot belongs to exactly one queue.  This
    is the predictable hard-partition baseline; borrowing is a later,
    explicitly recorded ownership transition rather than an implicit fallback.
    """

    METRICS = ("uncached_prompt_tokens",)

    def __init__(self, batch: int, classes: Iterable[RequestClass], metric: str):
        self.batch = batch
        self.metric = metric
        self.classes = tuple(classes)

    @classmethod
    def disabled(cls, batch: int) -> "RequestQueuePolicy":
        return cls(batch, (), "uncached_prompt_tokens")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None, batch: int) -> "RequestQueuePolicy":
        if isinstance(batch, bool) or not isinstance(batch, int) or batch < 1:
            raise QueueConfigError("parallel/batch must be a positive integer")
        if raw is None:
            return cls.disabled(batch)
        if not isinstance(raw, Mapping):
            raise QueueConfigError("request_queues must be an object")
        enabled = raw.get("enabled", False)
        if not isinstance(enabled, bool):
            raise QueueConfigError("request_queues.enabled must be true or false")
        if not enabled:
            return cls.disabled(batch)

        unknown = set(raw) - {"enabled", "metric", "classes"}
        if unknown:
            raise QueueConfigError("unknown request_queues setting(s): " + ", ".join(sorted(unknown)))
        metric = raw.get("metric", "uncached_prompt_tokens")
        if metric not in cls.METRICS:
            raise QueueConfigError("request_queues.metric must be one of: " + ", ".join(cls.METRICS))
        entries = raw.get("classes")
        if not isinstance(entries, list) or not entries:
            raise QueueConfigError("request_queues.classes must be a non-empty array")
        if len(entries) > 32:
            raise QueueConfigError("request_queues.classes supports at most 32 classes")

        classes: list[RequestClass] = []
        names: set[str] = set()
        owners: dict[int, str] = {}
        for i, item in enumerate(entries):
            where = f"request_queues.classes[{i}]"
            if not isinstance(item, Mapping):
                raise QueueConfigError(where + " must be an object")
            extra = set(item) - {"name", "min_work", "max_work", "slots"}
            if extra:
                raise QueueConfigError(where + " has unknown setting(s): " + ", ".join(sorted(extra)))
            name = item.get("name")
            if not isinstance(name, str) or not name.strip() or len(name) > 40 or any(ch.isspace() for ch in name):
                raise QueueConfigError(where + ".name must be a non-empty identifier of at most 40 characters")
            if name in names:
                raise QueueConfigError("duplicate request class: " + name)
            names.add(name)
            lo = item.get("min_work")
            if isinstance(lo, bool) or not isinstance(lo, int) or lo < 0:
                raise QueueConfigError(where + ".min_work must be a non-negative integer")
            hi = item.get("max_work")
            if hi is not None and (isinstance(hi, bool) or not isinstance(hi, int) or hi < lo):
                raise QueueConfigError(where + ".max_work must be null or an integer >= min_work")
            slots_raw = item.get("slots")
            if not isinstance(slots_raw, list) or not slots_raw:
                raise QueueConfigError(where + ".slots must be a non-empty array")
            slots: list[int] = []
            for slot in slots_raw:
                if isinstance(slot, bool) or not isinstance(slot, int) or not 0 <= slot < batch:
                    raise QueueConfigError(where + ".slots entries must be integer batch slots in 0..%d" % (batch - 1))
                if slot in slots:
                    raise QueueConfigError(where + ".slots contains duplicate slot %d" % slot)
                if slot in owners:
                    raise QueueConfigError("slot %d is assigned to both %s and %s" % (slot, owners[slot], name))
                owners[slot] = name
                slots.append(slot)
            classes.append(RequestClass(name, tuple(slots), lo, hi))

        classes.sort(key=lambda c: c.min_work)
        expected = 0
        for i, c in enumerate(classes):
            if c.min_work != expected:
                raise QueueConfigError("classes must partition work from 0 without gaps or overlaps "
                                       "(expected min_work %d for %s)" % (expected, c.name))
            if c.max_work is None:
                if i != len(classes) - 1:
                    raise QueueConfigError("only the last class may have a null max_work")
                break
            expected = c.max_work + 1
        else:
            raise QueueConfigError("the last class must have max_work null to cover all larger requests")
        missing = sorted(set(range(batch)) - set(owners))
        if missing:
            raise QueueConfigError("every batch slot must belong to a request class; unassigned: "
                                   + ", ".join(map(str, missing)))
        return cls(batch, classes, metric)

    @property
    def enabled(self) -> bool:
        return bool(self.classes)

    def classify_work(self, work: int) -> RequestClass | None:
        if not self.enabled:
            return None
        if isinstance(work, bool) or not isinstance(work, int) or work < 0:
            raise ValueError("work must be a non-negative integer")
        for c in self.classes:
            if c.contains(work):
                return c
        raise AssertionError("validated classes did not cover work")  # guarded by from_mapping

    def classify(self, estimate: WorkEstimate) -> RequestClass | None:
        if not isinstance(estimate, WorkEstimate):
            raise TypeError("estimate must be a WorkEstimate")
        return self.classify_work(estimate.prefill_tokens)

    def get(self, name: str) -> RequestClass:
        for c in self.classes:
            if c.name == name:
                return c
        raise KeyError(name)

    def describe(self) -> dict[str, Any]:
        if not self.enabled:
            return {"enabled": False}
        return {
            "enabled": True,
            "metric": self.metric,
            "classes": [
                {"name": c.name, "min_work": c.min_work, "max_work": c.max_work, "slots": list(c.slots)}
                for c in self.classes
            ],
        }

