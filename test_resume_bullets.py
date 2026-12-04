import json
import unittest
from unittest.mock import patch

from flask import Flask

import career_credit_patch
import resume_bullets

NOTES = "Handled 40 key accounts in Dubai. Did weekly pipeline reviews with the sales team. Trained new staff."


class _Resp:
    def __init__(self, status, body):
        self.status_code, self.ok, self._b = status, 200 <= status < 300, body

    def json(self):
        return self._b


def _gemini(obj):
    return _Resp(200, {"candidates": [{"content": {"parts": [{"text": json.dumps(obj)}]}}]})


class BulletTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(resume_bullets.resume_bullets_bp)
        self.client = app.test_client()

    def _post(self, **kw):
        body = {"title": "Key Account Manager", "company": "Example LLC", "notes": NOTES,
                "keywords": ["Salesforce CRM", "Key account management"], **kw}
        return self.client.post("/api/resume/rewrite-bullets", json=body)

    @patch("resume_bullets._viewer_is_pro", return_value=False)
    def test_free_users_are_offered_career_pro(self, _pro):
        r = self._post()
        self.assertEqual(r.status_code, 403)
        self.assertTrue(r.get_json()["upgrade"])

    @patch("resume_bullets._viewer_is_pro", return_value=True)
    @patch("resume_bullets.career_ai._gemini_key", return_value="k")
    @patch("resume_bullets.requests.post")
    def test_invented_numbers_are_removed(self, post, _key, _pro):
        post.return_value = _gemini({"bullets": [
            "• Managed 40 key accounts across Dubai.",
            "Increased revenue by 35% through pipeline reviews",
            "Led weekly pipeline reviews with the sales team",
            "Trained new staff members on sales processes"],
            "used_keywords": ["Key account management", "Something else"]})
        data = self._post().get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["bullets"][0], "Managed 40 key accounts across Dubai")
        self.assertFalse(any("35%" in b for b in data["bullets"]))
        self.assertEqual(data["dropped"], 1)
        self.assertEqual(data["used_keywords"], ["Key account management"])

    @patch("resume_bullets._viewer_is_pro", return_value=True)
    def test_needs_notes(self, _pro):
        self.assertEqual(self._post(notes="sales").status_code, 400)

    @patch("resume_bullets._viewer_is_pro", return_value=True)
    @patch("resume_bullets.career_ai._gemini_key", return_value="k")
    @patch("resume_bullets.requests.post", return_value=_Resp(500, {}))
    def test_ai_failure_is_5xx_so_credits_are_refunded(self, _post, _key, _pro):
        self.assertEqual(self._post().status_code, 503)

    def test_endpoint_is_charged_10_credits(self):
        self.assertEqual(career_credit_patch.COSTS["resume_bullets.rewrite_bullets"], (10, "bullet_writer"))


if __name__ == "__main__":
    unittest.main()
