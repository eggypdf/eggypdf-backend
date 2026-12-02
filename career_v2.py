"""Career Pro V2 helpers: upload extraction and truthful resume optimization."""
from __future__ import annotations

import io
import json
import os
import re
from difflib import SequenceMatcher

import requests

from career_engine import analyze_resume

MAX_UPLOAD_BYTES = 8 * 1024 * 1024


MIN_GOOD_CHARS = 200
OCR_MAX_PAGES = 4
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")


def _text_quality(text: str) -> float:
    """Share of non-space characters that are letters/digits (garbage fonts score low)."""
    chars = [c for c in (text or "") if not c.isspace()]
    if not chars:
        return 0.0
    good = sum(1 for c in chars if c.isalnum() or c in ".,;:@+-()/&'%|#")
    return good / len(chars)


def _usable(text: str) -> bool:
    return len((text or "").strip()) >= MIN_GOOD_CHARS and _text_quality(text) >= 0.75


def _pdf_text_pypdf(raw: bytes) -> str:
    try:
        from pypdf import PdfReader
        return "\n\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(raw)).pages).strip()
    except Exception:
        return ""


def _pdf_text_mupdf(raw: bytes) -> str:
    try:
        try:
            import pymupdf as fitz  # PyMuPDF >= 1.24
        except ImportError:
            import fitz
        with fitz.open(stream=raw, filetype="pdf") as doc:
            return "\n\n".join(page.get_text("text", sort=True) for page in doc).strip()
    except Exception:
        return ""


def _tesseract(image_path: str) -> str:
    import subprocess
    try:
        out = subprocess.run(
            ["tesseract", image_path, "stdout", "-l", "eng", "--psm", "3"],
            capture_output=True, timeout=45, check=False,
        )
        return out.stdout.decode("utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _ocr_pdf(raw: bytes) -> str:
    """OCR for image-only PDFs (scans, phone photos, canvas-exported CVs)."""
    import glob
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "in.pdf")
        with open(src, "wb") as fh:
            fh.write(raw)
        try:
            subprocess.run(
                ["pdftoppm", "-r", "220", "-gray", "-png", "-f", "1", "-l", str(OCR_MAX_PAGES), src, os.path.join(tmp, "p")],
                capture_output=True, timeout=60, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        pages = sorted(glob.glob(os.path.join(tmp, "p*.png")))
        return "\n\n".join(_tesseract(pg).strip() for pg in pages).strip()


def _ocr_image(raw: bytes) -> str:
    import tempfile
    from PIL import Image, ImageOps
    with tempfile.TemporaryDirectory() as tmp:
        try:
            img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("L")
        except Exception:
            raise ValueError("This image could not be opened. Upload a JPG or PNG photo of your resume.")
        if max(img.size) < 1600:  # small phone screenshots OCR better when upscaled
            scale = 1600 / max(img.size)
            img = img.resize((round(img.width * scale), round(img.height * scale)))
        path = os.path.join(tmp, "img.png")
        img.save(path)
        return _tesseract(path).strip()


def _docx_text(raw: bytes) -> str:
    """All visible text, including text boxes, tables, headers and footers.

    python-docx's ``paragraphs`` misses text boxes, which many Canva/Word CV
    templates use for the whole layout.
    """
    from docx import Document
    from docx.oxml.ns import qn

    d = Document(io.BytesIO(raw))
    fallback_tag = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"

    def lines_from(root):
        out = []
        for p in root.iter(qn("w:p")):
            parent, skip = p.getparent(), False
            while parent is not None:  # skip duplicate legacy copies of text boxes
                if parent.tag == fallback_tag:
                    skip = True
                    break
                parent = parent.getparent()
            if skip:
                continue
            own = []
            for t in p.iter(qn("w:t")):
                anc = t.getparent()
                while anc is not None and anc.tag != qn("w:p"):
                    anc = anc.getparent()
                if anc is p:  # text of nested text-box paragraphs is read on its own
                    own.append(t.text or "")
            line = "".join(own).strip()
            if line:
                out.append(line)
        return out

    parts = []
    for section in d.sections:
        for hdr in (section.header, section.first_page_header):
            try:
                parts.extend(lines_from(hdr._element))
            except Exception:
                pass
    parts.extend(lines_from(d.element.body))
    for section in d.sections:
        try:
            parts.extend(lines_from(section.footer._element))
        except Exception:
            pass
    seen, unique = set(), []
    for line in parts:  # headers repeat per section
        if line not in seen:
            seen.add(line)
            unique.append(line)
    return "\n".join(unique).strip()


def extract_resume_upload(f):
    name = (f.filename or "").lower()
    raw = f.read(MAX_UPLOAD_BYTES + 1)
    if not raw:
        raise ValueError("The uploaded resume is empty.")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError("Resume file is too large. Please keep it under 8 MB.")

    if name.endswith(".pdf") or raw[:5] == b"%PDF-":
        text = _pdf_text_pypdf(raw)
        if not _usable(text):
            alt = _pdf_text_mupdf(raw)
            if len(alt.strip()) > len(text.strip()) or _text_quality(alt) > _text_quality(text):
                text = alt
        if not _usable(text):
            ocr = _ocr_pdf(raw)
            if len(ocr.strip()) > len(text.strip()):
                text = ocr
    elif name.endswith(".docx"):
        try:
            text = _docx_text(raw)
        except Exception:
            raise ValueError("This DOCX file could not be opened. Save it again from Word or upload a PDF.")
    elif name.endswith(".txt"):
        text = raw.decode("utf-8", errors="replace").strip()
    elif name.endswith(IMAGE_EXTS):
        text = _ocr_image(raw)
    elif name.endswith(".doc"):
        raise ValueError("Old .doc files are not supported. Save it as DOCX or PDF and upload again.")
    else:
        raise ValueError("Please upload a PDF, DOCX, TXT, JPG or PNG resume.")

    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) < 40 or _text_quality(text) < 0.5:
        raise ValueError(
            "We couldn't read text from this file, even with scanning. Make sure the resume is clear and "
            "not password-protected, or paste the text in the box below."
        )
    return text


