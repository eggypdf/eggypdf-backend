"""AI round limits, CV extraction limits, CORS allowlist and safer errors."""
import io
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import account_routes
import launch_hardening
import usage_limits
from flask import Flask

import career_free_routes
from app import app as pdf_app


def _ai_app():
    # A small app of its own, so these tests do not change the shared one.
    a = Flask(__name__)
    a.add_url_rule("/api/ai-suggestions", "ai", launch_hardening._free_ai_suggestions, methods=["POST"])
    a.register_blueprint(career_free_routes.career_free_bp)
    return a

DEVICE = "dev_abcdefghijklmnop1234"


def _ai(client, **body):
    payload = {"job_title": "Sales Executive", "type": "summary", "device": DEVICE, "section_key": "summary"}
    payload.update(body)
    return client.post("/api/ai-suggestions", json=payload, headers={"X-Forwarded-For": "203.0.113.7"})


class FreeAiRoundTests(unittest.TestCase):
    def setUp(self):
        usage_limits.reset()
        self.client = _ai_app().test_client()
        self.env = patch.dict(os.environ, {"GEMINI_API_KEY": "k"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        usage_limits.reset()

    @patch("launch_hardening.usage_limits.viewer", return_value=(None, False))
    @patch("launch_hardening._gemini_list", return_value=["a option one", "b option two", "c option three", "d option four"])
    def test_free_user_gets_two_rounds_per_section(self, gemini, _viewer):
        self.assertEqual(_ai(self.client).status_code, 200)
        r2 = _ai(self.client, round=2)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["rounds_used"], 2)
        r3 = _ai(self.client, round=3)
        self.assertEqual(r3.status_code, 429)
        self.assertTrue(r3.get_json()["upgrade"])
        self.assertIn("2 free AI rounds", r3.get_json()["error"])
        # Old pages add a word to the title for round 2: same section, still blocked.
        self.assertEqual(_ai(self.client, job_title="Sales Executive experienced").status_code, 429)
        # A different section has its own 2 rounds.
        self.assertEqual(_ai(self.client, type="bullets", section_key="exp-0").status_code, 200)
        self.assertEqual(gemini.call_count, 3)

    @patch("launch_hardening.usage_limits.viewer", return_value=("u1", True))
    @patch("launch_hardening._gemini_list", return_value=["a option one", "b option two", "c option three", "d option four"])
    def test_pro_user_gets_three_rounds(self, _gemini, _viewer):
        for _ in range(3):
            self.assertEqual(_ai(self.client).status_code, 200)
        r = _ai(self.client)
        self.assertEqual(r.status_code, 429)
        self.assertIn("all 3 AI rounds", r.get_json()["error"])
        self.assertNotIn("upgrade", r.get_json())

    @patch("launch_hardening.usage_limits.viewer", return_value=(None, False))
    @patch("launch_hardening._gemini_list", side_effect=RuntimeError("AI is busy right now. Please try again in a minute."))
    def test_failed_generation_does_not_use_a_round(self, _gemini, _viewer):
        for _ in range(3):
            self.assertEqual(_ai(self.client).status_code, 503)
        self.assertEqual(usage_limits.used(f"ai-day:device:{DEVICE}", usage_limits.DAY), 0)

    @patch("launch_hardening.usage_limits.viewer", return_value=(None, False))
    @patch("launch_hardening._gemini_list", return_value=["a option one", "b option two", "c option three", "d option four"])
    def test_daily_device_cap_and_burst_guard(self, _gemini, _viewer):
        with patch.object(launch_hardening, "AI_IP_PER_MINUTE", 1000):
            codes = [_ai(self.client, section_key=f"exp-{i}").status_code for i in range(launch_hardening.FREE_AI_DEVICE_DAILY + 1)]
        self.assertEqual(codes.count(200), launch_hardening.FREE_AI_DEVICE_DAILY)
        self.assertEqual(codes[-1], 429)
        usage_limits.reset()
        codes = [_ai(self.client, section_key=f"s-{i}").status_code for i in range(launch_hardening.AI_IP_PER_MINUTE + 1)]
        self.assertEqual(codes[-1], 429)


class AtsExtractLimitTests(unittest.TestCase):
    def setUp(self):
        usage_limits.reset()
        self.client = _ai_app().test_client()

    @patch("career_free_routes.extract_resume_upload", return_value="Sample Candidate\nSales Executive")
    def test_extract_is_rate_limited_per_ip(self, _extract):
        codes = []
        for _ in range(5):
            r = self.client.post("/api/career/ats/extract-resume",
                                 data={"resume": (io.BytesIO(b"x"), "cv.txt")},
                                 headers={"X-Forwarded-For": "198.51.100.9"})
            codes.append(r.status_code)
        self.assertEqual(codes[:4], [200] * 4)
        self.assertEqual(codes[4], 429)


class CorsAndErrorTests(unittest.TestCase):
    def setUp(self):
        self.client = pdf_app.test_client()

    def test_only_eggypdf_origins_are_allowed(self):
        ok = self.client.get("/", headers={"Origin": "https://eggypdf.com"})
        self.assertEqual(ok.headers.get("Access-Control-Allow-Origin"), "https://eggypdf.com")
        www = self.client.options("/api/merge", headers={"Origin": "https://www.eggypdf.com"})
        self.assertEqual(www.headers.get("Access-Control-Allow-Origin"), "https://www.eggypdf.com")
        bad = self.client.options("/api/merge", headers={"Origin": "https://evil.example"})
        self.assertIsNone(bad.headers.get("Access-Control-Allow-Origin"))
        self.assertIsNone(bad.headers.get("Access-Control-Allow-Credentials"))

    def test_debug_model_list_is_gone(self):
        self.assertNotIn("list_ai_models", pdf_app.view_functions)

    def test_tool_errors_do_not_leak_paths(self):
        r = self.client.post("/api/rotate", data={"file": (io.BytesIO(b"not a pdf"), "a.pdf"), "angle": "90"})
        if r.status_code == 500:
            msg = r.get_json()["error"]
            self.assertNotIn("/tmp", msg)
            self.assertIn("Please try another file", msg)


class ProtectPdfTests(unittest.TestCase):
    def test_protect_uses_aes_256(self):
        from pypdf import PdfReader, PdfWriter
        w = PdfWriter(); w.add_blank_page(200, 200); buf = io.BytesIO(); w.write(buf)
        r = pdf_app.test_client().post("/api/protect", data={"file": (io.BytesIO(buf.getvalue()), "a.pdf"), "password": "secret1"})
        self.assertEqual(r.status_code, 200, r.data[:200])
        out = PdfReader(io.BytesIO(r.data))
        self.assertTrue(out.is_encrypted)
        self.assertEqual(int(out.trailer["/Encrypt"]["/V"]), 5)   # AES-256
        self.assertTrue(out.decrypt("secret1"))


class LegacyGrantTests(unittest.TestCase):
    @patch("account_routes._cfg", return_value=("https://db.example", "anon", "service"))
    @patch("account_routes.get_career_entitlement", return_value={"status": "active", "access_ends_at": None, "plan": "basic"})
    @patch("account_routes.requests.post")
    def test_active_account_is_not_overwritten(self, post, _get, _cfg):
        row = account_routes.grant_career_pro("u1", product_id="legacy", checkout_id="cks_1")
        self.assertEqual(row["plan"], "basic")
        post.assert_not_called()

    @patch("account_routes._service_headers", return_value={})
    @patch("account_routes._cfg", return_value=("https://db.example", "anon", "service"))
    @patch("account_routes.get_career_entitlement", return_value=None)
    @patch("account_routes.requests.post")
    def test_new_legacy_grant_always_ends(self, post, _get, _cfg, _headers):
        post.return_value.ok = True
        post.return_value.json.return_value = []
        row = account_routes.grant_career_pro("u1", product_id="legacy", checkout_id="cks_1")
        ends = datetime.fromisoformat(row["access_ends_at"])
        days = (ends - datetime.now(timezone.utc)).days
        self.assertIn(days, (6, 7))


if __name__ == "__main__":
    unittest.main()
