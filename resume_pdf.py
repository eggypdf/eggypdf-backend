"""Text-based resume PDFs for Career Pro email delivery.

The browser used to send a screenshot-style PDF (html2canvas), which applicant
tracking systems cannot read. Here the builder's own print HTML is rendered by
WeasyPrint, so every word in the PDF is real, selectable text.

The HTML comes from the user's browser, so resource loading is locked down:
only inline data: images and Google Fonts may be fetched. Local files and any
other host are refused (no file:// reads, no requests into our network).
"""
from __future__ import annotations

from urllib.parse import urlparse

MAX_HTML_BYTES = 8 * 1024 * 1024
MAX_PAGES = 6
_ALLOWED_HOSTS = {"fonts.googleapis.com", "fonts.gstatic.com"}


class ResumePdfError(ValueError):
    pass


# Image formats WeasyPrint may decode from inline data: URLs. Anything else (EPS,
# PostScript, TIFF, ...) is refused before Pillow or Ghostscript ever sees it.
_IMAGE_MAGIC = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/jpg": (b"\xff\xd8\xff",),
    "image/webp": (b"RIFF",),
}
_OTHER_DATA_TYPES = {"font/woff2", "font/woff", "application/font-woff", "text/css"}


def _data_media_type(url: str) -> str:
    head = url[5:].split(",", 1)[0]
    return head.split(";", 1)[0].strip().lower()


def _check_data_url(url: str) -> None:
    import base64
    from urllib.parse import unquote_to_bytes

    media = _data_media_type(url)
    if media in _OTHER_DATA_TYPES:
        return
    magic = _IMAGE_MAGIC.get(media)
    if not magic:
        raise ResumePdfError(f"Blocked inline resource type: {media or 'unknown'}")
    header, _, payload = url[5:].partition(",")
    try:
        raw = base64.b64decode(payload[:64] + "=" * (-len(payload[:64]) % 4)) if ";base64" in header.lower() \
            else unquote_to_bytes(payload[:64])
    except Exception as exc:
        raise ResumePdfError("Blocked unreadable inline image.") from exc
    if not any(raw.startswith(m) for m in magic) or (media == "image/webp" and raw[8:12] != b"WEBP"):
        raise ResumePdfError("Blocked inline image whose content does not match its type.")


def _make_fetcher():
    """WeasyPrint skips (and logs) any resource this refuses; rendering continues."""
    from weasyprint.urls import URLFetcher

    class SafeFetcher(URLFetcher):
        def fetch(self, url, headers=None):
            parsed = urlparse(url)
            if parsed.scheme == "data":
                _check_data_url(url)
                return super().fetch(url, headers)
            if parsed.scheme == "https" and parsed.hostname in _ALLOWED_HOSTS:
                return super().fetch(url, headers)
            raise ResumePdfError(f"Blocked resource: {parsed.scheme}://{parsed.hostname or ''}")

    # No redirects: an allowed host must not be able to bounce us somewhere else.
    return SafeFetcher(timeout=8, allowed_protocols={"data", "https"}, allow_redirects=False)


def render_resume_pdf(html: str) -> bytes:
    html = str(html or "")
    if not html.strip():
        raise ResumePdfError("Resume content is empty.")
    if len(html.encode("utf-8")) > MAX_HTML_BYTES:
        raise ResumePdfError("Your resume is too large to email. Try a smaller photo.")
    try:
        from weasyprint import HTML
    except Exception as exc:  # pragma: no cover - missing system libraries
        raise RuntimeError("Resume PDF rendering is not available right now.") from exc

    document = HTML(string=html, base_url=None, url_fetcher=_make_fetcher()).render()
    if len(document.pages) > MAX_PAGES:
        raise ResumePdfError("Your resume is longer than 6 pages. Please shorten it before emailing.")
    return document.write_pdf()
