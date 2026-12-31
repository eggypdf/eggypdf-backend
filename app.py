from flask import Flask, request, jsonify, send_file
import os, sys, uuid, zipfile, tempfile, shutil, subprocess, io
from werkzeug.utils import secure_filename

_NICE = shutil.which('nice')


def _low(cmd):
    """Run a long job at lower CPU priority, so quick conversions (Word to PDF, Protect...)
    are not stuck behind a big compression or PDF to Word job on a 1-CPU server."""
    return ([_NICE, '-n', '10'] + list(cmd)) if _NICE else list(cmd)


# Core only — heavy libs imported lazily inside each route
from pypdf import PdfReader, PdfWriter
from PIL import Image

app = Flask(__name__)
import re as _re_cors

# Only EggyPDF's own pages may call this API from a browser. (Scripts and curl
# ignore CORS; this stops other websites using our API through their visitors.)
_ALLOWED_ORIGINS = {"https://eggypdf.com", "https://www.eggypdf.com"}
_ALLOWED_ORIGINS.update(o.strip().rstrip("/") for o in os.environ.get("EXTRA_ALLOWED_ORIGINS", "").split(",") if o.strip())
_ALLOWED_ORIGIN_RE = _re_cors.compile(
    r"^https://([a-z0-9-]+\.)?eggypdf\.pages\.dev$|^http://(localhost|127\.0\.0\.1)(:\d+)?$"
)


def allowed_origin(origin):
    origin = (origin or "").strip().rstrip("/")
    return origin if origin and (origin in _ALLOWED_ORIGINS or _ALLOWED_ORIGIN_RE.match(origin)) else None



UPLOAD_FOLDER = tempfile.mkdtemp()
OUTPUT_FOLDER = tempfile.mkdtemp()
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # 50MB max

ALLOWED = {'pdf', 'doc', 'docx', 'jpg', 'jpeg', 'png', 'webp', 'bmp', 'gif', 'ppt', 'pptx', 'xls', 'xlsx', 'csv'}

def allowed_file(filename, types=None):
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    return ext in (types or ALLOWED)

def make_output_path(ext):
    return os.path.join(OUTPUT_FOLDER, f"{uuid.uuid4().hex}.{ext}")

def cleanup(*paths):
    for p in paths:
        try:
            if os.path.isfile(p): os.remove(p)
            elif os.path.isdir(p): shutil.rmtree(p)
        except: pass

def send_temp_file(path, *, cleanup_paths=None, **kwargs):
    """Send a generated file and remove its temporary storage when the response closes."""
    response = send_file(path, **kwargs)
    targets = list(cleanup_paths) if cleanup_paths is not None else [path]
    response.call_on_close(lambda: cleanup(*targets))
    return response


@app.errorhandler(413)
def file_too_large(_error):
    return jsonify({"error": "File is too large. Maximum upload size is 50 MB."}), 413

def _apply_cors(response):
    origin = allowed_origin(request.headers.get('Origin'))
    response.headers.pop('Access-Control-Allow-Credentials', None)
    if origin:
        response.headers['Access-Control-Allow-Origin'] = origin
    else:
        response.headers.pop('Access-Control-Allow-Origin', None)
    response.headers['Vary'] = 'Origin'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type'
    return response


def add_cors_headers(response):
    return _apply_cors(response)


class _ToolMessage(RuntimeError):
    """An error whose text is safe and useful to show the visitor as it is (busy, too complex)."""


PASSWORD_MESSAGE = ("This PDF is password-protected. Unlock it first with our Unlock PDF tool "
                    "(you'll need its password), then try again.")
_PASSWORD_ERROR_NAMES = {'FileNotDecryptedError', 'PasswordError', 'PDFPasswordIncorrect',
                         'PDFEncryptionError', 'DependencyError'}
_PASSWORD_WORDS = ('not been decrypted', 'password-protected', 'pdfpasswordincorrect',
                   'password required', 'incorrect password', 'encrypted')


def _is_password_error(exc):
    """True when the real cause is a PDF that needs a password (checks chained errors too)."""
    seen = 0
    while exc is not None and seen < 6:
        name = type(exc).__name__
        text = str(exc).lower()
        if name in _PASSWORD_ERROR_NAMES and (name != 'DependencyError' or 'aes' in text or 'crypt' in text):
            return True
        if any(w in text for w in _PASSWORD_WORDS):
            return True
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return False


def _needs_password(path):
    """True if the PDF cannot be opened without a password (owner-only restrictions are fine)."""
    try:
        import pikepdf
        with pikepdf.Pdf.open(path):
            return False
    except Exception as exc:
        return type(exc).__name__ == 'PasswordError'


def _image_dpi():
    """Image quality for PDF to JPG/PNG. Kept within the choices on the page: a huge number
    would make one request fill the server's memory."""
    try:
        return max(36, min(300, int(request.form.get('dpi', 150))))
    except (TypeError, ValueError):
        return 150


def _tool_error(label, exc):
    """Log the real error for us; show the visitor a clear message with no server paths."""
    if _is_password_error(exc):
        app.logger.info("%s: password-protected PDF", label)
        return jsonify({"error": PASSWORD_MESSAGE}), 422
    if isinstance(exc, _ToolMessage):
        app.logger.warning("%s: %s", label, exc)
        return jsonify({"error": str(exc)}), 503
    app.logger.exception("%s: %s", label, exc)
    return jsonify({"error": f"{label}. The file may be damaged, password-protected or in a format "
                             "we cannot read. Please try another file."}), 500

@app.after_request
def after_request(response):
    return add_cors_headers(response)

@app.before_request
def handle_options():
    if request.method == 'OPTIONS':
        from flask import Response
        return _apply_cors(Response())


# ─── HEALTH CHECK ───
@app.route('/')
def index():
    return jsonify({"status": "EggyPDF API is running!", "tools": 21})


# ─── 1. MERGE PDF ───
@app.route('/api/merge', methods=['POST', 'OPTIONS'])
def merge_pdf():
    files = request.files.getlist('files')
    if len(files) < 2:
        return jsonify({"error": "Please upload at least 2 PDF files."}), 400

    saved = []
    for f in files:
        if not allowed_file(f.filename, {'pdf'}):
            return jsonify({"error": f"{f.filename} is not a valid PDF."}), 400
        path = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.pdf")
        f.save(path)
        saved.append(path)

    out = make_output_path('pdf')
    try:
        writer = PdfWriter()
        for p in saved:
            reader = PdfReader(p)
            for page in reader.pages:
                writer.add_page(page)
        with open(out, 'wb') as fh:
            writer.write(fh)
    except Exception as e:
        cleanup(*saved)
        return _tool_error("Merge failed", e)

    cleanup(*saved)
    return send_temp_file(out, as_attachment=True, download_name='merged.pdf', mimetype='application/pdf')


# ─── 2. SPLIT PDF ───
SPLIT_GS_THRESHOLD = 120 * 1024 * 1024


