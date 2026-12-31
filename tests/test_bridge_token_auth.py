"""Characterization tests for BRIDGE_API_TOKEN enforcement (X-Bridge-Token)."""
import unittest
from unittest import mock

import httpx

import server


class BridgeTokenAuthTests(unittest.IsolatedAsyncioTestCase):
    TOKEN = "test-bridge-token-not-a-real-secret"

    async def _request(self, method, path, headers=None, json_body=None):
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            return await client.request(method, path, headers=headers or {}, json=json_body)

    async def test_health_stays_open_without_token(self):
        with mock.patch.object(server, "BRIDGE_API_TOKEN", self.TOKEN):
            res = await self._request("GET", "/api/health")
        self.assertEqual(res.status_code, 200)

    async def test_command_api_requires_token(self):
        with mock.patch.object(server, "BRIDGE_API_TOKEN", self.TOKEN):
            denied = await self._request("POST", "/api/command", json_body={"command": "echo ok"})
            self.assertEqual(denied.status_code, 401)
            allowed = await self._request(
                "POST", "/api/command",
                headers={"X-Bridge-Token": self.TOKEN},
                json_body={"command": ""},
            )
            self.assertNotEqual(allowed.status_code, 401)

    async def test_chat_apis_require_token(self):
        with mock.patch.object(server, "BRIDGE_API_TOKEN", self.TOKEN):
            for path in ("/api/chat", "/api/chat/jobs", "/api/chat/pure/jobs"):
                denied = await self._request("POST", path, json_body={"prompt": ""})
                self.assertEqual(denied.status_code, 401, path)
                allowed = await self._request(
                    "POST", path,
                    headers={"X-Bridge-Token": self.TOKEN},
                    json_body={"prompt": ""},
                )
                self.assertNotEqual(allowed.status_code, 401, path)
            listed = await self._request("GET", "/api/chat/jobs?limit=1")
            self.assertEqual(listed.status_code, 401)

    async def test_wrong_token_rejected_and_version_reports_auth(self):
        with mock.patch.object(server, "BRIDGE_API_TOKEN", self.TOKEN):
            denied = await self._request("GET", "/api/chat/jobs?limit=1",
                                         headers={"X-Bridge-Token": "wrong"})
            self.assertEqual(denied.status_code, 401)
            version = await self._request("GET", "/api/version",
                                          headers={"X-Bridge-Token": self.TOKEN})
            self.assertEqual(version.status_code, 200)
            self.assertTrue(version.json()["auth_enabled"])


if __name__ == "__main__":
    unittest.main()
