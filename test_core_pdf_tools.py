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

    @unittest.skipUnless(app_module.GS_BIN, "Ghostscript not installed")
    def test_ghostscript_handles_images_smart_pass_skips(self):
        """Transparent PNG images (SMask) and owner-locked files used to come back unchanged."""
        from pypdf import PdfReader, PdfWriter
        from reportlab.lib.utils import ImageReader
        import random
        rng = random.Random(7)
        image = Image.frombytes("RGBA", (1800, 1800), rng.randbytes(1800 * 1800 * 4))
        png = io.BytesIO()
        image.save(png, format="PNG")
        png.seek(0)
        doc = io.BytesIO()
        c = canvas.Canvas(doc, pagesize=(400, 400))
        c.drawImage(ImageReader(png), 0, 0, width=400, height=400, mask="auto")
        c.drawString(40, 340, "Text must survive")
        c.save()
        plain = doc.getvalue()
        locked = io.BytesIO()
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(plain)))
        writer.encrypt(user_password="", owner_password="owner", algorithm="AES-128")
        writer.write(locked)
        for name, original in (("transparent.pdf", plain), ("locked.pdf", locked.getvalue())):
            with self.subTest(name=name):
                response = self.client.post("/api/compress",
                    data={"file": (io.BytesIO(original), name), "level": "smart"},
                    content_type="multipart/form-data")
                self.assertEqual(response.status_code, 200, response.data[:200])
                output = PdfReader(io.BytesIO(response.data))
                self.assertEqual(len(output.pages), 1)
                self.assertIn("Text must survive", output.pages[0].extract_text())
                self.assertLess(len(response.data), len(original) * 0.5)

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


class ToolsAuditRegressionTests(unittest.TestCase):
    """Bugs found in the December 2026 manual tool audit."""

    def setUp(self):
        app_module.app.config["TESTING"] = True
        self.client = app_module.app.test_client()

    def _pdf(self, pages=3, rotate=0):
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=(595, 842))
        for i in range(pages):
            c.drawString(72, 760, f"Audit page {i + 1}")
            c.showPage()
        c.save()
        if not rotate:
            return buf.getvalue()
        from pypdf import PdfReader, PdfWriter
        w = PdfWriter(clone_from=PdfReader(io.BytesIO(buf.getvalue())))
        for p in w.pages:
            p.rotate(rotate)
        out = io.BytesIO()
        w.write(out)
        return out.getvalue()

    def _post(self, route, data):
        return self.client.post(route, data=data, content_type="multipart/form-data")

    def test_watermark_and_page_numbers_work_on_pypdf_7(self):
        from pypdf import PdfReader
        for rotate in (0, 90):
            r = self._post("/api/watermark", {"file": (io.BytesIO(self._pdf(rotate=rotate)), "a.pdf"), "text": "DRAFT"})
            self.assertEqual(r.status_code, 200, r.data[:200])
            self.assertIn("DRAFT", PdfReader(io.BytesIO(r.data)).pages[0].extract_text())
            r = self._post("/api/page-numbers", {"file": (io.BytesIO(self._pdf(rotate=rotate)), "a.pdf"),
                                                 "prefix": "Page", "start_from": "1", "position": "bottom-center"})
            self.assertEqual(r.status_code, 200, r.data[:200])
            texts = [p.extract_text() for p in PdfReader(io.BytesIO(r.data)).pages]
            self.assertIn("Page 1", texts[0])
            self.assertIn("Page 3", texts[2])

    def test_page_numbers_rejects_bad_start(self):
        r = self._post("/api/page-numbers", {"file": (io.BytesIO(self._pdf()), "a.pdf"), "start_from": "abc"})
        self.assertEqual(r.status_code, 400)

    def test_transparent_png_gets_white_background(self):
        img = Image.new("RGBA", (400, 300), (0, 0, 0, 0))
        img.paste((10, 120, 200, 255), (100, 100, 300, 200))
        png = io.BytesIO()
        img.save(png, "PNG")
        for route in ("/api/png-to-pdf", "/api/jpg-to-pdf"):
            r = self._post(route, {"files": (io.BytesIO(png.getvalue()), "t.png")})
            self.assertEqual(r.status_code, 200, r.data[:200])
            import pikepdf
            with pikepdf.open(io.BytesIO(r.data)) as pdf:
                image = next(iter(pdf.pages[0].images.values()))
                pil = pikepdf.PdfImage(image).as_pil_image().convert("RGB")
                self.assertEqual(pil.getpixel((5, 5)), (255, 255, 255))

    def test_split_drops_unused_shared_resources(self):
        import pikepdf, zipfile
        pdf = pikepdf.open(io.BytesIO(self._pdf(pages=20)))
        blob = pdf.make_stream(os.urandom(512 * 1024))
        font = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1,
                                                    BaseFont=pikepdf.Name.Helvetica, Junk=blob))
        for page in pdf.pages:
            page.Resources.Font["/FUnused"] = font
        src = io.BytesIO()
        pdf.save(src)
        r = self._post("/api/split", {"file": (io.BytesIO(src.getvalue()), "b.pdf"), "type": "all"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(zipfile.ZipFile(io.BytesIO(r.data)).namelist()), 20)
        self.assertLess(len(r.data), 2 * 1024 * 1024)  # was 20 x 512 KB before
