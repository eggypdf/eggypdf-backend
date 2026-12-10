"""Long jobs run at low CPU priority; PDF to Word (editable) runs in its own limited process."""
import os
import subprocess
import tempfile

import pytest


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


def test_editable_conversion_timeout_gives_a_clear_message(monkeypatch):
    app = _app()

    def slow(*a, **k):
        raise subprocess.TimeoutExpired(cmd='pdf2docx', timeout=1)
    monkeypatch.setattr(app.subprocess, 'run', slow)
    with pytest.raises(app._ToolMessage, match='too complex'):
        app._editable_pdf_to_docx('in.pdf', 'out.docx')
    # the slot is given back even after a timeout
    assert app._PDF2DOCX_SLOTS.acquire(timeout=1)
    app._PDF2DOCX_SLOTS.release()


def test_visitor_sees_the_busy_message():
    app = _app()
    with app.app.test_request_context():
        resp, status = app._tool_error('Conversion failed', app._ToolMessage('The converter is busy.'))
        assert status == 503 and resp.get_json()['error'] == 'The converter is busy.'
