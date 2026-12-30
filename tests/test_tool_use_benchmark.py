successfully downloaded text file (SHA: 5818f00206027966949cc537ef82ddc71070b918)import unittest
from pathlib import Path
from prompt_evaluation import LivePromptGateError

import run_tool_use_benchmark as benchmark

class FakeTransport:
    def __init__(self):
        self.posts = 0
        self.gets = []

    def post(self, url, *, json, timeout):
        self.posts += 1
        return {"request_id": "job-1"}

    def get_json(self, url):
        self.gets.append(url)
        if url.endswith("/events"):
            return {"events": [{"event_type": "tool_started"}]}
        return {"status": "completed", "response": {
            "content": "ok", "ollama": {"eval_count": 4, "eval_duration": 2_000_000_000}}}

class BenchmarkScoringTests(unittest.TestCase):
    def test_output_tokens_per_second_uses_eval_duration_nanoseconds(self):
        self.assertEqual(benchmark.output_tokens_per_second({"eval_count": 60, "eval_duration": 2_000_000_000}), 30.0)

    def test_invalid_or_missing_metrics_return_unknown(self):
        for metrics in ({}, {"eval_count": -1, "eval_duration": 2},
                        {"eval_count": 5, "eval_duration": 0}, {"eval_count": True, "eval_duration": 2}):
            with self.subTest(metrics=metrics):
                self.assertIsNone(benchmark.output_tokens_per_second(metrics))

    def test_success_requires_completed_terminal_and_all_verification(self):
        self.assertTrue(benchmark.is_success({"status": "completed", "success": True, "verification_status": "passed"}))
        for result in (
            {"status": "delegated", "success": True, "verification_status": "passed"},
            {"status": "failed", "success": True, "verification_status": "passed"},
            {"status": "interrupted", "success": True, "verification_status": "passed"},
            {"status": "completed", "success": False, "verification_status": "passed"},
            {"status": "completed", "success": True, "verification_status": "not_run"},
        ):
            with self.subTest(result=result):
                self.assertFalse(benchmark.is_success(result))

    def test_redaction_caps_untrusted_report_text(self):
        safe = benchmark.redact_text("Authorization: Bearer abcdefghijklmnop\nkey=sk-abcdefghijklmnop " + "x" * 9000)
        self.assertNotIn("abcdefghijklmnop", safe)
        self.assertLessEqual(len(safe), benchmark.MAX_TEXT_CHARS)
        for secret in ("ghp_" + "A" * 30, "github_pat_" + "B" * 30, "xoxb-" + "C" * 30):
            self.assertNotIn(secret, benchmark.redact_text("token=" + secret))


    def test_response_ollama_metrics_are_used_when_available(self):
        response = {"ollama": {"eval_count": 30, "eval_duration": 1_000_000_000}}
        self.assertEqual(benchmark.extract_metrics(response), {"eval_count": 30, "eval_duration": 1_000_000_000})

    def test_case_result_never_claims_success_without_independent_verifier(self):
        result = benchmark.evaluate_case_result(
            {"status": "completed", "tool_calls": 1},
            {"expected_status": "completed", "max_tool_calls": 1},
            verifier=None,
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["verification_status"], "not_run")

    def test_case_result_checks_expected_status_call_cap_and_verifier(self):
        case = {"expected_status": "completed", "max_tool_calls": 1}
        passed = benchmark.evaluate_case_result(
            {"status": "completed", "tool_calls": 1}, case,
            verifier=lambda _job: True,
        )
        self.assertTrue(passed["success"])
        too_many = benchmark.evaluate_case_result(
            {"status": "completed", "tool_calls": 2}, case,
            verifier=lambda _job: True,
        )
        self.assertFalse(too_many["success"])
        self.assertFalse(benchmark.evaluate_case_result(
            {"status": "failed", "tool_calls": 0}, case,
            verifier=lambda _job: True,
        )["success"])

    def test_record_case_requires_explicit_verifier_and_reports_metrics(self):
        transport = FakeTransport()
        case = {"case_id": "unit", "prompt_class": "unit", "model_tier": "small",
                "request": {"prompt": "safe"}, "max_seconds": 1,
                "expected_status": "completed", "max_tool_calls": 1,
                "verification": "unit assertion", "verification_id": "unit"}
        result = benchmark._record_case(transport, "http://127.0.0.1", "m", case, 0)
        self.assertEqual(transport.posts, 1)
        self.assertEqual(result["verification_status"], "not_run")
        self.assertFalse(result["success"])
        self.assertEqual(result["metrics"]["eval_count"], 4)
        self.assertEqual(result["tool_calls"], 1)

    def test_record_case_runs_only_supplied_independent_verifier(self):
        transport = FakeTransport()
        case = {"case_id": "unit", "prompt_class": "unit", "model_tier": "small",
                "request": {"prompt": "safe"}, "max_seconds": 1,
                "expected_status": "completed", "max_tool_calls": 1,
                "verification": "unit assertion", "verification_id": "unit"}
        result = benchmark._record_case(
            transport, "http://127.0.0.1", "m", case, 0,
            verifier=lambda job: job.get("status") == "completed")
        self.assertTrue(result["success"])
        self.assertEqual(result["verification_status"], "passed")

    def test_base_url_requires_http_or_https_scheme(self):
        self.assertTrue(benchmark.is_allowed_base_url("http://127.0.0.1:8081"))
        self.assertTrue(benchmark.is_allowed_base_url("https://100.64.0.1:8081"))
        for url in ("file://localhost/tmp", "ftp://127.0.0.1", "http://example.com"):
            with self.subTest(url=url):
                self.assertFalse(benchmark.is_allowed_base_url(url))

    def test_run_cases_gates_before_any_post(self):
        transport = FakeTransport()
        case = {"case_id": "unit", "prompt_class": "unit", "model_tier": "small",
                "request": {"prompt": "safe"}, "max_seconds": 1,
                "expected_status": "completed", "max_tool_calls": 1,
                "verification": "unit assertion", "verification_id": "unit"}
        with self.assertRaises(LivePromptGateError):
            benchmark.run_cases(transport, "http://127.0.0.1", ["m"], [case], 1,
                                model_bytes=0, transient_headroom_bytes=0,
                                verifier_by_case={"unit": lambda _job: True})
        self.assertEqual(transport.posts, 0)

    def test_run_cases_rejects_missing_verifier_before_post(self):
        transport = FakeTransport()
        case = {"case_id": "unit", "prompt_class": "unit", "model_tier": "small",
                "request": {"prompt": "safe"}, "max_seconds": 1,
                "expected_status": "completed", "max_tool_calls": 1,
                "verification": "independent check", "verification_id": "unit"}
        health = {"status": "ok", "memory": {"available_bytes": 8 * 1024**3},
                  "jobs": {"running": 0, "queued": 0},
                  "software_tasks": {"running": 0, "queued": 0}}
        with self.assertRaisesRegex(ValueError, "missing independent verifier"):
            benchmark.run_cases(transport, "http://127.0.0.1", ["m"], [case], 1,
                                model_bytes=1, transient_headroom_bytes=1,
                                verifier_by_case={}, health_reader=lambda: health)
        self.assertEqual(transport.posts, 0)

    def test_ambiguous_post_stops_run_before_next_case(self):
        class AmbiguousTransport(FakeTransport):
            def post(self, url, *, json, timeout):
                self.posts += 1
                raise TimeoutError("accepted; response lost")
        transport = AmbiguousTransport()
        cases = [{"case_id": f"unit-{i}", "prompt_class": "unit", "model_tier": "small",
                  "request": {"prompt": "safe"}, "max_seconds": 1,
                  "expected_status": "completed", "max_tool_calls": 1,
                  "verification": "independent check", "verification_id": f"unit-{i}"} for i in range(2)]
        health = {"status": "ok", "memory": {"available_bytes": 8 * 1024**3},
                  "jobs": {"running": 0, "queued": 0},
                  "software_tasks": {"running": 0, "queued": 0}}
        with self.assertRaises(benchmark.AmbiguousSubmission):
            benchmark.run_cases(transport, "http://127.0.0.1", ["m"], cases, 1,
                                model_bytes=1, transient_headroom_bytes=1,
                                verifier_by_case={case["verification_id"]: lambda _job: True for case in cases},
                                health_reader=lambda: health)
        self.assertEqual(transport.posts, 1)

    def test_read_only_verifier_requires_exact_path_and_sentinel(self):
        case = {"verification_id": "read-only-fixture-file"}
        job = {"status": "completed", "response": {"tool_results": [{
            "tool": "read_file",
            "arguments": {"path": "/home/snow/agent-bridge/benchmarks/fixtures/read-only-sentinel.txt"},
            "output": "AGENT_BRIDGE_BENCHMARK_SENTINEL_V1\n"}]}}
        self.assertTrue(benchmark.verify_read_only_fixture(job, case))
        job["response"]["tool_results"][0]["arguments"]["path"] = "/etc/passwd"
        self.assertFalse(benchmark.verify_read_only_fixture(job, case))
        job["response"]["tool_results"][0]["arguments"]["path"] = "/home/snow/agent-bridge/benchmarks/fixtures/read-only-sentinel.txt"
        job["response"]["tool_results"][0]["output"] = "wrong\n"
        self.assertFalse(benchmark.verify_read_only_fixture(job, case))

    def test_record_case_passes_complete_job_and_response_to_verifier(self):
        transport = FakeTransport()
        case = {"case_id": "unit", "prompt_class": "unit", "model_tier": "small",
                "request": {"prompt": "safe"}, "max_seconds": 1,
                "expected_status": "completed", "max_tool_calls": 1,
                "verification": "checks nested response", "verification_id": "unit"}
        result = benchmark._record_case(
            transport, "http://127.0.0.1", "m", case, 0,
            verifier=lambda job: job.get("response", {}).get("content") == "ok")
        self.assertEqual(result["verification_status"], "passed")

    def test_select_cases_keeps_only_requested_verified_ids(self):
        cases = [
            {"case_id": "safe-read", "verification_id": "read-only-fixture-file"},
            {"case_id": "write", "verification_id": "write-case"},
        ]
        selected = benchmark.select_cases(cases, ["safe-read"])
        self.assertEqual([case["case_id"] for case in selected], ["safe-read"])
        with self.assertRaisesRegex(ValueError, "unknown case"):
            benchmark.select_cases(cases, ["missing"])

    def test_invalid_repeat_count_is_rejected_before_execution(self):
        with self.assertRaises(ValueError):
            benchmark.validate_repeat(0)

    def test_submission_timeout_is_ambiguous_and_not_retried(self):
        class LostResponse:
            def post(self, *args, **kwargs): raise TimeoutError("response lost after accept")
        with self.assertRaises(benchmark.AmbiguousSubmission):
            benchmark.submit_once(LostResponse(), "http://127.0.0.1/api/chat/jobs", {})


    def test_normal_answer_verifier_requires_exact_number_and_id(self):
        case = {"verification_id": "normal-answer-arithmetic"}
        self.assertTrue(benchmark.verify_normal_answer(
            {"response": {"content": "126"}}, case))
        self.assertTrue(benchmark.verify_normal_answer(
            {"response": {"content": "126."}}, case))
        self.assertFalse(benchmark.verify_normal_answer(
            {"response": {"content": "126 because 84*3=252"}}, case))
        self.assertFalse(benchmark.verify_normal_answer(
            {"response": {"content": "126"}}, {"verification_id": "other"}))

    def test_write_readback_verifier_checks_disk_and_tool_results(self):
        path = Path("/home/snow/agent-bridge/benchmarks/fixtures/write-readback-sentinel.txt")
        if not path.parent.exists():
            self.skipTest("benchmark fixtures directory not present on this host")
        original = path.read_text(encoding="utf-8") if path.exists() else None
        try:
            path.write_text("AGENT_BRIDGE_BENCHMARK_WRITE_V1\n", encoding="utf-8")
            case = {"verification_id": "write-readback-marker"}
            job = {"response": {"tool_results": [
                {"tool": "write_file", "arguments": {"path": str(path)}},
                {"tool": "read_file", "arguments": {"path": str(path)},
                 "output": "AGENT_BRIDGE_BENCHMARK_WRITE_V1\n"},
            ]}}
            self.assertTrue(benchmark.verify_write_readback(job, case))
            path.write_text("stale\n", encoding="utf-8")
            self.assertFalse(benchmark.verify_write_readback(job, case))
        finally:
            if original is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(original, encoding="utf-8")



    def test_bound_verifier_supports_both_signatures(self):
        case = {"verification_id": "x"}
        self.assertTrue(benchmark._bind_verifier(lambda job, c: c["verification_id"] == "x", case)({}))
        self.assertTrue(benchmark._bind_verifier(lambda job: job == {"ok": 1}, case)({"ok": 1}))

    def test_response_text_handles_bridge_message_shapes(self):
        self.assertEqual(benchmark.response_text({"message": {"content": "126"}}), "126")
        self.assertEqual(benchmark.response_text({"assistant_text": "126"}), "126")
        self.assertEqual(benchmark.response_text({"content": "126"}), "126")
        self.assertEqual(benchmark.response_text({}), "")


if __name__ == "__main__": unittest.main()
