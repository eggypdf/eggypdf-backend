"""Long jobs run at low CPU priority; PDF to Word (editable) runs in its own limited process."""
import os
import subprocess
import tempfile
import unittest
from unittest import mock


def _app():
    import app  # imported inside tests so collection never builds the Flask app
    return app


def test_low_priority_prefixes_nice_when_available():
    app = _app()
    cmd = app._low(['gs', '-v'])
    if app._NICE:
        assert cmd[:3] == [app._NICE, '-n', '10'] and cmd[3:] == ['gs', '-v']
    else:
        assert cmd == ['gs', '-v']


def _tiny_pdf(path):
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(path)
    c.drawString(72, 720, 'Hello from EggyPDF')
    c.save()


def test_editable_conversion_makes_a_word_file():
    app = _app()
    with tempfile.TemporaryDirectory() as d:
        src, out = os.path.join(d, 'a.pdf'), os.path.join(d, 'a.docx')
        _tiny_pdf(src)
        app._editable_pdf_to_docx(src, out)
        import docx
        assert 'Hello from EggyPDF' in ' '.join(p.text for p in docx.Document(out).paragraphs)


def test_editable_conversion_timeout_gives_a_clear_message():
    app = _app()

    def slow(*a, **k):
        raise subprocess.TimeoutExpired(cmd='pdf2docx', timeout=1)
    with mock.patch.object(app.subprocess, 'run', slow):
        with unittest.TestCase().assertRaisesRegex(app._ToolMessage, 'too complex'):
            app._editable_pdf_to_docx('in.pdf', 'out.docx')
    # the slot is given back even after a timeout
    assert app._PDF2DOCX_SLOTS.acquire(timeout=1)
    app._PDF2DOCX_SLOTS.release()


def test_visitor_sees_the_busy_message():
    app = _app()
    with app.app.test_request_context():
        resp, status = app._tool_error('Conversion failed', app._ToolMessage('The converter is busy.'))
        assert status == 503 and resp.get_json()['error'] == 'The converter is busy.'


def test_one_request_compress_returns_a_pdf_and_frees_its_place():
    """The site's Compress mode: any server can answer, so Render can run several."""
    app = _app()
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, 'a.pdf')
        _tiny_pdf(src)
        client = app.app.test_client()
        with open(src, 'rb') as fh:
            r = client.post('/api/compress', data={'file': (fh, 'a.pdf'), 'level': 'smart'},
                            content_type='multipart/form-data')
        assert r.status_code == 200 and r.data[:5] == b'%PDF-'
        assert app._compress_waiting == 0


def test_one_request_compress_says_busy_when_the_line_is_full():
    app = _app()
    with mock.patch.object(app, '_compress_waiting', app.COMPRESS_QUEUE), tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, 'a.pdf')
        _tiny_pdf(src)
        with open(src, 'rb') as fh:
            r = app.app.test_client().post('/api/compress', data={'file': (fh, 'a.pdf'), 'level': 'smart'},
                                           content_type='multipart/form-data')
        assert r.status_code == 503 and 'busy' in r.get_json()['error']


def test_password_protected_pdf_gets_a_clear_message():
    """Every tool tells the visitor to unlock first, instead of 'may be damaged...'."""
    app = _app()
    import pikepdf
    with tempfile.TemporaryDirectory() as d:
        src, locked, restricted = (os.path.join(d, n) for n in ('a.pdf', 'locked.pdf', 'restricted.pdf'))
        _tiny_pdf(src)
        with pikepdf.open(src) as p:
            p.save(locked, encryption=pikepdf.Encryption(user='open123', owner='own123', R=6))
        with pikepdf.open(src) as p:
            p.save(restricted, encryption=pikepdf.Encryption(user='', owner='own123', R=6))
        client = app.app.test_client()
        for path, extra in [('/api/rotate', {'angle': '90'}), ('/api/pdf-to-jpg', {}), ('/api/pdf-to-text', {}),
                            ('/api/watermark', {'text': 'X'}), ('/api/pdf-to-ppt', {}), ('/api/compress', {'level': 'smart'})]:
            with open(locked, 'rb') as fh:
                r = client.post(path, data={'file': (fh, 'locked.pdf'), **extra}, content_type='multipart/form-data')
            assert r.status_code == 422 and r.get_json()['error'] == app.PASSWORD_MESSAGE, path
        # A PDF that opens without a password (only editing restrictions) still works.
        assert not app._needs_password(restricted)
        with open(restricted, 'rb') as fh:
            r = client.post('/api/rotate', data={'file': (fh, 'r.pdf'), 'angle': '90'}, content_type='multipart/form-data')
        assert r.status_code == 200 and r.data[:5] == b'%PDF-'


def load_tests(loader, tests, pattern):
    """GitHub runs these with plain unittest, which does not pick up bare functions."""
    return unittest.TestSuite(unittest.FunctionTestCase(f) for n, f in sorted(globals().items())
                              if n.startswith('test_') and callable(f))