def _split_pages_with_ghostscript(input_path, page_count, seconds=240):
    """One file per page, fonts subset per page. Images are passed through unchanged."""
    gs = shutil.which('gs')
    if not gs:
        return None
    import tempfile
    folder = tempfile.mkdtemp(dir=UPLOAD_FOLDER)
    cmd = [gs, '-sDEVICE=pdfwrite', '-dSAFER', '-dNOPAUSE', '-dBATCH', '-dQUIET',
           '-dAutoRotatePages=/None', '-dPassThroughJPEGImages=true', '-dPassThroughJPXImages=true',
           '-dDownsampleColorImages=false', '-dDownsampleGrayImages=false', '-dDownsampleMonoImages=false',
           '-dSubsetFonts=true', '-dCompressFonts=true', '-dDetectDuplicateImages=true',
           '-sOutputFile=' + os.path.join(folder, 'p%05d.pdf'), input_path]
    try:
        result = subprocess.run(_low(cmd), timeout=seconds, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        files = sorted(os.path.join(folder, n) for n in os.listdir(folder) if n.endswith('.pdf'))
        if result.returncode != 0 or len(files) != page_count:
            raise RuntimeError('ghostscript split incomplete')
        return files
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        return None


@app.route('/api/split', methods=['POST', 'OPTIONS'])
def split_pdf():
    import pikepdf
    import time

    f = request.files.get('file')
    if not f or not allowed_file(f.filename, {'pdf'}):
        return jsonify({'error': 'Please upload a valid PDF file.'}), 400

    split_type = request.form.get('type', 'all')
    range_text = request.form.get('range', '').strip()
    if split_type not in ('all', 'range'):
        return jsonify({'error': 'Choose a valid split type.'}), 400

    input_path = os.path.join(UPLOAD_FOLDER, f'{uuid.uuid4().hex}.pdf')
    output_path = make_output_path('zip')
    temp_pdf = make_output_path('pdf')
    started = time.monotonic()
    try:
        f.save(input_path)
        with pikepdf.Pdf.open(input_path) as source:
            page_count = len(source.pages)
            if not page_count:
                return jsonify({'error': 'The PDF has no pages.'}), 422

            selected = []
            if split_type == 'all':
                selected = list(range(page_count))
            else:
                if not range_text:
                    return jsonify({'error': 'Enter a page range such as 73-125.'}), 400
                for chunk in range_text.split(','):
                    chunk = chunk.strip()
                    pieces = [piece.strip() for piece in chunk.split('-')]
                    try:
                        if len(pieces) == 1 and pieces[0].isdigit():
                            first = last = int(pieces[0])
                        elif len(pieces) == 2 and all(piece.isdigit() for piece in pieces):
                            first, last = map(int, pieces)
                        else:
                            raise ValueError('bad range syntax')
                        if first < 1 or last < first or last > page_count:
                            return jsonify({'error': f'Page range must be within 1-{page_count} and in ascending order.'}), 400
                        selected.extend(range(first - 1, last))
                    except ValueError:
                        return jsonify({'error': 'Use page numbers like 73-125 or 1-3,5,7-9.'}), 400
                selected = sorted(set(selected))
                if not selected:
                    return jsonify({'error': 'Select at least one valid page.'}), 400

            # PDFs already compress images/fonts; ZIP_STORED avoids redundant deflation.
            # pikepdf copies page objects using the native qpdf engine.
            with zipfile.ZipFile(output_path, 'w', compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
                if split_type == 'range':
                    with pikepdf.Pdf.new() as result:
                        for index in selected:
                            result.pages.append(source.pages[index])
                        result.save(temp_pdf)
                    archive.write(temp_pdf, 'split_pages.pdf')
                    cleanup(temp_pdf)
                else:
                    # Books often embed one large font that every page shares; copying it into
                    # every single-page file can turn a 10 MB book into gigabytes. Probe one page:
                    # if the ZIP would be huge, let Ghostscript write the pages (it keeps only the
                    # font glyphs each page uses).
                    with pikepdf.Pdf.new() as probe:
                        probe.pages.append(source.pages[selected[0]])
                        probe.remove_unreferenced_resources()
                        probe.save(temp_pdf)
                    projected = os.path.getsize(temp_pdf) * len(selected)
                    cleanup(temp_pdf)
                    gs_pages = None
                    if projected > SPLIT_GS_THRESHOLD and len(selected) > 1:
                        gs_pages = _split_pages_with_ghostscript(input_path, page_count)
                    if gs_pages:
                        for index, page_file in enumerate(gs_pages):
                            archive.write(page_file, f'page_{index + 1}.pdf')
                        shutil.rmtree(os.path.dirname(gs_pages[0]), ignore_errors=True)
                    else:
                        for index in selected:
                            with pikepdf.Pdf.new() as result:
                                result.pages.append(source.pages[index])
                                result.remove_unreferenced_resources()
                                result.save(temp_pdf)
                            archive.write(temp_pdf, f'page_{index + 1}.pdf')
                            cleanup(temp_pdf)

        app.logger.info('split_pdf complete pages=%s selected=%s seconds=%.2f',
                        page_count, len(selected), time.monotonic() - started)
        return send_temp_file(output_path, cleanup_paths=[output_path],
                              as_attachment=True, download_name='split_pages.zip',
                              mimetype='application/zip')
    except pikepdf.PasswordError:
        cleanup(output_path)
        return jsonify({'error': PASSWORD_MESSAGE}), 422
    except Exception:
        app.logger.exception('split_pdf processing failed')
        cleanup(output_path)
        return jsonify({'error': 'Unable to split this PDF. Try a smaller page range or a different file.'}), 500
    finally:
        cleanup(input_path, temp_pdf)


# ─── 3. COMPRESS PDF ───
import threading, time

# Each level has a primary profile plus a slightly stronger fallback. The
# fallback runs only when the primary pass could not shrink the file at all.
# Low keeps Bicubic resampling for the best visual quality; Medium/High use the
# much faster Average resampling, which is what made big PDFs crawl before.
# One smart mode, including legacy clients. A subprocess enforces the deadline
# even when a PDF library stalls. Queue time is separately bounded.
COMPRESS_BUDGET_SECONDS = max(5, min(40, int(os.environ.get('COMPRESS_BUDGET_SECONDS', '30'))))
SMART_PASS_SECONDS = 8  # pypdf pass: only simple JPEG pages; quick to give up
_COMPRESS_SLOTS = threading.BoundedSemaphore(1)
COMPRESS_JOB_TTL_SECONDS = 15 * 60
# Compressions take turns (one at a time on 1 CPU). Up to COMPRESS_QUEUE can wait in line,
# each for up to COMPRESS_WAIT_SECONDS, which fits inside the site's 45-second wait. Before,
# only 2 were allowed and the 3rd visitor at the same moment was told "busy" straight away.
COMPRESS_QUEUE = max(2, int(os.environ.get('COMPRESS_QUEUE', '12')))
COMPRESS_WAIT_SECONDS = 35
_compress_waiting = 0  # one-request (synchronous) compressions in progress or in line
_compress_waiting_lock = threading.Lock()


def _set_compress_waiting(delta):
    global _compress_waiting  # caller holds _compress_waiting_lock
    _compress_waiting += delta


def _compress_in_flight():
    with _compress_jobs_lock:
        jobs = sum(j['status'] in ('queued', 'processing') for j in _compress_jobs.values())
    return jobs + _compress_waiting
_compress_jobs = {}
_compress_jobs_lock = threading.Lock()
GS_BIN = shutil.which('gs')


def _ghostscript_compress(src, dst, seconds):
    """Full pdfwrite rebuild: handles every image type, masks, forms, CMYK,
    JPEG2000 and owner-locked PDFs. Images go to 144 DPI; text stays vector."""
    if not GS_BIN or seconds < 3:
        return False
    started = time.monotonic()
    source = src
    unlocked = None
    try:
        before = PdfReader(src, strict=False)
        if before.is_encrypted:
            # Owner-locked (no open password): unlock a temporary copy for Ghostscript.
            import pikepdf
            unlocked = make_output_path('pdf')
            with pikepdf.open(src) as pdf:
                pdf.save(unlocked)
            source = unlocked
            before = PdfReader(source, strict=False)
        before_pages = len(before.pages)
        before_words = set()
        for page in before.pages[:3]:
            before_words.update(w for w in (page.extract_text() or '').split() if len(w) > 2)
    except Exception:
        if unlocked:
            cleanup(unlocked)
        return False
    try:
        return _run_ghostscript(source, src, dst, seconds - (time.monotonic() - started),
                                before_pages, before_words)
    finally:
        if unlocked:
            cleanup(unlocked)


def _run_ghostscript(source, original, dst, seconds, before_pages, before_words):
    if seconds < 2:
        return False
    cmd = [GS_BIN, '-sDEVICE=pdfwrite', '-dCompatibilityLevel=1.6', '-dPDFSETTINGS=/ebook',
           '-dSAFER', '-dNOPAUSE', '-dBATCH', '-dQUIET',
           '-dDetectDuplicateImages=true', '-dCompressFonts=true', '-dSubsetFonts=true',
           '-dDownsampleColorImages=true', '-dColorImageDownsampleType=/Average',
           '-dColorImageResolution=144', '-dColorImageDownsampleThreshold=1.1',
           '-dDownsampleGrayImages=true', '-dGrayImageDownsampleType=/Average',
           '-dGrayImageResolution=144', '-dGrayImageDownsampleThreshold=1.1',
           '-dDownsampleMonoImages=true', '-dMonoImageResolution=300',
           '-dMonoImageDownsampleThreshold=1.1', '-dAutoRotatePages=/None',
           '-sOutputFile=' + dst, source]
    result = subprocess.run(_low(cmd), timeout=seconds, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if getattr(result, 'returncode', 1) != 0 or not os.path.isfile(dst):
        return False
    err = result.stderr if isinstance(getattr(result, 'stderr', None), bytes) else b''
    if b'No pages will be processed' in err or b"Couldn't initialise" in err:
        return False
    if not 0 < os.path.getsize(dst) < os.path.getsize(original):
        return False
    try:
        after = PdfReader(dst, strict=False)
        if len(after.pages) != before_pages:
            return False
        # Text must survive: nearly every word from the first pages must still be there.
        if before_words:
            after_words = set()
            for page in after.pages[:3]:
                after_words.update((page.extract_text() or '').split())
            if len(before_words & after_words) < 0.9 * len(before_words):
                return False
    except Exception:
        return False
    return True


def _compress_pdf_file(saved, level):
    """Fast pypdf pass first, then Ghostscript; keep the smallest valid result."""
    import sys
    started = time.monotonic()
    original = os.path.getsize(saved)
    smart_out, gs_out = make_output_path('pdf'), make_output_path('pdf')
    timed_out = crashed = False
    best = None
    try:
        try:
            result = subprocess.run(
                _low([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'smart_compress.py'),
                      saved, smart_out, str(max(1, SMART_PASS_SECONDS - 1))]),
                timeout=SMART_PASS_SECONDS, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            if result.returncode == 0 and os.path.isfile(smart_out) and 0 < os.path.getsize(smart_out) < original:
                best = smart_out
            elif result.returncode not in (0, 2):
                crashed = True
                if isinstance(result.stderr, bytes) and result.stderr:
                    # The worker logs only the exception class, never document contents.
                    app.logger.warning("Smart compression worker: %s", result.stderr.decode('utf-8', errors='replace')[:120].strip())
        except subprocess.TimeoutExpired:
            timed_out = True

        # Skip Ghostscript only when the quick pass already removed at least half.
        if best is None or os.path.getsize(best) > original * 0.5:
            remaining = COMPRESS_BUDGET_SECONDS - (time.monotonic() - started) - 1
            try:
                if _ghostscript_compress(saved, gs_out, remaining):
                    timed_out = False
                    if best is None or os.path.getsize(gs_out) < os.path.getsize(best):
                        best = gs_out
            except subprocess.TimeoutExpired:
                timed_out = True

        if best:
            cleanup(*(p for p in (smart_out, gs_out) if p != best))
            return best, None, 200
        cleanup(smart_out, gs_out)
        if timed_out:
            return None, "Compression reached the processing time limit. Try a smaller PDF.", 504
        if crashed:
            return None, "Could not safely optimize this PDF. Try a smaller or unlocked document.", 422
        # Valid document, but no safe savings: return it unchanged.
        out = make_output_path('pdf')
        shutil.copy2(saved, out)
        return out, None, 200
    except Exception:
        cleanup(smart_out, gs_out)
        return None, "Compression failed. Please retry.", 500


def _reap_compress_jobs():
    """Drop finished/abandoned jobs (and their output files) after the TTL."""
    now = time.time()
    with _compress_jobs_lock:
        stale = [jid for jid, j in _compress_jobs.items()
                 if now - j['created'] > COMPRESS_JOB_TTL_SECONDS]
        for jid in stale:
            job = _compress_jobs.pop(jid)
            if job.get('out'):
                cleanup(job['out'])


def _compress_worker(job_id, saved, level):
    out, err, status = None, "Compression failed unexpectedly. Please try again.", 500
    try:
        if not _COMPRESS_SLOTS.acquire(timeout=COMPRESS_WAIT_SECONDS):
            err, status = "The compressor is busy. Please retry shortly.", 503
            return
        try:
            with _compress_jobs_lock:
                job = _compress_jobs.get(job_id)
                if job is None:  # reaped while waiting in the queue
                    return
                job['status'] = 'processing'
            out, err, status = _compress_pdf_file(saved, level)
        finally:
            _COMPRESS_SLOTS.release()
    except Exception:
        pass
    finally:
        original_size = os.path.getsize(saved) if os.path.exists(saved) else 0
        cleanup(saved)
        with _compress_jobs_lock:
            job = _compress_jobs.get(job_id)
            if job is None:
                if out:
                    cleanup(out)
            elif out:
                job.update(status='done', out=out, original_size=original_size,
                           compressed_size=os.path.getsize(out))
            else:
                job.update(status='error', error=err, error_status=status)


@app.route('/api/compress', methods=['POST', 'OPTIONS'])
def compress_pdf():
    f = request.files.get('file')
    if not f or not allowed_file(f.filename, {'pdf'}):
        return jsonify({"error": "Please upload a valid PDF file."}), 400

    level = (request.form.get('level', 'smart') or 'smart').strip().lower()
    if level not in {'smart', 'low', 'medium', 'high'}:
        return jsonify({"error": "Unknown compression mode."}), 400

    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.pdf")
    f.save(saved)
    if os.path.getsize(saved) <= 0:
        cleanup(saved)
        return jsonify({"error": "The uploaded PDF is empty."}), 400
    if _needs_password(saved):
        cleanup(saved)
        return jsonify({"error": PASSWORD_MESSAGE}), 422

    # Async mode (used by the site): answer immediately with a job id and let
    # the browser poll. No request is held open while Ghostscript works.
    if (request.form.get('async') or '').strip() in ('1', 'true', 'yes'):
        _reap_compress_jobs()
        job_id = uuid.uuid4().hex
        with _compress_jobs_lock:
            if sum(j['status'] in ('queued', 'processing') for j in _compress_jobs.values()) + _compress_waiting >= COMPRESS_QUEUE:
                cleanup(saved)
                return jsonify({"error": "The compressor is busy. Please retry shortly."}), 503
            _compress_jobs[job_id] = {'status': 'queued', 'created': time.time()}
        threading.Thread(target=_compress_worker, args=(job_id, saved, level), daemon=True).start()
        return jsonify({"job_id": job_id, "status": "queued"}), 202

    # One-request mode: upload, wait in line, get the PDF back in the same response. The site
    # uses this, because any server can answer it, so Render can run several servers at once.
    # (The job mode above keeps its status in this server's memory, so it needs one server.)
    with _compress_waiting_lock:
        if _compress_in_flight() >= COMPRESS_QUEUE:
            cleanup(saved)
            return jsonify({"error": "The compressor is busy. Please retry shortly."}), 503
        _set_compress_waiting(+1)
    try:
        if not _COMPRESS_SLOTS.acquire(timeout=COMPRESS_WAIT_SECONDS):
            return jsonify({"error": "The compressor is busy. Please retry shortly."}), 503
        try:
            out, err, status = _compress_pdf_file(saved, level)
        finally:
            _COMPRESS_SLOTS.release()
    finally:
        with _compress_waiting_lock:
            _set_compress_waiting(-1)
        cleanup(saved)
    if not out:
        return jsonify({"error": err}), status
    return send_temp_file(out, as_attachment=True, download_name='compressed.pdf', mimetype='application/pdf')


@app.route('/api/compress/status/<job_id>', methods=['GET', 'OPTIONS'])
def compress_status(job_id):
    with _compress_jobs_lock:
        job = _compress_jobs.get(job_id)
        if job is None:
            return jsonify({"status": "unknown",
                            "error": "This compression job expired or the server restarted. Please try again."}), 404
        payload = {"status": job['status']}
        if job['status'] == 'done':
            payload.update(original_size=job['original_size'], compressed_size=job['compressed_size'])
        elif job['status'] == 'error':
            payload['error'] = job['error']
    return jsonify(payload)


@app.route('/api/compress/download/<job_id>', methods=['GET', 'OPTIONS'])
def compress_download(job_id):
    with _compress_jobs_lock:
        job = _compress_jobs.get(job_id)
        out = job.get('out') if job and job['status'] == 'done' else None
    if not out or not os.path.exists(out):
        return jsonify({"error": "This file is no longer available. Please compress it again."}), 404
    # Output is kept until the TTL reaper removes it, so a dropped connection
    # can retry the download instead of losing the result.
    return send_file(out, as_attachment=True, download_name='compressed.pdf', mimetype='application/pdf')

# ─── 4. PDF TO WORD ───
@app.route('/api/pdf-to-word', methods=['POST', 'OPTIONS'])
def pdf_to_word():
    f = request.files.get('file')
    if not f or not allowed_file(f.filename, {'pdf'}):
        return jsonify({"error": "Please upload a valid PDF file."}), 400

    mode = (request.form.get('mode', 'layout') or 'layout').strip().lower()
    if mode not in {'layout', 'editable'}:
        return jsonify({"error": "Unknown PDF to Word conversion mode."}), 400

    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.pdf")
    f.save(saved)
    out = make_output_path('docx')
    render_dir = None

    try:
        if mode == 'layout':
            # Preserve the PDF's visible page appearance by rendering each page
            # into the Word document. This avoids font substitution/reflow.
            from docx import Document
            from docx.shared import Inches, Pt
            from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK

            reader = PdfReader(saved)
            if not reader.pages:
                raise ValueError("The PDF has no pages.")

            render_dir = os.path.join(OUTPUT_FOLDER, uuid.uuid4().hex)
            os.makedirs(render_dir, exist_ok=True)
            prefix = os.path.join(render_dir, 'page')
            result = subprocess.run(_low([
                'pdftoppm', '-jpeg', '-r', '144',
                '-jpegopt', 'quality=90',
                saved, prefix
            ]), capture_output=True, timeout=180)

            images = sorted([
                os.path.join(render_dir, name)
                for name in os.listdir(render_dir)
                if name.lower().endswith(('.jpg', '.jpeg'))
            ])
            if result.returncode != 0 or not images:
                raise RuntimeError("Could not render the PDF pages.")

            first = reader.pages[0]
            page_w = float(first.mediabox.width)
            page_h = float(first.mediabox.height)
            if int(getattr(first, 'rotation', 0) or 0) % 180:
                page_w, page_h = page_h, page_w

            doc = Document()
            section = doc.sections[0]
            section.page_width = Pt(page_w)
            section.page_height = Pt(page_h)
            margin_in = 0.15
            section.top_margin = Inches(margin_in)
            section.bottom_margin = Inches(margin_in)
            section.left_margin = Inches(margin_in)
            section.right_margin = Inches(margin_in)
            usable_width_in = max(1.0, page_w / 72.0 - margin_in * 2)

            for idx, image_path in enumerate(images):
                paragraph = doc.add_paragraph()
                paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
                paragraph.paragraph_format.space_before = Pt(0)
                paragraph.paragraph_format.space_after = Pt(0)
                run = paragraph.add_run()
                run.add_picture(image_path, width=Inches(usable_width_in))
                if idx < len(images) - 1:
                    run.add_break(WD_BREAK.PAGE)

            doc.save(out)
        else:
            # Editable mode is best-effort: PDF is fixed-position while Word
            # reflows content, so complex fonts/columns can still shift.
            _editable_pdf_to_docx(saved, out)

        if not os.path.exists(out) or os.path.getsize(out) == 0:
            raise RuntimeError("The Word file could not be created.")

    except Exception as e:
        cleanup(saved, render_dir, out)
        return _tool_error("Conversion failed", e)

    cleanup(saved, render_dir)
    return send_temp_file(
        out,
        as_attachment=True,
        download_name='converted.docx',
        mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document'
    )


# PDF to Word (editable) is the heaviest tool. It runs in its own low-priority process, so it
# no longer holds Python's lock and slows every other request, and at most 2 run at once.
_PDF2DOCX_SLOTS = threading.BoundedSemaphore(max(1, int(os.environ.get('PDF2DOCX_JOBS', '2'))))
_PDF2DOCX_SECONDS = 240
_PDF2DOCX_SCRIPT = (
    "import sys\n"
    "from pdf2docx import Converter\n"
    "cv = Converter(sys.argv[1])\n"
    "try:\n"
    "    cv.convert(sys.argv[2], start=0, end=None, multi_processing=False)\n"
    "finally:\n"
    "    cv.close()\n"
)


def _editable_pdf_to_docx(saved, out):
    if not _PDF2DOCX_SLOTS.acquire(timeout=90):
        raise _ToolMessage("The converter is busy. Please try again in a minute.")
    try:
        result = subprocess.run(_low([sys.executable, '-c', _PDF2DOCX_SCRIPT, saved, out]),
                                capture_output=True, timeout=_PDF2DOCX_SECONDS)
    except subprocess.TimeoutExpired:
        raise _ToolMessage("This PDF is too complex to convert in time. Try Exact look mode, "
                           "or split the PDF into smaller parts.")
    finally:
        _PDF2DOCX_SLOTS.release()
    if result.returncode != 0:
        tail = (result.stderr or b'')[-400:].decode('utf-8', 'replace').strip()
        raise RuntimeError("PDF to Word failed. " + (tail.splitlines()[-1] if tail else ''))


_OFFICE_LOCK = threading.Lock()
_OFFICE_PROFILE = os.path.join(tempfile.gettempdir(), 'eggy_lo_profile')  # reused: first start is slow


def _office_to_pdf(saved, out, timeout=120):
    """LibreOffice conversion. One at a time with a private profile folder, so two visitors
    converting at once cannot break each other's conversion."""
    workdir = tempfile.mkdtemp(prefix='lo_out_')
    try:
        with _OFFICE_LOCK:
            for cmd in ('libreoffice', 'soffice'):
                exe = shutil.which(cmd)
                if not exe:
                    continue
                result = subprocess.run([
                    exe, '--headless', '--norestore', '-env:UserInstallation=file://' + _OFFICE_PROFILE,
                    '--convert-to', 'pdf', '--outdir', workdir, saved
                ], capture_output=True, timeout=timeout)
                expected = os.path.join(workdir, os.path.splitext(os.path.basename(saved))[0] + '.pdf')
                if result.returncode == 0 and os.path.exists(expected) and os.path.getsize(expected) > 0:
                    shutil.move(expected, out)
                    return True
        return False
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# Warm-up: the first PDF to Word and the first LibreOffice conversion after a server starts
# are slow (about 10 s) while their programs load from disk. Render checks the health URL as
# soon as a server starts, so that first request starts a background warm-up in this worker,
# before visitors arrive. Switched on only where EGGY_WARMUP=1 (the Dockerfile sets it).
_WARM_STARTED = False
_WARM_LOCK = threading.Lock()


def _warm_up():
    d = tempfile.mkdtemp(prefix='warm_')
    try:
        from reportlab.pdfgen import canvas
        pdf = os.path.join(d, 'warm.pdf')
        c = canvas.Canvas(pdf)
        c.drawString(72, 720, 'EggyPDF warm-up')
        c.save()
        _editable_pdf_to_docx(pdf, os.path.join(d, 'warm.docx'))
        txt = os.path.join(d, 'warm.txt')
        with open(txt, 'w') as fh:
            fh.write('EggyPDF warm-up')
        _office_to_pdf(txt, os.path.join(d, 'warm_lo.pdf'), timeout=90)
        print("EggyPDF warm-up finished", flush=True)
    except Exception as exc:  # warm-up is a speed-up only; never break the server
        app.logger.warning("Warm-up skipped: %s", exc)
    finally:
        shutil.rmtree(d, ignore_errors=True)


@app.before_request
def _start_warm_up_once():
    global _WARM_STARTED
    if _WARM_STARTED or os.environ.get('EGGY_WARMUP') != '1':
        return None
    with _WARM_LOCK:
        if _WARM_STARTED:
            return None
        _WARM_STARTED = True
    threading.Thread(target=_warm_up, daemon=True).start()
    return None


# ─── 5. WORD TO PDF ───
@app.route('/api/word-to-pdf', methods=['POST', 'OPTIONS'])
def word_to_pdf():
    f = request.files.get('file')
    if not f or not allowed_file(f.filename, {'doc', 'docx'}):
        return jsonify({"error": "Please upload a valid Word (.doc or .docx) file."}), 400

    ext = f.filename.rsplit('.', 1)[-1].lower()
    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.{ext}")
    f.save(saved)
    out = make_output_path('pdf')

    try:
        _office_to_pdf(saved, out, timeout=90)
    except Exception as e:
        cleanup(saved, out)
        return _tool_error("Conversion failed", e)

    cleanup(saved)
    if not os.path.exists(out) or os.path.getsize(out) == 0:
        cleanup(out)
        return jsonify({"error": "Conversion failed. Please check the Word file and try again."}), 500

    return send_temp_file(out, as_attachment=True, download_name='converted.pdf', mimetype='application/pdf')

# ─── 6. JPG TO PDF ───
def _images_to_pdf(paths, out):
    """Images -> one PDF, one image per page. JPEGs are embedded as-is (no quality loss,
    low memory); other images are flattened onto white (no black backgrounds from
    transparency) and phone photos are turned upright using their EXIF orientation."""
    import img2pdf
    from PIL import ImageOps
    parts = []
    for path in paths:
        with Image.open(path) as img:
            fmt = (img.format or '').upper()
            oriented = ImageOps.exif_transpose(img)
            rotated = oriented is not img
            if fmt == 'JPEG' and not rotated and img.mode in ('RGB', 'L', 'CMYK'):
                with open(path, 'rb') as fh:
                    parts.append(fh.read())
                continue
            frame = oriented
            if frame.mode in ('RGBA', 'LA', 'P', 'PA') or 'transparency' in frame.info:
                rgba = frame.convert('RGBA')
                flat = Image.new('RGB', rgba.size, (255, 255, 255))
                flat.paste(rgba, mask=rgba.split()[-1])
                frame = flat
            elif frame.mode not in ('RGB', 'L'):
                frame = frame.convert('RGB')
            buf = io.BytesIO()
            if fmt == 'JPEG':
                frame.save(buf, 'JPEG', quality=95)
            else:
                frame.save(buf, 'PNG', optimize=False, compress_level=6)
            parts.append(buf.getvalue())
    with open(out, 'wb') as fh:
        fh.write(img2pdf.convert(parts))
    return out


@app.route('/api/jpg-to-pdf', methods=['POST', 'OPTIONS'])
def jpg_to_pdf():
    files = request.files.getlist('files')
    if not files:
        return jsonify({"error": "Please upload at least one image."}), 400

    images = []
    saved_paths = []
    try:
        for f in files:
            if not allowed_file(f.filename, {'jpg', 'jpeg', 'png'}):
                return jsonify({"error": f"{f.filename} is not a valid image."}), 400
            path = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}_{secure_filename(f.filename)}")
            f.save(path)
            saved_paths.append(path)

        out = _images_to_pdf(saved_paths, make_output_path('pdf'))
    except Exception as e:
        cleanup(*saved_paths)
        return _tool_error("Conversion failed", e)

    cleanup(*saved_paths)
    return send_temp_file(out, as_attachment=True, download_name='images.pdf', mimetype='application/pdf')



# ─── 7. ADD WATERMARK ───
def _stamp_pages(saved, draw):
    """Draw an overlay on every page (pypdf 7 compatible).
    draw(canvas, width, height, index) paints in the page's visible orientation."""
    from reportlab.pdfgen import canvas as rl_canvas
    from pypdf import Transformation
    reader = PdfReader(saved)
    if reader.is_encrypted and not reader.decrypt(''):
        raise ValueError(PASSWORD_MESSAGE)
    writer = PdfWriter(clone_from=reader)
    for i, page in enumerate(writer.pages):
        if page.get('/Rotate', 0) % 360:
            page.transfer_rotation_to_content()  # visible orientation == user space
        box = page.mediabox
        w, h = float(box.width), float(box.height)
        buf = io.BytesIO()
        c = rl_canvas.Canvas(buf, pagesize=(w, h))
        draw(c, w, h, i)
        c.save()
        buf.seek(0)
        overlay = PdfReader(buf).pages[0]
        page.merge_transformed_page(overlay, Transformation().translate(float(box.left), float(box.bottom)))
    out = make_output_path('pdf')
    with open(out, 'wb') as fh:
        writer.write(fh)
    return out


@app.route('/api/watermark', methods=['POST', 'OPTIONS'])
def add_watermark():
    f = request.files.get('file')
    text = request.form.get('text', 'CONFIDENTIAL')
    if not f or not allowed_file(f.filename, {'pdf'}):
        return jsonify({"error": "Please upload a valid PDF file."}), 400
    if not text.strip():
        return jsonify({"error": "Please enter watermark text."}), 400

    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.pdf")
    f.save(saved)

    try:
        label = text.strip()[:180]

        def draw(c, w, h, i):
            font_size = max(24, min(52, min(w, h) / 11))
            c.setFont("Helvetica-Bold", font_size)
            c.setFillColorRGB(0.62, 0.62, 0.62, alpha=0.32)
            c.translate(w / 2, h / 2)
            c.rotate(45)
            c.drawCentredString(0, 0, label)

        out = _stamp_pages(saved, draw)
    except Exception as e:
        cleanup(saved, locals().get('out'))
        return _tool_error("Watermark failed", e)

    cleanup(saved)
    return send_temp_file(out, as_attachment=True, download_name='watermarked.pdf', mimetype='application/pdf')

# ─── 8. PROTECT PDF ───
@app.route('/api/protect', methods=['POST', 'OPTIONS'])
def protect_pdf():
    f = request.files.get('file')
    password = request.form.get('password', '')
    if not f or not allowed_file(f.filename, {'pdf'}):
        return jsonify({"error": "Please upload a valid PDF file."}), 400
    if not password or len(password) < 4:
        return jsonify({"error": "Password must be at least 4 characters."}), 400

    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.pdf")
    f.save(saved)

    try:
        reader = PdfReader(saved)
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        writer.encrypt(password, algorithm="AES-256")  # AES-256 (PDF 2.0); RC4 is weak
        out = make_output_path('pdf')
        with open(out, 'wb') as fh:
            writer.write(fh)
    except Exception as e:
        cleanup(saved)
        return _tool_error("Protection failed", e)

    cleanup(saved)
    return send_temp_file(out, as_attachment=True, download_name='protected.pdf', mimetype='application/pdf')


# ─── 9. PDF TO JPG ───
@app.route('/api/pdf-to-jpg', methods=['POST', 'OPTIONS'])
def pdf_to_jpg():
    f = request.files.get('file')
    if not f or not allowed_file(f.filename, {'pdf'}):
        return jsonify({"error": "Please upload a valid PDF file."}), 400

    dpi = _image_dpi()
    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.pdf")
    f.save(saved)

    try:
        if _needs_password(saved):
            raise ValueError(PASSWORD_MESSAGE)
        # Use ghostscript to render pages to images
        out_dir = os.path.join(OUTPUT_FOLDER, uuid.uuid4().hex)
        os.makedirs(out_dir)

        result = subprocess.run(_low([
            'gs', '-dNOPAUSE', '-dBATCH', '-dSAFER',
            '-sDEVICE=jpeg', f'-r{dpi}',
            f'-sOutputFile={out_dir}/page_%03d.jpg',
            saved
        ]), capture_output=True, timeout=120)

        jpg_files = sorted([
            os.path.join(out_dir, fn)
            for fn in os.listdir(out_dir)
            if fn.endswith('.jpg')
        ])

        if not jpg_files:
            raise Exception("No pages rendered")

        if len(jpg_files) == 1:
            # Single page — return JPG directly
            cleanup(saved)
            return send_temp_file(jpg_files[0], cleanup_paths=[out_dir], as_attachment=True,
                           download_name='page_1.jpg', mimetype='image/jpeg')
        else:
            # Multiple pages — zip them
            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, 'w', zipfile.ZIP_DEFLATED) as zf:
                for jpg in jpg_files:
                    zf.write(jpg, os.path.basename(jpg))
            zip_buf.seek(0)
            cleanup(saved, out_dir)
            return send_file(zip_buf, as_attachment=True,
                           download_name='pdf_pages.zip', mimetype='application/zip')
    except Exception as e:
        cleanup(saved)
        return _tool_error("Conversion failed", e)


# ─── 10. PDF TO PNG ───
@app.route('/api/pdf-to-png', methods=['POST', 'OPTIONS'])
def pdf_to_png():
    f = request.files.get('file')
    if not f or not allowed_file(f.filename, {'pdf'}):
        return jsonify({"error": "Please upload a valid PDF file."}), 400

    dpi = _image_dpi()
    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.pdf")
    f.save(saved)

    try:
        if _needs_password(saved):
            raise ValueError(PASSWORD_MESSAGE)
        out_dir = os.path.join(OUTPUT_FOLDER, uuid.uuid4().hex)
        os.makedirs(out_dir)

        subprocess.run(_low([
            'gs', '-dNOPAUSE', '-dBATCH', '-dSAFER',
            '-sDEVICE=png16m', f'-r{dpi}',
            f'-sOutputFile={out_dir}/page_%03d.png',
            saved
        ]), capture_output=True, timeout=120)

        png_files = sorted([
            os.path.join(out_dir, fn)
            for fn in os.listdir(out_dir)
            if fn.endswith('.png')
        ])

        if not png_files:
            raise Exception("No pages rendered")

        if len(png_files) == 1:
            cleanup(saved)
            return send_temp_file(png_files[0], cleanup_paths=[out_dir], as_attachment=True,
                           download_name='page_1.png', mimetype='image/png')
        else:
            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, 'w', zipfile.ZIP_DEFLATED) as zf:
                for png in png_files:
                    zf.write(png, os.path.basename(png))
            zip_buf.seek(0)
            cleanup(saved, out_dir)
            return send_file(zip_buf, as_attachment=True,
                           download_name='pdf_pages.zip', mimetype='application/zip')
    except Exception as e:
        cleanup(saved)
        return _tool_error("Conversion failed", e)


