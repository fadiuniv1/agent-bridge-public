import json
import unittest

import pairing


class PairingTests(unittest.TestCase):
    def setUp(self):
        with pairing._lock:
            pairing._codes.clear()
            pairing._attempts.clear()

    def test_allowed_pair_urls(self):
        self.assertTrue(pairing.is_allowed_pair_url("http://100.64.0.1:8081"))
        self.assertTrue(pairing.is_allowed_pair_url("http://100.64.0.1:8888"))
        self.assertTrue(pairing.is_allowed_pair_url("http://192.168.1.10:8081"))
        self.assertTrue(pairing.is_allowed_pair_url("http://localhost:8081"))
        self.assertFalse(pairing.is_allowed_pair_url("https://example.com:8081"))
        self.assertFalse(pairing.is_allowed_pair_url("http://user:pass@100.64.0.1:8081"))
        self.assertFalse(pairing.is_allowed_pair_url("ftp://100.64.0.1:8081"))
        self.assertFalse(pairing.is_allowed_pair_url(""))

    def test_code_is_single_use_and_expires(self):
        t = 1_000_000.0
        code = pairing.create_pair_code(now=t)
        self.assertRegex(code, pairing.CODE_RE)
        ok, _ = pairing.verify_pair_code(code.lower(), "10.0.0.1", now=t + 5)
        self.assertTrue(ok)
        ok, msg = pairing.verify_pair_code(code, "10.0.0.1", now=t + 6)
        self.assertFalse(ok)
        self.assertIn("expired or already used", msg)

        code2 = pairing.create_pair_code(now=t)
        ok, _ = pairing.verify_pair_code(code2, "10.0.0.1", now=t + pairing.PAIR_TTL_SECONDS + 1)
        self.assertFalse(ok)

    def test_rate_limit(self):
        t = 1_000_000.0
        for _ in range(10):
            pairing.verify_pair_code("BADCODE1", "10.0.0.9", now=t)
        ok, msg = pairing.verify_pair_code("BADCODE1", "10.0.0.9", now=t + 1)
        self.assertFalse(ok)
        self.assertIn("Too many", msg)

    def test_payload_round_trip_validation(self):
        code = pairing.create_pair_code()
        payload = pairing.build_pair_payload("http://100.64.0.1:8081", "http://100.64.0.1:8888", code)
        parsed = pairing.parse_pair_payload(json.dumps(payload))
        self.assertEqual(parsed, payload)
        bad = dict(payload, portal="https://evil.example")
        self.assertIsNone(pairing.parse_pair_payload(json.dumps(bad)))
        self.assertIsNone(pairing.parse_pair_payload("not json"))
