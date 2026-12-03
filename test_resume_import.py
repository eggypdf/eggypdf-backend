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

    def _post(self, text=CV_TEXT, ip="1.1.1.1"):
        return self.client.post("/api/resume/import", data={"resume": (io.BytesIO(text.encode()), "cv.txt")},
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

    @patch("resume_import._viewer", return_value=(None, False))
    @patch("resume_import.career_ai._gemini_key", return_value="")
    def test_free_users_get_one_import_per_day(self, _key, _viewer):
        self.assertEqual(self._post(ip="2.2.2.2").status_code, 200)
        r = self._post(ip="2.2.2.2")
        self.assertEqual(r.status_code, 429)
        self.assertTrue(r.get_json()["upgrade"])
        self.assertEqual(self._post(ip="3.3.3.3").status_code, 200)

    @patch("resume_import._viewer", return_value=("free-user", False))
    @patch("resume_import.career_ai._gemini_key", return_value="")
    def test_free_account_limit_follows_the_account_across_networks(self, _key, _viewer):
        self.assertEqual(self._post(ip="4.4.4.4").status_code, 200)
        self.assertEqual(self._post(ip="5.5.5.5").status_code, 429)

    @patch("resume_import._viewer", return_value=("pro-user", True))
    @patch("resume_import.career_ai._gemini_key", return_value="")
    def test_career_pro_gets_eight_per_hour(self, _key, _viewer):
        for _ in range(resume_import.PRO_LIMIT):
            self.assertEqual(self._post(ip="6.6.6.6").status_code, 200)
        self.assertEqual(self._post(ip="6.6.6.6").status_code, 429)

    def test_missing_file(self):
        r = self.client.post("/api/resume/import", data={}, content_type="multipart/form-data")
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