# ─── 11. PNG TO PDF ───
@app.route('/api/png-to-pdf', methods=['POST', 'OPTIONS'])
def png_to_pdf():
    files = request.files.getlist('files')
    if not files:
        return jsonify({"error": "Please upload at least one PNG or image file."}), 400

    images = []
    saved_paths = []
    try:
        for f in files:
            if not allowed_file(f.filename, {'jpg', 'jpeg', 'png', 'webp', 'bmp', 'gif'}):
                return jsonify({"error": f"{f.filename} is not a supported image."}), 400
            path = os.path.join(UPLOAD_FOLDER,
                               f"{uuid.uuid4().hex}_{secure_filename(f.filename)}")
            f.save(path)
            saved_paths.append(path)

        out = _images_to_pdf(saved_paths, make_output_path('pdf'))
    except Exception as e:
        cleanup(*saved_paths)
        return _tool_error("Conversion failed", e)

    cleanup(*saved_paths)
    return send_temp_file(out, as_attachment=True,
                    download_name='converted.pdf', mimetype='application/pdf')


# ─── 12. ROTATE PDF ───
@app.route('/api/rotate', methods=['POST', 'OPTIONS'])
def rotate_pdf():
    f = request.files.get('file')
    if not f or not allowed_file(f.filename, {'pdf'}):
        return jsonify({"error": "Please upload a valid PDF file."}), 400

    angle = int(request.form.get('angle', 90))
    if angle not in [90, 180, 270]:
        return jsonify({"error": "Angle must be 90, 180, or 270."}), 400

    pages_input = request.form.get('pages', 'all')

    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.pdf")
    f.save(saved)

    try:
        reader = PdfReader(saved)
        writer = PdfWriter()
        total = len(reader.pages)

        # Parse which pages to rotate
        if pages_input == 'all':
            rotate_pages = set(range(total))
        else:
            rotate_pages = set()
            for part in pages_input.split(','):
                part = part.strip()
                if '-' in part:
                    a, b = part.split('-')
                    rotate_pages.update(range(int(a)-1, int(b)))
                elif part.isdigit():
                    rotate_pages.add(int(part)-1)

        for i, page in enumerate(reader.pages):
            if i in rotate_pages:
                page.rotate(angle)
            writer.add_page(page)

        out = make_output_path('pdf')
        with open(out, 'wb') as fh:
            writer.write(fh)
    except Exception as e:
        cleanup(saved)
        return _tool_error("Rotation failed", e)

    cleanup(saved)
    return send_temp_file(out, as_attachment=True,
                    download_name='rotated.pdf', mimetype='application/pdf')


