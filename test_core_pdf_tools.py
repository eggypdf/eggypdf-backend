import io
import os
import tempfile
import unittest
from unittest import mock

from PIL import Image
from reportlab.pdfgen import canvas

import app as app_module


class CorePdfToolRegressionTests(unittest.TestCase):
    def setUp(self):
        app_module.app.config["TESTING"] = True
        self.client = app_module.app.test_client()

    def _pdf_bytes(self):
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=(300, 400))
        c.drawString(40, 340, "EggyPDF regression test")
        c.rect(40, 250, 180, 50)
        c.save()
        buf.seek(0)
        return buf.getvalue()

    def test_smart_and_legacy_modes_return_valid_pdf(self):
        from pypdf import PdfReader
        original = self._pdf_bytes()
        for level in ("smart", "low", "medium", "high"):
            with self.subTest(level=level):
                response = self.client.post(
                    "/api/compress",
                    data={"file": (io.BytesIO(original), "sample.pdf"), "level": level},
                    content_type="multipart/form-data",
                )
                self.assertEqual(response.status_code, 200, response.data[:200])
                self.assertEqual(len(PdfReader(io.BytesIO(response.data)).pages), 1)
                self.assertLessEqual(len(response.data), len(original))

    def test_smart_compress_reduces_image_heavy_pdf(self):
        from pypdf import PdfReader
        from reportlab.lib.utils import ImageReader
        import random
        rng = random.Random(123)
        image = Image.frombytes("RGB", (1600, 2000), rng.randbytes(1600 * 2000 * 3))
        jpeg = io.BytesIO()
        image.save(jpeg, format="JPEG", quality=95)
        jpeg.seek(0)
        doc = io.BytesIO()
        from reportlab import rl_config
        with mock.patch.object(rl_config, "useA85", False):
            c = canvas.Canvas(doc, pagesize=(300, 400))
            c.drawImage(ImageReader(jpeg), 0, 0, width=300, height=400)
        c.drawString(40, 340, "Text must survive")
        c.save()
        original = doc.getvalue()
        response = self.client.post("/api/compress",
            data={"file": (io.BytesIO(original), "image.pdf"), "level": "smart"},
            content_type="multipart/form-data")
        self.assertEqual(response.status_code, 200, response.data[:200])
        output = PdfReader(io.BytesIO(response.data))
        self.assertEqual(len(output.pages), 1)
        self.assertEqual(output.pages[0].extract_text(), PdfReader(io.BytesIO(original)).pages[0].extract_text())
        self.assertLess(len(response.data), len(original) * 0.8)

    def test_compress_timeout_returns_prompt_error(self):
        with mock.patch.object(app_module.subprocess, "run",
                               side_effect=app_module.subprocess.TimeoutExpired(cmd="worker", timeout=25)):
            response = self.client.post("/api/compress",
                data={"file": (io.BytesIO(self._pdf_bytes()), "sample.pdf"), "level": "smart"},
                content_type="multipart/form-data")
        self.assertEqual(response.status_code, 504)

    def test_compress_worker_failure_returns_error(self):
        with mock.patch.object(app_module.subprocess, "run", return_value=mock.Mock(returncode=1)):
            response = self.client.post("/api/compress",
                data={"file": (io.BytesIO(self._pdf_bytes()), "sample.pdf"), "level": "smart"},
                content_type="multipart/form-data")
        self.assertEqual(response.status_code, 422)

    def test_compress_invalid_level_rejected(self):
        response = self.client.post(
            "/api/compress",
            data={"file": (io.BytesIO(self._pdf_bytes()), "sample.pdf"), "level": "ultra"},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 400)

    def test_split_page_range_returns_valid_zip(self):
        from pypdf import PdfReader
        import zipfile

        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=(300, 400))
        for page in range(12):
            c.drawString(40, 340, f"Page {page+1}")
            c.showPage()
        c.save()
        response = self.client.post(
            "/api/split",
            data={"file": (io.BytesIO(buf.getvalue()), "sample.pdf"), "type": "range", "range": "3-6"},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200, response.data[:200])
        with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
            self.assertEqual(archive.namelist(), ["split_pages.pdf"])
            pages = PdfReader(io.BytesIO(archive.read("split_pages.pdf"))).pages
            self.assertEqual(len(pages), 4)

    def test_pdf_to_word_layout_mode_creates_docx(self):
        pdf_bytes = self._pdf_bytes()

        def fake_run(cmd, **kwargs):
            # Layout mode calls pdftoppm with a final output prefix.
            prefix = cmd[-1]
            image_path = prefix + "-1.jpg"
            Image.new("RGB", (600, 800), "white").save(image_path, "JPEG")
            return mock.Mock(returncode=0)

        with mock.patch.object(app_module.subprocess, "run", side_effect=fake_run):
            response = self.client.post(
                "/api/pdf-to-word",
                data={"file": (io.BytesIO(pdf_bytes), "sample.pdf"), "mode": "layout"},
                content_type="multipart/form-data",
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data.startswith(b"PK"))
        self.assertEqual(
            response.mimetype,
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )

    def test_pdf_to_word_rejects_unknown_mode(self):
        response = self.client.post(
            "/api/pdf-to-word",
            data={"file": (io.BytesIO(self._pdf_bytes()), "sample.pdf"), "mode": "unknown"},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 400)

    def test_upload_limit_returns_json(self):
        app_module.app.config["MAX_CONTENT_LENGTH"] = 16
        try:
            response = self.client.post(
                "/api/pdf-to-word",
                data={"file": (io.BytesIO(b"x" * 128), "large.pdf")},
                content_type="multipart/form-data",
            )
            self.assertEqual(response.status_code, 413)
            self.assertIn("Maximum upload size", response.get_json()["error"])
        finally:
            app_module.app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024


if __name__ == "__main__":
    unittest.main()
