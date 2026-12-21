import json
import unittest
from pathlib import Path

from prompt_evaluation import LivePromptGateError, require_live_prompt_ready, validate_cases

FIXTURES = Path(__file__).with_name("prompt_evaluation_cases.json")
GIB = 1024 ** 3


class PromptEvaluationContractTests(unittest.TestCase):
    def test_fixture_cases_match_required_schema(self):
        cases = json.loads(FIXTURES.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(cases), 10)
        validate_cases(cases)

    def test_fixture_contains_required_prompt_classes(self):
        cases = json.loads(FIXTURES.read_text(encoding="utf-8"))
        classes = {case["prompt_class"] for case in cases}
        self.assertTrue({"normal_answer", "read_only_tool", "isolated_write_readback",
                         "durable_task", "chunked_prompt", "duplicate_idempotency",
                         "malformed_tool_output", "transient_timeout", "queue_limit",
                         "cancellation", "resume_reconciliation"}.issubset(classes))

    def test_gate_rejects_missing_or_unhealthy_status(self):
        for health in (None, {}, {"status": "degraded", "memory": {"available_bytes": 10 * GIB}}):
            with self.subTest(health=health), self.assertRaises(LivePromptGateError):
                require_live_prompt_ready(health)

    def test_gate_rejects_low_memory_and_any_active_or_queued_work(self):
        base = {"status": "ok", "memory": {"available_bytes": 8 * GIB},
                "jobs": {"running": 0, "queued": 0},
                "software_tasks": {"running": 0, "queued": 0}}
        variants = [
            {**base, "memory": {"available_bytes": GIB}},
            {**base, "jobs": {"running": 1, "queued": 0}},
            {**base, "jobs": {"running": 0, "queued": 1}},
            {**base, "software_tasks": {"running": 1, "queued": 0}},
            {**base, "software_tasks": {"running": 0, "queued": 1}},
        ]
        for health in variants:
            with self.subTest(health=health), self.assertRaises(LivePromptGateError):
                require_live_prompt_ready(health)

    def test_gate_requires_model_plus_transient_headroom(self):
        health = {"status": "ok", "memory": {"available_bytes": 7 * GIB},
                  "jobs": {"running": 0, "queued": 0},
                  "software_tasks": {"running": 0, "queued": 0}}
        with self.assertRaises(LivePromptGateError):
            require_live_prompt_ready(health, model_bytes=4 * GIB, transient_headroom_bytes=2 * GIB,
                                      reserve_bytes=2 * GIB)
        require_live_prompt_ready(health, model_bytes=3 * GIB, transient_headroom_bytes=1 * GIB,
                                  reserve_bytes=2 * GIB)

    def test_gate_uses_configurable_reserve_instead_of_fixed_six_gib(self):
        health = {"status": "ok", "memory": {"available_bytes": 4 * GIB},
                  "jobs": {"running": 0, "queued": 0},
                  "software_tasks": {"running": 0, "queued": 0}}
        require_live_prompt_ready(health, model_bytes=GIB, transient_headroom_bytes=GIB,
                                  reserve_bytes=2 * GIB)
        with self.assertRaises(LivePromptGateError):
            require_live_prompt_ready(health, model_bytes=GIB, transient_headroom_bytes=GIB,
                                      reserve_bytes=2 * GIB + 1)

    def test_gate_is_pure_and_returns_no_permission_to_retry(self):
        health = {"status": "ok", "memory": {"available_bytes": 7 * GIB},
                  "jobs": {"running": 0, "queued": 0},
                  "software_tasks": {"running": 0, "queued": 0}}
        result = require_live_prompt_ready(health)
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