# ─── 13. DELETE PDF PAGES ───
@app.route('/api/delete-pages', methods=['POST', 'OPTIONS'])
def delete_pages():
    f = request.files.get('file')
    if not f or not allowed_file(f.filename, {'pdf'}):
        return jsonify({"error": "Please upload a valid PDF file."}), 400

    pages_input = request.form.get('pages', '')
    if not pages_input:
        return jsonify({"error": "Please specify pages to delete."}), 400

    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.pdf")
    f.save(saved)

    try:
        reader = PdfReader(saved)
        total = len(reader.pages)

        # Parse pages to delete
        delete_set = set()
        for part in pages_input.split(','):
            part = part.strip()
            if '-' in part:
                a, b = part.split('-')
                delete_set.update(range(int(a)-1, int(b)))
            elif part.isdigit():
                delete_set.add(int(part)-1)

        writer = PdfWriter()
        kept = 0
        for i, page in enumerate(reader.pages):
            if i not in delete_set:
                writer.add_page(page)
                kept += 1

        if kept == 0:
            cleanup(saved)
            return jsonify({"error": "Cannot delete all pages from a PDF."}), 400

        out = make_output_path('pdf')
        with open(out, 'wb') as fh:
            writer.write(fh)
    except Exception as e:
        cleanup(saved)
        return _tool_error("Page deletion failed", e)

    cleanup(saved)
    return send_temp_file(out, as_attachment=True,
                    download_name='edited.pdf', mimetype='application/pdf')


