import base64
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from flask import Flask

import account_routes
import launch_hardening
import resume_pdf

HTML = ("<!DOCTYPE html><html><head><style>body{font-family:sans-serif}</style></head><body>"
        "<h1>Sample Candidate</h1><p>Sales Executive in Dubai with five years of B2B experience.</p>"
        "<img src='file:///etc/passwd'><img src='http://169.254.169.254/latest/meta-data'></body></html>")


class EntitlementExpiryTests(unittest.TestCase):
    def test_expired_starter_is_not_pro(self):
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        future = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
        self.assertFalse(account_routes.entitlement_active({"status": "active", "access_ends_at": past}))
        self.assertTrue(account_routes.entitlement_active({"status": "active", "access_ends_at": future}))
        self.assertTrue(account_routes.entitlement_active({"status": "active", "access_ends_at": None}))
        self.assertFalse(account_routes.entitlement_active({"status": "refunded"}))
        self.assertFalse(account_routes.entitlement_active(None))


class ResumePdfTests(unittest.TestCase):
    def test_pdf_has_real_text_and_blocks_local_and_network_files(self):
        pdf = resume_pdf.render_resume_pdf(HTML)
        self.assertTrue(pdf.startswith(b"%PDF"))
        from pypdf import PdfReader
        import io
        text = PdfReader(io.BytesIO(pdf)).pages[0].extract_text()
        self.assertIn("Sales Executive", text)
        self.assertNotIn("root:", text)
        fetcher = resume_pdf._make_fetcher()
        for url in ("file:///etc/passwd", "http://169.254.169.254/", "https://evil.example/x.png",
                    "ftp://fonts.googleapis.com/x"):
            with self.assertRaises(Exception, msg=url):
                fetcher.fetch(url)

    def test_inline_images_only_png_jpeg_webp_with_matching_bytes(self):
        png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 40).decode()
        resume_pdf._check_data_url("data:image/png;base64," + png)  # allowed
        eps = base64.b64encode(b"%!PS-Adobe-3.0 EPSF-3.0\n" + b"x" * 40).decode()
        for url in ("data:application/postscript;base64," + eps,
                    "data:image/png;base64," + eps,          # EPS disguised as PNG
                    "data:image/x-eps;base64," + eps,
                    "data:image/tiff;base64," + png):
            with self.assertRaises(resume_pdf.ResumePdfError, msg=url[:40]):
                resume_pdf._check_data_url(url)

    def test_disguised_eps_image_does_not_break_rendering(self):
        eps = base64.b64encode(b"%!PS-Adobe-3.0 EPSF-3.0\n" + b"x" * 40).decode()
        html = HTML.replace("</body>", f"<img src='data:image/png;base64,{eps}'></body>")
        pdf = resume_pdf.render_resume_pdf(html)
        self.assertTrue(pdf.startswith(b"%PDF"))

    def test_empty_and_oversized(self):
        with self.assertRaises(resume_pdf.ResumePdfError):
            resume_pdf.render_resume_pdf("  ")
        with self.assertRaises(resume_pdf.ResumePdfError):
            resume_pdf.render_resume_pdf("x" * (resume_pdf.MAX_HTML_BYTES + 1))


class EmailRouteTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.add_url_rule("/email", "email", launch_hardening._career_email_resume, methods=["POST"])
        self.client = app.test_client()
        launch_hardening._email_sends.clear()
        self.env = patch.dict(os.environ, {"BREVO_API_KEY": "k", "BREVO_SENDER_EMAIL": "hello@eggypdf.com"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    @patch("launch_hardening.requests.post")
    @patch("resume_routes._career_user", return_value={"id": "u1", "email": "owner@example.com"})
    def test_any_recipient_gets_text_pdf_with_reply_to_owner(self, _user, post):
        post.return_value.ok = True
        r = self.client.post("/email", json={"recipient_email": "HR@Company.ae", "html": HTML,
                                             "filename": "Sample_Candidate_Resume.pdf", "candidate_name": "Sample Candidate"})
        self.assertEqual(r.status_code, 200, r.get_json())
        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["to"], [{"email": "hr@company.ae"}])
        self.assertEqual(sent["replyTo"]["email"], "owner@example.com")
        self.assertIn("Sample Candidate", sent["subject"])
        pdf = base64.b64decode(sent["attachment"][0]["content"])
        self.assertTrue(pdf.startswith(b"%PDF"))

    @patch("resume_routes._career_user", side_effect=PermissionError("Career Pro is required for this feature."))
    def test_free_users_cannot_send(self, _user):
        r = self.client.post("/email", json={"recipient_email": "a@b.co", "html": HTML})
        self.assertEqual(r.status_code, 403)

    @patch("launch_hardening.requests.post")
    @patch("resume_routes._career_user", return_value={"id": "u2", "email": "o@example.com"})
    def test_hourly_limit(self, _user, post):
        post.return_value.ok = True
        for _ in range(10):
            self.assertEqual(self.client.post("/email", json={"recipient_email": "a@b.co", "html": HTML}).status_code, 200)
        self.assertEqual(self.client.post("/email", json={"recipient_email": "a@b.co", "html": HTML}).status_code, 429)


if __name__ == "__main__":
    unittest.main()
