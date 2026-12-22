"""Unit tests for request-work classification; no engine or GPU.

    python -m unittest serve.test_request_queues -v
"""
from __future__ import annotations

import unittest

from serve.request_queues import (QueueConfigError, RequestQueuePolicy, WorkEstimate)


def config():
    return {
        "enabled": True,
        "metric": "uncached_prompt_tokens",
        "classes": [
            {"name": "bulk", "min_work": 2049, "max_work": None, "slots": [1, 2, 3]},
            {"name": "interactive", "min_work": 0, "max_work": 2048, "slots": [0]},
        ],
    }


class WorkEstimateTest(unittest.TestCase):
    def test_work_is_uncached_prompt_not_nominal_length(self):
        e = WorkEstimate(prompt_tokens=131072, reusable_tokens=130000)
        self.assertEqual(e.prefill_tokens, 1072)
        self.assertEqual(RequestQueuePolicy.from_mapping(config(), 4).classify(e).name, "interactive")

    def test_no_reuse_is_all_prompt(self):
        e = WorkEstimate(131072)
        self.assertEqual(e.prefill_tokens, 131072)
        self.assertEqual(RequestQueuePolicy.from_mapping(config(), 4).classify(e).name, "bulk")

    def test_observed_reuse_is_labelled_an_estimate(self):
        e = WorkEstimate.from_observed_reuse(5000, 3000)
        self.assertTrue(e.estimated)
        self.assertEqual(e.basis, "server-held-prefix")
        self.assertEqual(e.prefill_tokens, 2000)

    def test_invalid_estimates_are_rejected(self):
        for args in [(-1, 0), (10, -1), (10, 11), (5.0, 0), (True, 0), (10, False)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                WorkEstimate(*args)


class PolicyConfigTest(unittest.TestCase):
    def test_absent_or_disabled_preserves_plain_parallel(self):
        for raw in [None, {}, {"enabled": False}, {"enabled": False, "metric": "bad"}]:
            p = RequestQueuePolicy.from_mapping(raw, 4)
            self.assertFalse(p.enabled)
            self.assertIsNone(p.classify(WorkEstimate(123456)))
            self.assertEqual(p.describe(), {"enabled": False})

    def test_valid_config_uses_declared_order_for_output_only(self):
        p = RequestQueuePolicy.from_mapping(config(), 4)
        self.assertEqual([c.name for c in p.classes], ["interactive", "bulk"])
        self.assertEqual(p.get("bulk").slots, (1, 2, 3))
        self.assertEqual(p.describe()["metric"], "uncached_prompt_tokens")

    def test_boundaries_are_inclusive_and_contiguous(self):
        p = RequestQueuePolicy.from_mapping(config(), 4)
        self.assertEqual(p.classify_work(0).name, "interactive")
        self.assertEqual(p.classify_work(2048).name, "interactive")
        self.assertEqual(p.classify_work(2049).name, "bulk")
        self.assertEqual(p.classify_work(2**50).name, "bulk")

    def test_bad_configs_fail_loudly(self):
        def altered(fn):
            c = config()
            fn(c)
            return c
        cases = {
            "enabled string": altered(lambda c: c.update(enabled="yes")),
            "unknown top": altered(lambda c: c.update(extra=1)),
            "bad metric": altered(lambda c: c.update(metric="characters")),
            "empty classes": altered(lambda c: c.update(classes=[])),
            "gap": altered(lambda c: c["classes"][0].update(min_work=2050)),
            "overlap": altered(lambda c: c["classes"][0].update(min_work=2048)),
            "no catch-all": altered(lambda c: c["classes"][0].update(max_work=99999)),
            "early null": altered(lambda c: c["classes"][1].update(max_work=None)),
            "wrong order null": altered(lambda c: c["classes"][0].update(min_work=0, max_work=None)),
            "duplicate slot": altered(lambda c: c["classes"][0].update(slots=[0, 1])),
            "out of range": altered(lambda c: c["classes"][0].update(slots=[1, 9])),
            "bool slot": altered(lambda c: c["classes"][0].update(slots=[True])),
            "empty slots": altered(lambda c: c["classes"][0].update(slots=[])),
            "duplicate name": altered(lambda c: c["classes"][1].update(name="bulk")),
            "bad name": altered(lambda c: c["classes"][1].update(name="two words")),
            "bool threshold": altered(lambda c: c["classes"][1].update(max_work=True)),
            "negative threshold": altered(lambda c: c["classes"][1].update(min_work=-1)),
            "unknown class setting": altered(lambda c: c["classes"][1].update(ttl=1)),
        }
        for name, raw in cases.items():
            with self.subTest(name), self.assertRaises(QueueConfigError):
                RequestQueuePolicy.from_mapping(raw, 4)

    def test_every_physical_slot_must_have_exactly_one_queue(self):
        c = config()
        c["classes"][0]["slots"] = [1, 2]
        with self.assertRaisesRegex(QueueConfigError, "unassigned: 3"):
            RequestQueuePolicy.from_mapping(c, 4)

    def test_bad_batch_and_work_values(self):
        for batch in (0, -1, True, "4"):
            with self.subTest(batch=batch), self.assertRaises(QueueConfigError):
                RequestQueuePolicy.from_mapping(config(), batch)
        p = RequestQueuePolicy.from_mapping(config(), 4)
        for work in (-1, True, 1.0):
            with self.subTest(work=work), self.assertRaises(ValueError):
                p.classify_work(work)
        with self.assertRaises(KeyError):
            p.get("missing")


if __name__ == "__main__":
    unittest.main()