# ─── 14. UNLOCK PDF ───
@app.route('/api/unlock', methods=['POST', 'OPTIONS'])
def unlock_pdf():
    f = request.files.get('file')
    password = request.form.get('password', '')
    if not f or not allowed_file(f.filename, {'pdf'}):
        return jsonify({"error": "Please upload a valid PDF file."}), 400

    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.pdf")
    f.save(saved)
    out = make_output_path('pdf')

    opened = False

    # ── Strategy 1: pikepdf (handles most encrypted PDFs) ──
    try:
        import pikepdf
        pwds = [password] if password else []
        pwds += ['', ' ']
        for pwd in pwds:
            try:
                pdf = pikepdf.open(saved, password=pwd)
                # Save without encryption. allow_overwriting_input not needed (different path)
                pdf.save(out)
                pdf.close()
                opened = True
                break
            except pikepdf.PasswordError:
                continue
            except Exception:
                # Try saving with normalized content if direct save fails
                try:
                    pdf = pikepdf.open(saved, password=pwd)
                    pdf.save(out, fix_metadata_version=True)
                    pdf.close()
                    opened = True
                    break
                except Exception:
                    continue
    except Exception:
        pass

    # ── Strategy 2: pypdf fallback ──
    if not opened:
        try:
            reader = PdfReader(saved)
            if reader.is_encrypted:
                # decrypt returns 0=fail, 1=user pw, 2=owner pw
                result = 0
                for pwd in ([password] if password else []) + ['', ' ']:
                    try:
                        result = reader.decrypt(pwd)
                        if result != 0:
                            break
                    except Exception:
                        continue
                if result == 0:
                    cleanup(saved)
                    if password:
                        return jsonify({"error": "Incorrect password. Please double-check and try again. If you have forgotten the password, it cannot be recovered."}), 400
                    return jsonify({"error": "This PDF requires a password to open. Please enter the correct password. Note: if you do not know the password, it cannot be removed — this is a security feature of PDF encryption."}), 400

            writer = PdfWriter()
            for page in reader.pages:
                writer.add_page(page)
            with open(out, 'wb') as fh:
                writer.write(fh)
            opened = True
        except Exception as e:
            cleanup(saved)
            return _tool_error("Unlock failed", e)

    if not opened:
        cleanup(saved)
        if password:
            return jsonify({"error": "Incorrect password. Please double-check and try again. If you have forgotten the password, it cannot be recovered."}), 400
        return jsonify({"error": "This PDF requires a password to open. Please enter the correct password. Note: if you do not know the password, it cannot be removed — this is a security feature of PDF encryption."}), 400

    if not os.path.exists(out) or os.path.getsize(out) == 0:
        cleanup(saved)
        return jsonify({"error": "Unlock failed. The file may be corrupted."}), 500

    cleanup(saved)
    return send_temp_file(out, as_attachment=True,
                    download_name='unlocked.pdf', mimetype='application/pdf')



# ─── 15. ADD PAGE NUMBERS ───
@app.route('/api/page-numbers', methods=['POST', 'OPTIONS'])
def add_page_numbers():
    f = request.files.get('file')
    if not f or not allowed_file(f.filename, {'pdf'}):
        return jsonify({"error": "Please upload a valid PDF file."}), 400

    position   = request.form.get('position', 'bottom-center')
    try:
        start_from = int(request.form.get('start_from') or 1)
        font_size  = max(6, min(48, int(request.form.get('font_size') or 12)))
    except ValueError:
        return jsonify({"error": "Start number must be a whole number."}), 400
    prefix     = (request.form.get('prefix') or '')[:40]
    if prefix and not prefix[-1].isspace() and prefix[-1] not in '-#:/(':
        prefix += ' '  # "Page" -> "Page 1"

    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.pdf")
    f.save(saved)

    try:
        margin = 28

        def draw(c, w, h, i):
            c.setFont("Helvetica", font_size)
            c.setFillColorRGB(0.3, 0.3, 0.3)
            label = f"{prefix}{i + start_from}"
            pos_map = {
                'bottom-center': (w / 2, margin), 'bottom-left': (margin, margin),
                'bottom-right': (w - margin, margin), 'top-center': (w / 2, h - margin),
                'top-left': (margin, h - margin), 'top-right': (w - margin, h - margin),
            }
            x, y = pos_map.get(position, (w / 2, margin))
            if 'center' in position:
                c.drawCentredString(x, y, label)
            elif 'right' in position:
                c.drawRightString(x, y, label)
            else:
                c.drawString(x, y, label)

        out = _stamp_pages(saved, draw)

    except Exception as e:
        cleanup(saved)
        return _tool_error("Failed to add page numbers", e)

    cleanup(saved)
    return send_temp_file(out, as_attachment=True,
                     download_name='numbered.pdf', mimetype='application/pdf')


# ─── 16. CROP PDF ───
@app.route('/api/crop', methods=['POST', 'OPTIONS'])
def crop_pdf():
    f = request.files.get('file')
    if not f or not allowed_file(f.filename, {'pdf'}):
        return jsonify({"error": "Please upload a valid PDF file."}), 400

    try:
        top    = float(request.form.get('top',    0))
        bottom = float(request.form.get('bottom', 0))
        left   = float(request.form.get('left',   0))
        right  = float(request.form.get('right',  0))
    except ValueError:
        return jsonify({"error": "Crop values must be numbers."}), 400

    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.pdf")
    f.save(saved)

    try:
        reader = PdfReader(saved)
        writer = PdfWriter()

        for page in reader.pages:
            mb = page.mediabox
            new_x0 = float(mb.lower_left[0])  + left
            new_y0 = float(mb.lower_left[1])  + bottom
            new_x1 = float(mb.upper_right[0]) - right
            new_y1 = float(mb.upper_right[1]) - top

            if new_x1 <= new_x0 or new_y1 <= new_y0:
                cleanup(saved)
                return jsonify({"error": "Crop margins are too large for this page size."}), 400

            page.mediabox.lower_left  = (new_x0, new_y0)
            page.mediabox.upper_right = (new_x1, new_y1)
            writer.add_page(page)

        out = make_output_path('pdf')
        with open(out, 'wb') as fh:
            writer.write(fh)

    except Exception as e:
        cleanup(saved)
        return _tool_error("Crop failed", e)

    cleanup(saved)
    return send_temp_file(out, as_attachment=True,
                     download_name='cropped.pdf', mimetype='application/pdf')



# ─── 17. POWERPOINT TO PDF ───
@app.route('/api/ppt-to-pdf', methods=['POST', 'OPTIONS'])
def ppt_to_pdf():
    f = request.files.get('file')
    if not f or not allowed_file(f.filename, {'ppt', 'pptx'}):
        return jsonify({"error": "Please upload a valid PowerPoint (.ppt or .pptx) file."}), 400

    ext = f.filename.rsplit('.', 1)[-1].lower()
    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.{ext}")
    f.save(saved)
    out = make_output_path('pdf')

    try:
        _office_to_pdf(saved, out, timeout=120)
    except Exception as e:
        cleanup(saved, out)
        return _tool_error("Conversion failed", e)

    cleanup(saved)
    if not os.path.exists(out) or os.path.getsize(out) == 0:
        cleanup(out)
        return jsonify({"error": "Conversion failed. Please check the PowerPoint file and try again."}), 500

    return send_temp_file(out, as_attachment=True, download_name='converted.pdf', mimetype='application/pdf')

