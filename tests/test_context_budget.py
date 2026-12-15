import tempfile
import unittest
from unittest import mock

import server


class ContextBudgetTests(unittest.TestCase):
    def test_effective_context_is_smaller_for_large_local_models(self):
        small = server._effective_num_ctx("qwen3.5:4b")
        wizard = server._effective_num_ctx("hf.co/TheBloke/Wizard-Vicuna-7B-Uncensored-GGUF:Q4_K_M")
        self.assertLessEqual(wizard, 2048)
        self.assertLessEqual(small, 8192)
        self.assertLess(wizard, small)

    def test_completion_only_model_is_marked_tool_incapable(self):
        self.assertFalse(
            server._model_supports_tools("hf.co/TheBloke/Wizard-Vicuna-7B-Uncensored-GGUF:Q4_K_M")
        )
        self.assertFalse(server._model_supports_tools("gemma3:4b"))
        self.assertTrue(server._model_supports_tools("qwen3.5:4b"))

    def test_token_estimate_grows_with_text(self):
        self.assertEqual(server._estimate_tokens(""), 0)
        self.assertLess(server._estimate_tokens("short"), server._estimate_tokens("x" * 4000))

    def test_split_prefers_paragraph_boundaries_and_never_exceeds_budget(self):
        text = "\n\n".join(f"Paragraph {index}: " + ("word " * 80) for index in range(12))
        chunks = server._split_text(text, 1200)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 1200 for chunk in chunks))
        self.assertIn("Paragraph 0", chunks[0])
        self.assertIn("Paragraph 11", chunks[-1])

    def test_split_hard_cuts_an_unbroken_string(self):
        chunks = server._split_text("x" * 5000, 1000)
        self.assertEqual(len(chunks), 5)
        self.assertTrue(all(len(chunk) <= 1000 for chunk in chunks))

    def test_fit_history_keeps_state_and_newest_turns_within_budget(self):
        history = [{"role": "system", "content": "state " + ("s" * 200)}]
        for index in range(20):
            history.append({"role": "user", "content": f"question {index} " + ("q" * 200)})
            history.append({"role": "assistant", "content": f"answer {index} " + ("a" * 200)})
        fitted = server._fit_history(history, 1200)
        self.assertEqual(fitted[0]["role"], "system")
        self.assertLessEqual(sum(len(item["content"]) for item in fitted), 1400)
        self.assertTrue(any("question 19" in item["content"] for item in fitted))

    def test_trim_history_for_api_caps_total_and_per_message(self):
        history = []
        for index in range(30):
            history.append({"role": "user", "content": f"question {index} " + ("q" * 2400)})
            history.append({"role": "assistant", "content": f"answer {index} " + ("a" * 2400)})
        trimmed = server._trim_history_for_api(history, 6000)
        self.assertEqual(trimmed[-1]["role"], "assistant")
        self.assertLessEqual(sum(len(item["content"]) for item in trimmed), 6000)
        self.assertTrue(all(len(item["content"]) <= 2000 for item in trimmed))
        self.assertTrue(any(len(item["content"]) <= 1200 for item in trimmed if item["role"] == "assistant"))
        self.assertFalse(any(item["content"].startswith("question 0 ") for item in trimmed))

    def test_trim_history_for_api_always_keeps_newest_user_message(self):
        history = [{"role": "assistant", "content": "old " + ("x" * 1300)} for _ in range(10)]
        history.append({"role": "user", "content": "newest question " + ("y" * 300)})
        trimmed = server._trim_history_for_api(history, 6000)
        self.assertEqual(trimmed[-1]["role"], "user")
        self.assertTrue(trimmed[-1]["content"].startswith("newest question "))
        self.assertLessEqual(sum(len(item["content"]) for item in trimmed), 6000)

    def test_trim_history_for_api_respects_message_count(self):
        history = []
        for index in range(40):
            history.append({"role": "user", "content": f"q{index}"})
            history.append({"role": "assistant", "content": f"a{index}"})
        trimmed = server._trim_history_for_api(history, 12000, max_messages=12)
        self.assertEqual(len(trimmed), 12)
        self.assertEqual(trimmed[-1]["content"], "a39")
        self.assertEqual(trimmed[0]["content"], "q34")

    def test_outline_includes_code_and_markdown_structure(self):
        outline = server._text_outline(
            "# Title\nintro\ndef run():\n    pass\nclass Worker:\n    pass\n"
        )
        self.assertIn("# Title", outline)
        self.assertIn("def run()", outline)
        self.assertIn("class Worker", outline)

    def test_prompt_budget_is_smaller_for_seven_b_model(self):
        _, wizard_budget = server._prompt_char_budget("Wizard-Vicuna-7B", "system", [], [])
        _, qwen_budget = server._prompt_char_budget("qwen3.5:4b", "system", [], [])
        self.assertLess(wizard_budget, qwen_budget)

    def test_file_context_lists_parts_and_stays_bounded(self):
        original = "HEAD\n" + ("middle " * 5000) + "\nTAIL"
        saved = {
            "full_path": "/home/snow/agent-bridge/uploads/s/request/full.txt",
            "part_paths": [f"/home/snow/agent-bridge/uploads/s/request/part-{i:02d}.txt" for i in range(1, 5)],
        }
        context = server._build_file_context(original, saved, 1800)
        self.assertIn("full.txt", context)
        self.assertIn("part-04.txt", context)
        self.assertIn("HEAD", context)
        self.assertLessEqual(len(context), 1800)

    def test_oversized_action_prompt_is_saved_as_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            saved = {
                "full_path": tmp + "/full.txt",
                "part_paths": [tmp + "/part-01.txt", tmp + "/part-02.txt"],
                "part_count": 2,
            }
            with mock.patch.object(server, "_save_prompt_parts", return_value=saved) as save_mock:
                prepared, meta = server.asyncio.run(server._prepare_oversized_prompt(
                    "request\n" + ("content " * 3000),
                    request_id="r1",
                    session_id="s1",
                    max_chars=1200,
                    allow_file=True,
                ))
        save_mock.assert_called_once()
        self.assertEqual(meta["mode"], "file")
        self.assertIn("part-01.txt", prepared)
        self.assertLessEqual(len(prepared), 1200)
        self.assertEqual(meta["original_chars"], len("request\n" + ("content " * 3000)))

    def test_oversized_chat_prompt_uses_digest(self):
        async def fake_digest(text, target_chars, on_progress=None):
            if on_progress:
                on_progress("Reading section 1/2")
            return "fact one\nfact two", {"mode": "digest", "parts": 2, "total_parts": 2, "omitted_parts": 0}

        progress = []
        with mock.patch.object(server, "_save_prompt_parts") as save_mock, \
                mock.patch.object(server, "_digest_large_text", side_effect=fake_digest):
            prepared, meta = server.asyncio.run(server._prepare_oversized_prompt(
                "x" * 5000,
                request_id="r2",
                session_id="s2",
                max_chars=1000,
                allow_file=False,
                on_progress=progress.append,
            ))
        save_mock.assert_not_called()
        self.assertEqual(prepared, "fact one\nfact two")
        self.assertEqual(meta["mode"], "digest")
        self.assertEqual(progress, ["Reading section 1/2"])


if __name__ == "__main__":
    unittest.main()
