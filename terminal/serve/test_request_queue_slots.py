"""Opt-in request classes own physical slots; no process or GPU.

    python -m unittest serve.test_request_queue_slots -v
"""
from __future__ import annotations

import time
import unittest

from serve.request_queues import RequestQueuePolicy
from serve.test_admit_order import engine_without_process


def config():
    return {
        "enabled": True,
        "classes": [
            {"name": "interactive", "min_work": 0, "max_work": 2048, "slots": [0, 1]},
            {"name": "bulk", "min_work": 2049, "max_work": None, "slots": [2, 3]},
        ],
    }


class SlotPartitionTest(unittest.TestCase):
    def setUp(self):
        e = self.e = engine_without_process(4)
        e.slot_order = [0, 1, 2, 3]
        e.slot_busy = [False] * 4
        e.slot_gs, e.slot_groups = 0, 1
        e.slot_held = [[] for _ in range(4)]
        e.slot_prompt = [[] for _ in range(4)]
        e.slot_used = [time.time()] * 4
        e.slot_live = [None] * 4
        e.slot_group = [0] * 4
        e.slot_held[0] = list(range(9000))
        e.slot_used[2] = e.slot_used[3] = time.time() + 10
        e.request_queue_policy = RequestQueuePolicy.from_mapping(config(), 4)

    def test_short_work_stays_in_its_class_even_when_another_classes_slot_is_free(self):
        prompt = list(range(9000)) + list(range(1000))  # 10k input, 9k server-observed reusable
        self.assertEqual(self.e.pick_slot(prompt), 0)

    def test_long_prompt_with_observed_warm_prefix_is_short_work(self):
        # A 20k-token history is still a small job when the held stream already supplies 18.5k tokens.
        reusable = list(range(18500))
        self.e.slot_held[0] = reusable
        self.e.slot_busy = [False, True, False, False]
        prompt = reusable + list(range(1500))
        cls = self.e._request_queue_class(prompt)
        self.assertEqual(cls.name, "interactive")
        self.assertEqual(self.e.pick_slot(prompt), 0)

    def test_cold_long_request_cannot_consume_short_slots(self):
        self.assertEqual(self.e.pick_slot([10000 + i for i in range(10000)]), 2)

    def test_cold_short_request_cannot_consume_bulk_slots(self):
        self.e.slot_used[0] = self.e.slot_used[1] = time.time()
        self.e.slot_used[2] = self.e.slot_used[3] = time.time() - 100
        prompt = list(range(1000))
        self.assertIn(self.e.pick_slot(prompt), (0, 1))

    def test_a_class_waits_rather_than_borrowing_when_all_its_slots_are_busy(self):
        self.e.slot_busy = [True, True, False, False]
        self.assertIsNotNone(self.e.pick_slot([10000 + i for i in range(10000)]))
        self.e.slot_busy = [False, False, True, True]
        self.assertIsNone(self.e.pick_slot([10000 + i for i in range(10000)]))
        self.assertIsNotNone(self.e.pick_slot(list(range(100))))

    def test_default_disabled_keeps_other_classes_slots_available(self):
        self.e.request_queue_policy = RequestQueuePolicy.disabled(4)
        self.e.slot_busy = [False, False, True, True]
        self.assertIsNotNone(self.e.pick_slot(list(range(10000))))

    def test_class_captured_at_admission_does_not_change_when_mirrors_change(self):
        import threading
        prompt = list(range(9000)) + list(range(1000, 2000))
        captured = self.e._request_queue_class(prompt)
        cancel = threading.Event()
        cancel._strata_request_class = captured
        self.e.slot_held[0] = []                 # the held stream disappears after admission
        self.assertEqual(self.e._queue_class_for(prompt, cancel), captured)
        # Still routed to its captured short class, not reclassified as cold bulk work.
        self.assertEqual(self.e.pick_slot(prompt, queue_class=captured), 0)


if __name__ == "__main__":
    unittest.main()