# ─── 18. EXCEL TO PDF ───
@app.route('/api/excel-to-pdf', methods=['POST', 'OPTIONS'])
def excel_to_pdf():
    f = request.files.get('file')
    if not f or not allowed_file(f.filename, {'xls', 'xlsx', 'csv'}):
        return jsonify({"error": "Please upload a valid Excel (.xls, .xlsx) or CSV file."}), 400

    ext   = f.filename.rsplit('.', 1)[-1].lower()
    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.{ext}")
    f.save(saved)
    out   = make_output_path('pdf')

    try:
        _office_to_pdf(saved, out, timeout=120)
    except Exception as e:
        cleanup(saved)
        return _tool_error("Conversion failed", e)

    cleanup(saved)
    if not os.path.exists(out):
        return jsonify({"error": "Conversion failed. Please try again."}), 500

    return send_temp_file(out, as_attachment=True,
                     download_name='converted.pdf', mimetype='application/pdf')


# ─── 19. PDF TO EXCEL ───
@app.route('/api/pdf-to-excel', methods=['POST', 'OPTIONS'])
def pdf_to_excel():
    f = request.files.get('file')
    if not f or not allowed_file(f.filename, {'pdf'}):
        return jsonify({"error": "Please upload a valid PDF file."}), 400

    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.pdf")
    f.save(saved)
    out   = make_output_path('xlsx')

    try:
        import pdfplumber
        import openpyxl

        wb = openpyxl.Workbook()
        wb.remove(wb.active)  # remove default sheet
        found_any = False

        with pdfplumber.open(saved) as pdf:
            for page_num, page in enumerate(pdf.pages, start=1):
                tables = page.extract_tables()
                if tables:
                    for t_idx, table in enumerate(tables):
                        ws = wb.create_sheet(title=f"Page{page_num}_T{t_idx+1}")
                        for row in table:
                            ws.append([cell or '' for cell in row])
                        found_any = True
                else:
                    # No table — extract raw text into a sheet
                    text = page.extract_text() or ''
                    if text.strip():
                        ws = wb.create_sheet(title=f"Page{page_num}_Text")
                        for line in text.split('\n'):
                            ws.append([line])
                        found_any = True

        if not found_any:
            cleanup(saved)
            return jsonify({"error": "No extractable content found in this PDF."}), 400

        wb.save(out)

    except ImportError:
        cleanup(saved)
        return jsonify({"error": "PDF to Excel library not installed on server."}), 500
    except Exception as e:
        cleanup(saved)
        return _tool_error("Extraction failed", e)

    cleanup(saved)
    return send_temp_file(
        out, as_attachment=True,
        download_name='extracted.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


# ─── 20. PDF TO TEXT ───
@app.route('/api/pdf-to-text', methods=['POST', 'OPTIONS'])
def pdf_to_text():
    f = request.files.get('file')
    if not f or not allowed_file(f.filename, {'pdf'}):
        return jsonify({"error": "Please upload a valid PDF file."}), 400

    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.pdf")
    f.save(saved)

    try:
        reader = PdfReader(saved)
        lines  = []
        for i, page in enumerate(reader.pages, start=1):
            text = page.extract_text() or ''
            if text.strip():
                lines.append(f"--- Page {i} ---\n{text.strip()}")

        if not lines:
            cleanup(saved)
            return jsonify({"error": "No readable text found in this PDF. It may be a scanned image."}), 400

        full_text = '\n\n'.join(lines)
        out_buf   = io.BytesIO(full_text.encode('utf-8'))
        out_buf.seek(0)

    except Exception as e:
        cleanup(saved)
        return _tool_error("Text extraction failed", e)

    cleanup(saved)
    return send_file(out_buf, as_attachment=True,
                     download_name='extracted.txt', mimetype='text/plain')



# ─── 21. PDF TO POWERPOINT ───
@app.route('/api/pdf-to-ppt', methods=['POST', 'OPTIONS'])
def pdf_to_ppt():
    f = request.files.get('file')
    if not f or not allowed_file(f.filename, {'pdf'}):
        return jsonify({"error": "Please upload a valid PDF file."}), 400

    saved = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4().hex}.pdf")
    f.save(saved)
    out_dir = os.path.join(OUTPUT_FOLDER, uuid.uuid4().hex)
    os.makedirs(out_dir)
    out = make_output_path('pptx')

    try:
        if _needs_password(saved):
            raise ValueError(PASSWORD_MESSAGE)
        from pptx import Presentation
        from pptx.util import Inches
        from PIL import Image as PILImage

        result = subprocess.run(_low([
            'gs', '-dNOPAUSE', '-dBATCH', '-dSAFER',
            '-sDEVICE=png16m', '-r150',
            f'-sOutputFile={out_dir}/slide_%03d.png', saved
        ]), capture_output=True, timeout=180)

        slides = sorted([
            os.path.join(out_dir, fn)
            for fn in os.listdir(out_dir) if fn.endswith('.png')
        ])
        if result.returncode != 0 or not slides:
            raise Exception("Could not render PDF pages")

        # Match the presentation aspect ratio to the first PDF page instead of
        # stretching portrait pages into a fixed 4:3 slide.
        reader = PdfReader(saved)
        first = reader.pages[0]
        page_w = float(first.mediabox.width)
        page_h = float(first.mediabox.height)
        if int(getattr(first, 'rotation', 0) or 0) % 180:
            page_w, page_h = page_h, page_w

        prs = Presentation()
        if page_w >= page_h:
            slide_w_in = 10.0
            slide_h_in = 10.0 * page_h / page_w
        else:
            slide_h_in = 10.0
            slide_w_in = 10.0 * page_w / page_h
        prs.slide_width = Inches(slide_w_in)
        prs.slide_height = Inches(slide_h_in)
        blank_layout = prs.slide_layouts[6]

        for slide_img in slides:
            slide = prs.slides.add_slide(blank_layout)
            with PILImage.open(slide_img) as im:
                img_ratio = im.width / im.height
            slide_ratio = slide_w_in / slide_h_in
            if img_ratio >= slide_ratio:
                width = slide_w_in
                height = width / img_ratio
                left = 0
                top = (slide_h_in - height) / 2
            else:
                height = slide_h_in
                width = height * img_ratio
                top = 0
                left = (slide_w_in - width) / 2
            slide.shapes.add_picture(
                slide_img,
                Inches(left), Inches(top),
                width=Inches(width), height=Inches(height)
            )

        prs.save(out)

    except ImportError:
        cleanup(saved, out_dir, out)
        return jsonify({"error": "PowerPoint conversion support is temporarily unavailable."}), 500
    except Exception as e:
        cleanup(saved, out_dir, out)
        return _tool_error("Conversion failed", e)

    cleanup(saved, out_dir)
    return send_temp_file(
        out,
        as_attachment=True,
        download_name='converted.pptx',
        mimetype='application/vnd.openxmlformats-officedocument.presentationml.presentation'
    )

