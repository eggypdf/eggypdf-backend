import io
import shutil
import unittest

from docx import Document
from lxml import etree

import career_v2

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"


class _Upload:
    def __init__(self, data, name):
        self.filename, self._data = name, data

    def read(self, n):
        return self._data[:n]


class ResumeExtractTests(unittest.TestCase):
    def test_docx_text_boxes_and_header_are_read_once(self):
        d = Document()
        d.sections[0].header.paragraphs[0].text = "Sample Candidate sample@example.com"
        box = (f'<w:p xmlns:w="{W}" xmlns:mc="{MC}"><w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing>'
               '<w:txbxContent><w:p><w:r><w:t>Skills: Negotiation, CRM, Arabic and English</w:t></w:r></w:p></w:txbxContent>'
               '</w:drawing></mc:Choice><mc:Fallback><w:pict><w:txbxContent><w:p><w:r><w:t>Skills: Negotiation, CRM, Arabic and English</w:t>'
               '</w:r></w:p></w:txbxContent></w:pict></mc:Fallback></mc:AlternateContent></w:r></w:p>')
        d.element.body.insert(0, etree.fromstring(box))
        d.add_paragraph("Five years of B2B sales experience in Dubai retail.")
        buf = io.BytesIO()
        d.save(buf)
        text = career_v2.extract_resume_upload(_Upload(buf.getvalue(), "cv.docx"))
        self.assertEqual(text.count("Skills: Negotiation"), 1)
        self.assertIn("Sample Candidate", text)

    @unittest.skipUnless(shutil.which("tesseract") and shutil.which("pdftoppm"), "OCR tools not installed")
    def test_image_only_pdf_is_ocrd(self):
        from PIL import Image, ImageDraw, ImageFont
        img = Image.new("L", (1240, 1754), 255)
        draw = ImageDraw.Draw(img)
        try:
            font = ImageFont.truetype("DejaVuSans.ttf", 34)
        except OSError:
            font = ImageFont.load_default()
        for i, line in enumerate(["Sample Candidate", "Sales Executive", "Dubai, United Arab Emirates",
                                  "Five years of B2B sales experience managing key accounts."]):
            draw.text((90, 120 + i * 70), line, fill=0, font=font)
        buf = io.BytesIO()
        img.save(buf, "PDF", resolution=150)
        text = career_v2.extract_resume_upload(_Upload(buf.getvalue(), "scan.pdf"))
        self.assertIn("Sales Executive", text)

    def test_unreadable_file_explains_next_step(self):
        with self.assertRaises(ValueError) as ctx:
            career_v2.extract_resume_upload(_Upload(b"%PDF-1.4 broken", "x.pdf"))
        self.assertIn("paste the text", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
