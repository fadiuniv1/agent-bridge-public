import json
import os
import tempfile
import unittest
from pathlib import Path

import agent_tools


class AgentToolsTests(unittest.TestCase):
    def test_calculate_exact_math_and_blocks_unsafe(self):
        self.assertEqual(agent_tools.calculate({"expression": "17 * 23"})["result"], 391)
        self.assertEqual(agent_tools.calculate({"expression": "(100 - 7) / 3"})["result"], 31.0)
        for bad in ("__import__('os').system('id')", "2 ** 10000", "1 / 0", "[1,2]"):
            self.assertIn("error", agent_tools.calculate({"expression": bad}), bad)

    def test_search_files_finds_matches_and_refuses_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sample.py"
            p.write_text("def _validate_privileged_shell(command):\n    return None\n")
            out = agent_tools.search_files({"path": tmp, "pattern": "privileged_shell"})
            self.assertEqual(len(out["matches"]), 1)
            self.assertEqual(out["matches"][0]["line"], 1)
            shadow = Path(tmp) / "shadow"
            shadow.write_text("root:*:1:0:99999:7:::\n")
            out2 = agent_tools.search_files({"path": tmp, "pattern": "root:"})
            self.assertEqual(out2["matches"], [])
            out3 = agent_tools.search_files({"path": str(shadow), "pattern": "root:"})
            self.assertEqual(out3["matches"], [])

    def test_json_query_dotted_path(self):
        raw = json.dumps({"models": [{"name": "spark", "ctx": 12288}]})
        self.assertEqual(agent_tools.json_query({"text": raw, "key_path": "models.0.ctx"})["value"], "12288")
        self.assertFalse(agent_tools.json_query({"text": raw, "key_path": "missing"})["found"])

    def test_git_inspect_restricts_actions(self):
        self.assertIn("error", agent_tools.git_inspect({"action": "reset --hard"}))

    def test_model_stats_reports_bounded_facts(self):
        stats = agent_tools.model_stats({"model": "maternion/spark-x2.5-heretic:4b"})
        self.assertIsInstance(stats["effective_ctx"], int)
        self.assertGreater(stats["effective_ctx"], 0)
        self.assertIsInstance(stats["loaded_models"], list)


if __name__ == "__main__":
    unittest.main()