def _compact_for_compare(text):
    return re.sub(r"\W+", " ", (text or "").lower()).strip()


def _change_ratio(original, rewritten):
    a = _compact_for_compare(original)
    b = _compact_for_compare(rewritten)
    if not a or not b:
        return 0
    similarity = SequenceMatcher(None, a, b).ratio()
    return max(0, min(100, round((1 - similarity) * 100)))


def _required_output(out):
    if not isinstance(out, dict):
        raise ValueError("Optimizer returned an invalid response.")
    list_keys = ("optimized_bullets", "skills_to_highlight", "keywords_to_review", "changes")
    for key in list_keys:
        if not isinstance(out.get(key), list):
            out[key] = []
        out[key] = [str(x).strip() for x in out[key] if str(x).strip()]
    for key in ("optimized_summary", "optimized_resume"):
        value = out.get(key)
        out[key] = str(value).strip() if value is not None else ""
    if not out["optimized_resume"]:
        raise ValueError("Optimizer did not return a complete rewritten resume.")
    return out


def _gemini_request(key, model, prompt):
    try:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}",
            json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"responseMimeType": "application/json", "temperature": 0.25, "maxOutputTokens": 8192}},
            timeout=45,
        )
    except requests.RequestException as exc:
        raise RuntimeError("The AI resume optimizer is temporarily unreachable. Please try again in a moment.") from exc
    if not r.ok:
        if r.status_code == 429:
            raise RuntimeError("The AI resume optimizer is busy right now. Please try again in a minute.")
        if r.status_code in (401, 403):
            raise RuntimeError("The AI resume optimizer is not authenticated correctly on the server.")
        raise RuntimeError(f"The AI resume optimizer failed on the server (HTTP {r.status_code}).")
    try:
        payload = r.json()
        candidates = payload.get("candidates") or []
        if not candidates:
            raise ValueError("No AI candidate returned.")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        if not parts or not parts[0].get("text"):
            raise ValueError("No AI text returned.")
        text = parts[0]["text"].strip()
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S)
        return _required_output(json.loads(text))
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("The AI resume optimizer returned an incomplete response. Please try again.") from exc


def _base_prompt(resume, job):
    return f"""You are EggyPDF Career Pro, a job-specific resume rewriting engine.

TASK
Rewrite the candidate's resume so it is materially stronger and more relevant to the target job while remaining completely truthful.

NON-NEGOTIABLE TRUTH RULES
- NEVER invent or assume facts.
- Preserve the candidate's employers, job titles, dates, education, locations and contact facts exactly unless only formatting changes.
- NEVER invent metrics, certifications, software/tools, skills, responsibilities, projects or achievements.
- A target-job keyword may be inserted only when the original resume contains direct evidence that the candidate has that skill/responsibility.
- If a job requirement is unsupported by the resume, put it in keywords_to_review instead of pretending the candidate has it.

REWRITE REQUIREMENTS
- optimized_resume must be a COMPLETE, copy-ready rewritten resume, not advice and not the original pasted back unchanged.
- Rewrite the professional summary around the strongest existing evidence that matches the target role.
- Rewrite experience descriptions/bullets into clearer, action-oriented language using only facts already present.
- Reorder or prioritize existing skills and experience when that improves relevance.
- Keep factual identity/contact/date lines intact.
- Make meaningful wording improvements wherever the source resume gives enough information to do so.
- optimized_bullets should contain the strongest rewritten experience bullets created from existing facts.
- skills_to_highlight must contain only skills already evidenced in the resume.
- changes must describe specific rewrites you actually made.

Return JSON only with exactly these keys:
optimized_summary (string)
optimized_bullets (array of strings)
skills_to_highlight (array of strings)
keywords_to_review (array of strings)
optimized_resume (string)
changes (array of strings)

ORIGINAL RESUME:
{resume}

TARGET JOB DESCRIPTION:
{job}
"""


