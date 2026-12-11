"""
INDIHOMES_API_KEY is sent as "Authorization: Bearer <key>" on every IndiHomes
API call (project reads and createLead), and nothing is sent when it is unset.

IndiHomes was shut down in Dec 2026; propOG serves the same API at
/compat/indihomes/api/v1 and refuses requests without the token.

Run: python -m unittest tests.test_api_key_header -v
No network: urlopen is patched.
"""

import io
import json
import os
import unittest
from unittest import mock

import crm_service
import property_api


class _Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _capture():
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append(req)
        return _Resp(json.dumps({"success": True, "projects": [], "totalPages": 1}).encode())

    return seen, fake_urlopen


class ApiKeyHeaderTests(unittest.TestCase):
    def _env(self, **env):
        base = {"INDIHOMES_API_BASE": "http://propog.test/compat/indihomes/api/v1", "CRM_DRY_RUN": "false"}
        base.update(env)
        return mock.patch.dict(os.environ, base, clear=False)

    def test_property_read_sends_bearer_when_set(self):
        seen, fake = _capture()
        with self._env(INDIHOMES_API_KEY=" secret-token \n"), mock.patch("urllib.request.urlopen", fake):
            property_api.fetch_by_name("INV_GW_552")
        self.assertEqual(seen[0].get_header("Authorization"), "Bearer secret-token")
        self.assertEqual(seen[0].get_header("Accept"), "application/json")
        self.assertTrue(seen[0].full_url.startswith("http://propog.test/compat/indihomes/api/v1/fetchProjectByName?"))

    def test_property_read_sends_no_auth_when_unset(self):
        seen, fake = _capture()
        with self._env(INDIHOMES_API_KEY=""), mock.patch("urllib.request.urlopen", fake):
            property_api.fetch_by_id("abc")
        self.assertIsNone(seen[0].get_header("Authorization"))

    def test_create_lead_sends_bearer_when_set(self):
        seen, fake = _capture()
        with self._env(INDIHOMES_API_KEY="secret-token"), mock.patch("urllib.request.urlopen", fake):
            result = crm_service.push_lead({"name": "Test", "phone": "9800000001"})
        self.assertTrue(result["ok"])
        self.assertTrue(seen[0].full_url.endswith("/createLead"))
        self.assertEqual(seen[0].get_header("Authorization"), "Bearer secret-token")
        self.assertEqual(seen[0].get_header("Content-type"), "application/json")

    def test_create_lead_sends_no_auth_when_unset(self):
        seen, fake = _capture()
        with self._env(INDIHOMES_API_KEY=""), mock.patch("urllib.request.urlopen", fake):
            crm_service.push_lead({"name": "Test", "phone": "9800000001"})
        self.assertIsNone(seen[0].get_header("Authorization"))


if __name__ == "__main__":
    unittest.main()