# ─── SEND CV TO EMAIL ───
@app.route('/api/send-cv-email', methods=['POST', 'OPTIONS'])
def send_cv_email():
    """
    Sends CV email with a perfectly formatted PDF attachment.
    The PDF is generated from the exact same HTML+CSS the browser uses,
    ensuring the email PDF looks identical to the downloaded version.
    Uses Pillow to crop the photo into a circle before embedding in PDF.
    """
    import urllib.request, urllib.error, json as json_lib, base64, io

    BREVO_API_KEY    = os.environ.get('BREVO_API_KEY', '').strip()
    SENDER_EMAIL     = os.environ.get('BREVO_SENDER_EMAIL', 'hello@eggypdf.com').strip()
    if not BREVO_API_KEY:
        return jsonify({"error": "Email service not configured."}), 503

    data         = request.get_json(silent=True) or {}
    email        = (data.get('email') or '').strip()
    name         = (data.get('name') or 'there').strip()
    resume_html  = (data.get('resume_html') or '').strip()
    template_css = (data.get('template_css') or '').strip()
    photo_data   = (data.get('photo_data') or '').strip()
    photo_pos_x  = float(data.get('photo_pos_x') or 50)
    photo_pos_y  = float(data.get('photo_pos_y') or 50)

    print(f"Email request: name={name}, email={email}, photo={'YES' if photo_data else 'NO'}")

    if not email or not resume_html:
        return jsonify({"error": "Email and resume content required."}), 400

    safe_name = (name.replace(' ', '_') or 'Resume')
    pdf_b64 = None

    # ── Generate PDF using reportlab ──
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.units import cm, mm
        from reportlab.lib import colors
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, HRFlowable, Table, TableStyle, Image as RLImage
        import re as _re

        def st(h):
            """Strip HTML tags and decode entities"""
            t = _re.sub(r'<[^>]+>', ' ', str(h))
            for e, r in [('&amp;','&'),('&lt;','<'),('&gt;','>'),('&nbsp;',' '),
                         ('&#39;',"'"),('&quot;','"'),('&apos;',"'"),('–','-'),('—','-')]:
                t = t.replace(e, r)
            return ' '.join(t.split()).strip()

        def xs(t):
            """Escape for reportlab XML"""
            return str(t).replace('&','&amp;').replace('<','&lt;').replace('>','&gt;')

        def fnd(pat, html):
            m = _re.search(pat, html, _re.DOTALL|_re.IGNORECASE)
            return st(m.group(1)) if m else ''

        def fall(pat, html):
            return _re.findall(pat, html, _re.DOTALL|_re.IGNORECASE)

        # ── Styles matching the browser CSS ──
        DARK  = colors.HexColor('#1a1a2e')
        DGREY = colors.HexColor('#4a5568')
        GREY  = colors.HexColor('#6b7280')
        LGREY = colors.HexColor('#e5e7eb')
        BODY  = colors.HexColor('#374151')

        sName  = ParagraphStyle('N',  fontName='Helvetica-Bold', fontSize=22, textColor=DARK,  spaceAfter=4,  leading=26)
        sJob   = ParagraphStyle('J',  fontName='Helvetica',      fontSize=11, textColor=DGREY, spaceAfter=0,  leading=16)
        sHead  = ParagraphStyle('H',  fontName='Helvetica-Bold', fontSize=9,  textColor=DARK,  spaceBefore=14,spaceAfter=5, leading=12)
        sBody  = ParagraphStyle('B',  fontName='Helvetica',      fontSize=9,  textColor=BODY,  leading=14,   spaceAfter=3)
        sBold  = ParagraphStyle('BB', fontName='Helvetica-Bold', fontSize=9,  textColor=DARK,  leading=14,   spaceAfter=2)
        sSub   = ParagraphStyle('S',  fontName='Helvetica',      fontSize=9,  textColor=GREY,  leading=13,   spaceAfter=2)
        sDate  = ParagraphStyle('D',  fontName='Helvetica',      fontSize=8,  textColor=GREY,  leading=12,   spaceAfter=2)
        sBul   = ParagraphStyle('BU', fontName='Helvetica',      fontSize=9,  textColor=BODY,  leading=14,   leftIndent=10, spaceAfter=2)
        sSkill = ParagraphStyle('SK', fontName='Helvetica',      fontSize=9,  textColor=BODY,  leading=14,   spaceAfter=3)

        buf = io.BytesIO()
        doc = SimpleDocTemplate(buf, pagesize=A4,
                                leftMargin=1.8*cm, rightMargin=1.8*cm,
                                topMargin=1.8*cm, bottomMargin=1.8*cm)
        story = []

        # ── NAME + PHOTO ──
        cv_name = fnd(r'class="[^"]*resume-name[^"]*"[^>]*>(.*?)</', resume_html) or name
        cv_job  = fnd(r'class="[^"]*resume-job-title[^"]*"[^>]*>(.*?)</', resume_html)
        if not cv_job:
            cv_job = fnd(r'class="[^"]*resume-title[^"]*"[^>]*>(.*?)</', resume_html)

        if photo_data and photo_data.startswith('data:image'):
            try:
                from PIL import Image as _PIL, ImageDraw as _Draw
                _, enc = photo_data.split(',', 1)
                raw = base64.b64decode(enc)
                pil = _PIL.open(io.BytesIO(raw)).convert('RGB')
                target_w = 70   # width in points
                target_h = 85   # height in points (portrait ratio)
                work_w   = 420  # 6x for quality
                work_h   = 510

                # Crop to portrait ratio using position
                w, h = pil.size
                target_ratio = target_w / target_h  # ~0.82
                src_ratio = w / h

                if src_ratio > target_ratio:
                    # Image wider than needed — crop sides
                    new_w = int(h * target_ratio)
                    max_offset = w - new_w
                    left = int(max_offset * photo_pos_x / 100)
                    pil = pil.crop((left, 0, left + new_w, h))
                else:
                    # Image taller than needed — crop top/bottom
                    new_h = int(w / target_ratio)
                    max_offset = h - new_h
                    top = int(max_offset * photo_pos_y / 100)
                    pil = pil.crop((0, top, w, top + new_h))

                # Resize to work size with high quality
                pil = pil.resize((work_w, work_h), _PIL.LANCZOS)

                # Add thin dark border
                from PIL import ImageOps
                pil = ImageOps.expand(pil, border=3, fill=(26, 26, 46))

                # Resize to final output size
                final = pil.resize((target_w*3, target_h*3), _PIL.LANCZOS)
                cb = io.BytesIO()
                final.save(cb, format='PNG')
                cb.seek(0)
                photo_img = RLImage(cb, width=target_w, height=target_h)

                name_col = [Paragraph(xs(cv_name), sName)]
                if cv_job: name_col.append(Paragraph(xs(cv_job), sJob))
                # Exact column sizing: photo column = photo pt size + padding
                photo_col_w = target_w + 16
                name_col_w  = doc.width - photo_col_w
                tbl = Table([[photo_img, name_col]],
                            colWidths=[photo_col_w, name_col_w],
                            rowHeights=[target_h + 6])
                tbl.setStyle(TableStyle([
                    ('VALIGN',        (0,0),(-1,-1), 'MIDDLE'),
                    ('LEFTPADDING',   (0,0),(0,0),    0),
                    ('RIGHTPADDING',  (0,0),(0,0),    16),
                    ('LEFTPADDING',   (1,0),(1,0),    0),
                    ('RIGHTPADDING',  (1,0),(1,0),    0),
                    ('TOPPADDING',    (0,0),(-1,-1),  0),
                    ('BOTTOMPADDING', (0,0),(-1,-1),  0),
                ]))
                story.append(tbl)
                story.append(Spacer(1, 8))
                print("Photo added to PDF in circle")
            except Exception as pe:
                print(f"Photo error: {pe}")
                story.append(Paragraph(xs(cv_name), sName))
                if cv_job: story.append(Paragraph(xs(cv_job), sJob))
        else:
            story.append(Paragraph(xs(cv_name), sName))
            if cv_job: story.append(Paragraph(xs(cv_job), sJob))

        story.append(HRFlowable(width='100%', thickness=2, color=DARK, spaceAfter=10))

        # ── CONTACT ──
        contact_rows = fall(r'<div class="[^"]*contact-row[^"]*">(.*?)</div>', resume_html)
        if contact_rows:
            story.append(Paragraph('CONTACT', sHead))
            story.append(HRFlowable(width='100%', thickness=0.5, color=LGREY, spaceAfter=5))
            # Two-column contact layout matching browser
            rows = []
            for row in contact_rows:
                lbl = fnd(r'class="[^"]*contact-lbl[^"]*"[^>]*>(.*?)</span>', row)
                val = fnd(r'class="[^"]*contact-val[^"]*"[^>]*>(.*?)</span>', row)
                if lbl and val:
                    rows.append((lbl, val))
            # Display in 2 columns
            for i in range(0, len(rows), 2):
                left  = rows[i]
                right = rows[i+1] if i+1 < len(rows) else None
                left_cell  = Paragraph(f'<b>{xs(left[0])}:</b>  {xs(left[1])}', sBody)
                right_cell = Paragraph(f'<b>{xs(right[0])}:</b>  {xs(right[1])}', sBody) if right else Paragraph('', sBody)
                tbl = Table([[left_cell, right_cell]], colWidths=['50%','50%'])
                tbl.setStyle(TableStyle([
                    ('VALIGN',(0,0),(-1,-1),'TOP'),
                    ('LEFTPADDING',(0,0),(-1,-1),0),
                    ('RIGHTPADDING',(0,0),(-1,-1),0),
                    ('TOPPADDING',(0,0),(-1,-1),2),
                    ('BOTTOMPADDING',(0,0),(-1,-1),2),
                ]))
                story.append(tbl)

        # ── ALL OTHER SECTIONS ──
        headings = fall(r'<div class="[^"]*section-heading[^"]*">(.*?)</div>', resume_html)
        parts    = _re.split(r'<div class="[^"]*section-heading[^"]*">.*?</div>', resume_html, flags=_re.DOTALL|_re.IGNORECASE)

        for i, heading in enumerate(headings):
            htxt = st(heading).strip()
            HTXT = htxt.upper()
            block = parts[i+1] if i+1 < len(parts) else ''

            if 'CONTACT' in HTXT:
                continue  # already handled above

            story.append(Paragraph(xs(HTXT), sHead))
            story.append(HRFlowable(width='100%', thickness=0.5, color=LGREY, spaceAfter=5))

            if any(k in HTXT for k in ('SUMMARY','PROFILE','ABOUT')):
                txt = fnd(r'class="[^"]*summary-text[^"]*"[^>]*>(.*?)</p>', block)
                if not txt: txt = st(block[:800])
                if txt: story.append(Paragraph(xs(txt), sBody))

            elif 'SKILL' in HTXT:
                pills = fall(r'<span class="[^"]*skill-pill[^"]*">(.*?)</span>', block)
                if pills:
                    from reportlab.platypus import Table, TableStyle
                    from reportlab.lib import colors as _colors

                    sPill = ParagraphStyle('Pill',
                        fontName='Helvetica', fontSize=8,
                        textColor=DARK, leading=12)

                    # pills is a list of raw HTML strings from regex
                    # Clean each one to plain text first
                    pill_texts = [st(p) for p in pills]

                    row_size = 5
                    # Split into rows of raw text strings
                    text_rows = [pill_texts[i:i+row_size] for i in range(0, len(pill_texts), row_size)]

                    for text_row in text_rows:
                        n_items = len(text_row)
                        # Build cell list — only n_items real cells, rest empty
                        cells = []
                        for t in text_row:
                            cells.append(Paragraph(xs(t), sPill))
                        # Pad with empty (no border) cells
                        for _ in range(row_size - n_items):
                            cells.append(Paragraph('', sPill))

                        col_w = doc.width / row_size
                        tbl = Table([cells], colWidths=[col_w]*row_size, hAlign='LEFT')

                        style_cmds = [
                            ('LEFTPADDING',  (0,0),(-1,-1), 6),
                            ('RIGHTPADDING', (0,0),(-1,-1), 6),
                            ('TOPPADDING',   (0,0),(-1,-1), 4),
                            ('BOTTOMPADDING',(0,0),(-1,-1), 4),
                            ('VALIGN',       (0,0),(-1,-1),'MIDDLE'),
                            ('ALIGN',        (0,0),(-1,-1),'LEFT'),
                        ]
                        # Only draw box border on cells with real content
                        for ci in range(n_items):
                            style_cmds.append(
                                ('BOX', (ci,0),(ci,0), 0.5, _colors.HexColor('#1a1a2e'))
                            )
                        tbl.setStyle(TableStyle(style_cmds))
                        story.append(tbl)
                        story.append(Spacer(1, 4))

            elif any(k in HTXT for k in ('EXPERIENCE','WORK')):
                # Split by resume-entry div — avoids broken lazy regex
                raw_entries = _re.split(r'(?=<div class="[^"]*resume-entry[^"]*">)', block)
                entries = [e for e in raw_entries if 'resume-entry' in e]
                for entry in entries:
                    et    = fnd(r'class="entry-title"[^>]*>(.*?)</div>', entry)
                    spans = fall(r'<span>(.*?)</span>', entry)
                    buls  = fall(r'<li[^>]*>(.*?)</li>', entry)
                    desc  = fnd(r'class="[^"]*entry-desc[^"]*"[^>]*>(.*?)</p>', entry)

                    if et:
                        story.append(Paragraph(f'<b>{xs(et)}</b>', sBold))
                    if len(spans) >= 2:
                        company = xs(st(spans[0]))
                        date    = xs(st(spans[1]))
                        # Company left, date right
                        tbl = Table(
                            [[Paragraph(company, sSub), Paragraph(date, sDate)]],
                            colWidths=['70%','30%']
                        )
                        tbl.setStyle(TableStyle([
                            ('VALIGN',(0,0),(-1,-1),'TOP'),
                            ('LEFTPADDING',(0,0),(-1,-1),0),
                            ('RIGHTPADDING',(0,0),(-1,-1),0),
                            ('TOPPADDING',(0,0),(-1,-1),0),
                            ('BOTTOMPADDING',(0,0),(-1,-1),3),
                            ('ALIGN',(1,0),(1,0),'RIGHT'),
                        ]))
                        story.append(tbl)
                    elif len(spans) == 1:
                        story.append(Paragraph(xs(st(spans[0])), sSub))

                    for bl in buls:
                        story.append(Paragraph(f'• {xs(st(bl))}', sBul))
                    if desc and not buls:
                        story.append(Paragraph(xs(st(desc)), sBul))
                    story.append(Spacer(1, 5))

            elif 'EDUCATION' in HTXT:
                raw_entries = _re.split(r'(?=<div class="[^"]*resume-entry[^"]*">)', block)
                entries = [e for e in raw_entries if 'resume-entry' in e]
                for entry in entries:
                    et    = fnd(r'class="entry-title"[^>]*>(.*?)</div>', entry)
                    spans = fall(r'<span>(.*?)</span>', entry)
                    if et: story.append(Paragraph(f'<b>{xs(et)}</b>', sBold))
                    if len(spans) >= 2:
                        tbl = Table(
                            [[Paragraph(xs(st(spans[0])), sSub), Paragraph(xs(st(spans[1])), sDate)]],
                            colWidths=['70%','30%']
                        )
                        tbl.setStyle(TableStyle([
                            ('VALIGN',(0,0),(-1,-1),'TOP'),
                            ('LEFTPADDING',(0,0),(-1,-1),0),
                            ('RIGHTPADDING',(0,0),(-1,-1),0),
                            ('TOPPADDING',(0,0),(-1,-1),0),
                            ('BOTTOMPADDING',(0,0),(-1,-1),3),
                            ('ALIGN',(1,0),(1,0),'RIGHT'),
                        ]))
                        story.append(tbl)
                    elif len(spans) == 1:
                        story.append(Paragraph(xs(st(spans[0])), sSub))
                    story.append(Spacer(1, 4))

            elif 'LANGUAGE' in HTXT:
                # Languages as plain text — no pill boxes
                pills = fall(r'<span class="[^"]*skill-pill[^"]*">(.*?)</span>', block)
                if pills:
                    lang_text = '  ·  '.join([xs(st(p)) for p in pills])
                    story.append(Paragraph(lang_text, sBody))

            else:
                txt = st(block[:400])
                if txt: story.append(Paragraph(xs(txt), sBody))

        doc.build(story)
        pdf_b64 = base64.b64encode(buf.getvalue()).decode('utf-8')
        print(f"PDF generated OK: {len(buf.getvalue())} bytes")

    except Exception as e:
        import traceback
        pdf_b64 = None
        print(f"PDF error: {e}")
        print(traceback.format_exc())

    # ── Email body ──
    email_body = f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8"/></head>