def _revision_prompt(resume, job, first_output):
    return f"""You are revising a previous EggyPDF Career Pro attempt because it did not change the resume enough.

Produce a genuinely rewritten, copy-ready resume while preserving every factual claim. Do NOT invent anything. Change phrasing, prioritization and structure where supported by the source. The final optimized_resume must not simply repeat the original resume.

Use only the ORIGINAL RESUME as the factual source of truth. The TARGET JOB tells you what to emphasize, not what facts to invent.

Return JSON only with exactly these keys: optimized_summary, optimized_bullets, skills_to_highlight, keywords_to_review, optimized_resume, changes.

ORIGINAL RESUME:
{resume}

TARGET JOB DESCRIPTION:
{job}

PREVIOUS WEAK ATTEMPT:
{json.dumps(first_output, ensure_ascii=False)}
"""


def _score_context(analysis):
    k = analysis["keyword_analysis"]
    keyword_count = len(k.get("matched", [])) + len(k.get("missing", []))
    confidence = "low" if keyword_count < 5 else "medium" if keyword_count < 10 else "high"
    return {
        "resume_score": analysis["score"],
        "resume_score_label": analysis["score_label"],
        "keyword_match": k["match_percentage"],
        "matched_keywords": k.get("matched", []),
        "missing_keywords": k.get("missing", []),
        "job_keyword_count": keyword_count,
        "keyword_match_confidence": confidence,
    }


def _extract_summary(text):
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    heading = re.compile(r"^(professional\s+summary|summary|profile|professional\s+profile|objective|career\s+objective)$", re.I)
    stop = re.compile(r"^(experience|work\s+experience|professional\s+experience|employment|education|skills|technical\s+skills|core\s+competencies|projects|certifications?)$", re.I)
    for i, line in enumerate(lines):
        if heading.match(line):
            body = []
            for later in lines[i + 1:]:
                if stop.match(later):
                    break
                body.append(later)
            return " ".join(body).strip()
    return ""


def _extract_bullets(text):
    bullets = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if re.match(r"^[•●▪◦*\-]\s+", stripped):
            bullets.append(re.sub(r"^[•●▪◦*\-]\s+", "", stripped))
    return bullets


def _comparison(resume, optimized, out, before, after):
    original_summary = _extract_summary(resume)
    original_bullets = _extract_bullets(resume)
    rewritten_bullets = out.get("optimized_bullets") or _extract_bullets(optimized)
    pairs = []
    for idx, after_bullet in enumerate(rewritten_bullets[:8]):
        before_bullet = original_bullets[idx] if idx < len(original_bullets) else ""
        pairs.append({"before": before_bullet, "after": after_bullet})
    return {
        "summary": {"before": original_summary, "after": out.get("optimized_summary", "")},
        "bullets": pairs,
        "score": {"before": before["resume_score"], "after": after["resume_score"], "delta": after["resume_score"] - before["resume_score"]},
        "keyword_match": {"before": before["keyword_match"], "after": after["keyword_match"], "delta": after["keyword_match"] - before["keyword_match"]},
        "change_ratio": _change_ratio(resume, optimized),
        "changes": out.get("changes", []),
    }


def optimize_with_gemini(resume, job):
    key = (os.getenv("GEMINI_API") or os.getenv("GEMINI_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("The AI resume optimizer is not configured on the server.")
    model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    before_analysis = analyze_resume(resume, job)
    before = _score_context(before_analysis)
    out = _gemini_request(key, model, _base_prompt(resume, job))
    change_ratio = _change_ratio(resume, out["optimized_resume"])
    if change_ratio < 3:
        out = _gemini_request(key, model, _revision_prompt(resume, job, out))
        change_ratio = _change_ratio(resume, out["optimized_resume"])
    if change_ratio < 3:
        raise RuntimeError("The AI optimizer could not produce a meaningful truthful rewrite from this resume. Try adding more detail to your experience or use a fuller job description.")
    after_analysis = analyze_resume(out["optimized_resume"], job)
    after = _score_context(after_analysis)
    out.update({
        "mode": "ai",
        "provider": "gemini",
        "model": model,
        "current_resume_score": before["resume_score"],
        "current_resume_score_label": before["resume_score_label"],
        "optimized_resume_score": after["resume_score"],
        "optimized_resume_score_label": after["resume_score_label"],
        "current_keyword_match": before["keyword_match"],
        "optimized_keyword_match": after["keyword_match"],
        "matched_keywords": before["matched_keywords"],
        "missing_keywords": before["missing_keywords"],
        "job_keyword_count": before["job_keyword_count"],
        "keyword_match_confidence": before["keyword_match_confidence"],
        "current_match": before["keyword_match"],
        "optimized_match": after["keyword_match"],
        "change_ratio": change_ratio,
        "rewrite_applied": True,
        "comparison": _comparison(resume, out["optimized_resume"], out, before, after),
        "integrity_note": "AI rewrite applied. Review every line before use. EggyPDF is instructed not to invent experience, metrics, skills, education, employers, certifications, or achievements.",
    })
    return out
