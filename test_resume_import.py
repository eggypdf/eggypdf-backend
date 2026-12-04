import io
import json
import unittest
from unittest.mock import patch

from flask import Flask

import resume_import

CV_TEXT = """Sample Candidate
sample@example.com | +971 50 000 0000 | Dubai, UAE
Sales Executive
Experience
Key Account Manager, Example LLC, Dubai — Jan 2020 to Present
- Managed 40 key accounts across Dubai and Abu Dhabi
"""


class _Resp:
    def __init__(self, status, body):
        self.status_code, self.ok, self._b = status, 200 <= status < 300, body

    def json(self):
        return self._b


def _gemini(obj):
    return _Resp(200, {"candidates": [{"content": {"parts": [{"text": json.dumps(obj)}]}}]})


class ImportTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(resume_import.resume_import_bp)
        self.client = app.test_client()
        resume_import._hits.clear()

    def _post(self, text=CV_TEXT, ip="1.1.1.1", device=None):
        data = {"resume": (io.BytesIO(text.encode()), "cv.txt")}
        if device:
            data["device"] = device
        return self.client.post("/api/resume/import", data=data,
                                content_type="multipart/form-data", headers={"X-Forwarded-For": ip})

    @patch("resume_import.career_ai._gemini_key", return_value="k")
    @patch("resume_import.requests.post")
    def test_ai_result_is_sanitized_to_builder_shape(self, post, _key):
        post.return_value = _gemini({
            "firstName": "Sample", "lastName": "Candidate", "email": "sample@example.com",
            "skills": ["CRM", "crm", "Negotiation"],
            "exps": [{"title": "Key Account Manager", "company": "Example LLC", "start": "Jan 2020", "end": "Present",
                      "desc": ["• Managed 40 key accounts", "- Weekly pipeline reviews"]},
                     {"title": "", "company": ""}],
            "langs": [{"name": "Arabic", "level": "fluent"}, {"name": "Urdu", "level": "mother tongue"}],
            "unexpected": "ignored",
        })
        r = self._post()
        data = r.get_json()
        self.assertEqual(r.status_code, 200, data)
        cv = data["resume"]
        self.assertFalse(data["partial"])
        self.assertEqual(cv["skills"], ["CRM", "Negotiation"])
        self.assertEqual(len(cv["exps"]), 1)
        self.assertEqual(cv["exps"][0]["desc"], "Managed 40 key accounts\nWeekly pipeline reviews")
        self.assertEqual(cv["langs"], [{"name": "Arabic", "level": "Fluent"}, {"name": "Urdu", "level": ""}])
        self.assertNotIn("unexpected", cv)

    @patch("resume_import.career_ai._gemini_key", return_value="")
    def test_without_ai_contact_details_still_fill(self, _key):
        data = self._post().get_json()
        self.assertTrue(data["partial"])
        cv = data["resume"]
        self.assertEqual((cv["firstName"], cv["lastName"]), ("Sample", "Candidate"))
        self.assertEqual(cv["email"], "sample@example.com")
        self.assertIn("971", cv["phone"])

    AI_OK = {"firstName": "Sample", "lastName": "Candidate", "email": "sample@example.com"}

    @patch("resume_import._viewer", return_value=(None, False))
    @patch("resume_import.career_ai._gemini_key", return_value="k")
    @patch("resume_import.requests.post")
    def test_free_users_get_one_import_per_day(self, post, _key, _viewer):
        post.return_value = _gemini(self.AI_OK)
        self.assertEqual(self._post(ip="2.2.2.2").status_code, 200)
        r = self._post(ip="2.2.2.2")
        self.assertEqual(r.status_code, 429)
        self.assertTrue(r.get_json()["upgrade"])
        self.assertEqual(self._post(ip="3.3.3.3").status_code, 200)

    @patch("resume_import._viewer", return_value=(None, False))
    @patch("resume_import.career_ai._gemini_key", return_value="k")
    @patch("resume_import.requests.post")
    def test_limit_follows_the_browser_not_a_shared_mobile_ip(self, post, _key, _viewer):
        post.return_value = _gemini(self.AI_OK)
        a, b = "a" * 24, "b" * 24
        self.assertEqual(self._post(ip="9.9.9.9", device=a).status_code, 200)
        self.assertEqual(self._post(ip="9.9.9.9", device=a).status_code, 429)   # same browser: blocked
        self.assertEqual(self._post(ip="9.9.9.9", device=b).status_code, 200)   # another phone on the same carrier IP: fine
        for i in range(resume_import.FREE_IP_LIMIT - 2):
            self.assertEqual(self._post(ip="9.9.9.9", device=f"{i:024d}").status_code, 200)
        self.assertEqual(self._post(ip="9.9.9.9", device="c" * 24).status_code, 429)  # per-IP backstop

    @patch("resume_import._viewer", return_value=(None, False))
    @patch("resume_import.career_ai._gemini_key", return_value="")
    def test_import_without_ai_does_not_use_up_the_free_import(self, _key, _viewer):
        self.assertTrue(self._post(ip="7.7.7.7").get_json()["partial"])
        self.assertEqual(self._post(ip="7.7.7.7").status_code, 200)

    @patch("resume_import._viewer", return_value=(None, False))
    def test_unreadable_file_does_not_use_up_the_free_import(self, _viewer):
        with patch("resume_import.extract_resume_upload", side_effect=ValueError("We couldn't read that file.")):
            self.assertEqual(self._post(ip="8.8.8.8").status_code, 400)
        with patch("resume_import.career_ai._gemini_key", return_value="k"), \
             patch("resume_import.requests.post", return_value=_gemini(self.AI_OK)):
            self.assertEqual(self._post(ip="8.8.8.8").status_code, 200)

    @patch("resume_import._viewer", return_value=("free-user", False))
    @patch("resume_import.career_ai._gemini_key", return_value="k")
    @patch("resume_import.requests.post")
    def test_free_account_limit_follows_the_account_across_networks(self, post, _key, _viewer):
        post.return_value = _gemini(self.AI_OK)
        self.assertEqual(self._post(ip="4.4.4.4").status_code, 200)
        self.assertEqual(self._post(ip="5.5.5.5").status_code, 429)

    @patch("resume_import._viewer", return_value=("pro-user", True))
    @patch("resume_import.career_ai._gemini_key", return_value="k")
    @patch("resume_import.requests.post")
    def test_career_pro_gets_eight_per_hour(self, post, _key, _viewer):
        post.return_value = _gemini(self.AI_OK)
        for _ in range(resume_import.PRO_LIMIT):
            self.assertEqual(self._post(ip="6.6.6.6").status_code, 200)
        self.assertEqual(self._post(ip="6.6.6.6").status_code, 429)

    def test_missing_file(self):
        r = self.client.post("/api/resume/import", data={}, content_type="multipart/form-data")
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
