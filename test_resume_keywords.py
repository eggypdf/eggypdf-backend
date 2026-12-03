import json
import unittest
from unittest.mock import patch

from flask import Flask

import resume_keywords

JD = """Key Account Manager - Dubai
We are hiring a Key Account Manager to grow distributor partnerships in the UAE.
Requirements: 3+ years in FMCG sales, Salesforce CRM, Microsoft Excel (pivot tables),
valid UAE driving licence, fluent English and Arabic. Key account management experience is essential.
Key account management of retail chains. Salesforce CRM reporting every week."""


class _Resp:
    def __init__(self, status, body):
        self.status_code, self.ok, self._b = status, 200 <= status < 300, body

    def json(self):
        return self._b


class KeywordTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(resume_keywords.resume_keywords_bp)
        self.client = app.test_client()
        resume_keywords._hits.clear()

    def _post(self, text=JD, ip="1.1.1.1"):
        return self.client.post("/api/resume/keywords", json={"job_description": text}, headers={"X-Forwarded-For": ip})

    @patch("resume_keywords.career_ai._gemini_key", return_value="k")
    @patch("resume_keywords.requests.post")
    def test_ai_keywords_sanitized(self, post, _key):
        out = {"job_title": "Key Account Manager", "keywords": [
            {"term": "Salesforce CRM", "type": "tool", "importance": "high"},
            {"term": "salesforce crm", "type": "tool"},
            {"term": "UAE driving licence", "type": "license", "importance": "HIGH"},
            {"term": "this is far too long to be a real keyword term", "type": "skill"},
            "Arabic"]}
        post.return_value = _Resp(200, {"candidates": [{"content": {"parts": [{"text": json.dumps(out)}]}}]})
        data = self._post().get_json()
        self.assertFalse(data["partial"])
        terms = [k["term"] for k in data["keywords"]]
        self.assertEqual(terms, ["Salesforce CRM", "UAE driving licence", "Arabic"])
        self.assertEqual(data["keywords"][1]["importance"], "high")

    @patch("resume_keywords.career_ai._gemini_key", return_value="")
    def test_fallback_finds_repeated_terms(self, _key):
        data = self._post().get_json()
        self.assertTrue(data["partial"])
        terms = " ".join(k["term"].lower() for k in data["keywords"])
        self.assertIn("salesforce", terms)
        self.assertIn("account", terms)

    def test_too_short(self):
        self.assertEqual(self._post("Sales job").status_code, 400)

    @patch("resume_keywords.career_ai._gemini_key", return_value="")
    def test_rate_limit(self, _key):
        for _ in range(resume_keywords.LIMIT_PER_HOUR):
            self.assertEqual(self._post(ip="9.9.9.9").status_code, 200)
        self.assertEqual(self._post(ip="9.9.9.9").status_code, 429)


if __name__ == "__main__":
    unittest.main()