<body style="margin:0;padding:0;background:#f3f4f6;font-family:Arial,sans-serif">
  <div style="background:#1a1a2e;padding:22px 24px;text-align:center">
    <div style="font-size:1.3rem;font-weight:700;color:#fff">Eggy<span style="color:#f5a623">PDF</span></div>
    <p style="color:rgba(255,255,255,0.7);font-size:13px;margin:6px 0 0">Your CV is ready, {name}!</p>
  </div>
  <div style="max-width:600px;margin:0 auto;padding:24px 16px">
    <div style="background:#fff8ed;border:2px solid #f5a623;border-radius:16px;padding:20px 24px;margin-bottom:20px;text-align:center">
      <div style="font-size:2rem;margin-bottom:8px">🎉</div>
      <p style="font-size:14px;color:#92400e;line-height:1.7;margin:0">
        {"📎 Your <strong>CV is attached as a PDF</strong> — open it, save it, share it with employers." if pdf_b64 else "Please download your CV directly from EggyPDF."}
      </p>
    </div>
    <div style="background:#fff;border-radius:12px;padding:20px 24px;margin-bottom:20px;border:1px solid #e5e7eb">
      <p style="font-size:13px;color:#374151;line-height:1.8;margin:0">
        ✅ You are on our <strong>early access list</strong> for upcoming AI features.<br/>
        We will notify you first when new tools go live — completely free.
      </p>
    </div>
    <div style="text-align:center;margin-bottom:24px">
      <a href="https://eggypdf.com/resume-builder.html"
         style="display:inline-block;background:#f5a623;color:#fff;padding:13px 32px;border-radius:50px;text-decoration:none;font-weight:700;font-size:14px">
        ✏️ Edit my CV on EggyPDF
      </a>
    </div>
    <p style="font-size:11px;color:#9ca3af;text-align:center;line-height:1.6">
      Sent by <a href="https://eggypdf.com" style="color:#f5a623;text-decoration:none">EggyPDF</a>
    </p>
  </div>
</body></html>"""

    brevo_payload = {
        "sender": {"name": "EggyPDF", "email": SENDER_EMAIL},
        "to": [{"email": email, "name": name}],
        "replyTo": {"email": SENDER_EMAIL, "name": "EggyPDF"},
        "subject": f"Your CV is ready — {name}",
        "htmlContent": email_body
    }

    if pdf_b64:
        brevo_payload["attachment"] = [{
            "name": f"{safe_name}_Resume.pdf",
            "content": pdf_b64
        }]

    try:
        payload = json_lib.dumps(brevo_payload).encode("utf-8")
        req = urllib.request.Request(
            "https://api.brevo.com/v3/smtp/email",
            data=payload,
            headers={"Content-Type": "application/json", "api-key": BREVO_API_KEY},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            result = json_lib.loads(resp.read().decode("utf-8"))
            msg_id = result.get("messageId", "")
            print(f"Email sent OK: {msg_id}, pdf={'YES' if pdf_b64 else 'NO'}")
            return jsonify({"success": True, "pdf_attached": pdf_b64 is not None})
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")
        print(f"Brevo error {e.code}: {body}")
        return jsonify({"error": f"Email failed: {e.code}"}), 500
    except Exception as e:
        app.logger.exception("Email failed: %s", e)
        return jsonify({"error": "We could not send the email right now. Please try again shortly."}), 500


# ─── AI: RESUME SUGGESTIONS ───
@app.route('/api/ai-suggestions', methods=['POST', 'OPTIONS'])
def ai_suggestions():
    GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY', '').strip()
    if not GEMINI_API_KEY:
        return jsonify({"error": "AI service is not configured. Please add GEMINI_API_KEY on Render."}), 503

    data = request.get_json(silent=True) or {}
    job_title    = (data.get('job_title') or '').strip()
    suggest_type = (data.get('type') or 'bullets').strip()

    if not job_title:
        return jsonify({"error": "Please provide a job title."}), 400

    # Build prompt
    if suggest_type == 'bullets':
        prompt = (
            f"Write exactly 4 professional resume bullet points for a {job_title}. "
            "Each bullet point must: "
            "1. Start with a strong action verb (Developed, Led, Managed, Reduced, Built, etc). "
            "2. Be between 10 and 18 words long. "
            "3. Include a specific achievement, metric, or responsibility. "
            "4. Sound professional and ATS-friendly. "
            "Return ONLY a JSON array of exactly 4 strings. No extra text, no markdown, no explanation. "
            'Example: ["Developed scalable REST APIs serving 50,000 daily active users with 99.9 percent uptime", "Led a team of 6 engineers to deliver 3 product features ahead of schedule", "Reduced page load time by 45 percent through code optimization and lazy loading techniques", "Managed end-to-end deployment pipeline cutting release time from 2 days to 4 hours"]'
        )
    elif suggest_type == 'summary':
        prompt = (
            f'Write 4 professional resume summary paragraphs for a {job_title}. '
            'Each paragraph: 2 sentences, under 50 words, professional tone. '
            'Output format: JSON array of 4 strings only. '
            'No markdown. No explanation. No numbering. Just the JSON array.'
        )
    elif suggest_type == 'skills':
        prompt = (
            f"List the 8 most in-demand skills for a {job_title} in 2024. "
            "Return ONLY a valid JSON array of 8 short skill name strings. "
            'No explanation, no markdown. Example: ["Python", "SQL", "Excel"]'
        )
    else:
        return jsonify({"error": "Invalid type. Use bullets, summary, or skills."}), 400

    try:
        import urllib.request
        import urllib.error
        import json as json_lib

        payload_dict = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.7, "maxOutputTokens": 2048}
        }

        # Using confirmed available models — gemini-2.5-flash confirmed working
        combos = [
            ("v1beta", "gemini-2.5-flash"),
            ("v1beta", "gemini-2.0-flash"),
            ("v1beta", "gemini-1.5-flash"),
            ("v1beta", "gemini-1.5-flash-latest"),
        ]

        result = None
        errors = []

        for api_ver, model in combos:
            try:
                url = (f"https://generativelanguage.googleapis.com"
                       f"/{api_ver}/models/{model}:generateContent"
                       f"?key={GEMINI_API_KEY}")
                payload = json_lib.dumps(payload_dict).encode("utf-8")
                req = urllib.request.Request(
                    url, data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST"
                )
                with urllib.request.urlopen(req, timeout=20) as resp:
                    result = json_lib.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as e:
                if e.code == 400:
                    body = e.read().decode("utf-8", errors="ignore")
                    return jsonify({"error": f"API key rejected (400): {body[:200]}"}), 400
                if e.code == 429:
                    return jsonify({"error": "Daily AI limit reached. Try again tomorrow."}), 429
                errors.append(f"{api_ver}/{model}={e.code}")
                continue
            except Exception as ex:
                errors.append(f"{api_ver}/{model}={str(ex)[:40]}")
                continue

        if result is None:
            return jsonify({"error": f"All Gemini models failed: {'; '.join(errors)}"}), 500

        # Safely get text from response
        candidates = result.get("candidates", [])
        if not candidates:
            raise ValueError("Gemini returned no candidates")

        content_parts = candidates[0].get("content", {}).get("parts", [])
        if not content_parts:
            raise ValueError("Gemini returned empty content")

        text = content_parts[0].get("text", "").strip()
        if not text:
            raise ValueError("Gemini returned empty text")

        # Clean markdown fences
        text = text.replace("```json", "").replace("```", "").strip()

        # Strategy 1: direct JSON parse
        suggestions = None
        try:
            suggestions = json_lib.loads(text)
        except Exception:
            pass

        # Strategy 2: extract JSON array with regex
        if not suggestions:
            import re as _re2
            m = _re2.search(r'\[.*?\]', text, _re2.DOTALL)
            if m:
                try:
                    suggestions = json_lib.loads(m.group(0))
                except Exception:
                    pass

        # Strategy 3: split by newlines and clean each line
        if not suggestions:
            import re as _re3
            lines = []
            for line in text.splitlines():
                line = line.strip()
                # Remove leading numbers, bullets, quotes
                line = _re3.sub(r'^[0-9. \-\*]+', '', line)
                line = line.strip().strip('"').strip("'").strip(',')
                if len(line) > 10:
                    lines.append(line)
            suggestions = lines

        if not suggestions:
            raise ValueError("Could not parse AI response into suggestions")

        # Clean and validate each suggestion
        suggestions = [str(s).strip() for s in suggestions if s and len(str(s).strip()) > 8][:8]

        if not suggestions:
            raise ValueError("All suggestions were empty after cleaning")

        return jsonify({"suggestions": suggestions})

    except Exception as e:
        app.logger.exception("AI failed: %s", e)
        return jsonify({"error": "AI could not generate suggestions right now. Please try again."}), 500


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 10000))
    app.run(host='0.0.0.0', port=port, debug=False)

