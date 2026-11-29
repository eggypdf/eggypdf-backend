"""Bounded smart PDF compression worker; uses existing pypdf and Pillow dependencies."""
import io
import os
import sys
import time
import zlib
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, NumberObject, DictionaryObject, ArrayObject
from PIL import Image


def smart_compress(source, target, seconds=23):
    deadline = time.monotonic() + seconds
    reader = PdfReader(source, strict=False)
    if reader.is_encrypted or not reader.pages:
        raise ValueError('Encrypted or empty PDF')
    root = reader.trailer['/Root']
    # Avoid altering signed, interactive, archived or layered documents.
    if any(key in root for key in ('/AcroForm', '/Perms', '/OCProperties', '/OutputIntents', '/StructTreeRoot')):
        return False
    if any('/Annots' in page for page in reader.pages) or '/Names' in root or '/AF' in root:
        return False
    # Fast exit for already-small, ordinary documents with no image resources
    # or Photoshop payload. Do not rebuild an already compact text document.
    def has_image_work(page):
        res = (page.get('/Resources') or DictionaryObject()).get_object()
        return bool(res.get('/XObject') or page.get('/PieceInfo'))
    if not any(has_image_work(page) for page in reader.pages):
        return False
    original_text = [page.extract_text() for page in reader.pages]
    if time.monotonic() >= deadline:
        return False
    for page in reader.pages:
        piece = page.get('/PieceInfo')
        if piece and '/AdobePhotoshop' in piece.get_object():
            del piece.get_object()['/AdobePhotoshop']
            if not piece.get_object():
                del page['/PieceInfo']
    writer = PdfWriter(clone_from=reader)
    # Only optimize directly placed, simple JPEG images; leave masks, forms,
    # indexed and ICCBased images untouched. Never flatten a page.
    placements = {}
    eligible = True
    for page in writer.pages:
        if time.monotonic() >= deadline:
            return False
        res = (page.get('/Resources') or DictionaryObject()).get_object()
        xobjs = (res.get('/XObject') or DictionaryObject()).get_object()
        if '/Pattern' in res or any(v.get_object().get('/Subtype') == '/Form' for v in xobjs.values()):
            eligible = False
        # Conservative sizing: maximum page dimension, including UserUnit.
        span = max(float(page.mediabox.width), float(page.mediabox.height)) * float(page.get('/UserUnit', 1))
        for ref in xobjs.values():
            obj = ref.get_object()
            key = obj.indirect_reference.idnum if obj.indirect_reference else id(obj)
            if key not in placements or span > placements[key][0]:
                placements[key] = (span, obj)
    if eligible:
        for span, obj in placements.values():
            if time.monotonic() >= deadline - 2:
                break
            filters_in = obj.get('/Filter')
            if not isinstance(filters_in, (list, tuple)):
                filters_in = [filters_in]
            if obj.get('/Subtype') != '/Image' or list(filters_in) not in (
                ['/DCTDecode'], ['/ASCII85Decode', '/DCTDecode'], ['/FlateDecode', '/DCTDecode']):
                continue
            if any(k in obj for k in ('/SMask', '/Mask', '/ImageMask', '/Decode', '/Alternates', '/OPI')):
                continue
            color = obj.get('/ColorSpace')
            if color not in ('/DeviceRGB', '/DeviceGray', '/DeviceCMYK') or obj.get('/BitsPerComponent') != 8:
                continue
            raw = obj._data
            if len(raw) < 50000:
                continue
            w, h = int(obj['/Width']), int(obj['/Height'])
            if w <= 0 or h <= 0 or w*h > 60_000_000:
                continue
            scale = min(1., max(1., span * 150 / 72) / max(w,h))
            size = (max(1, round(w*scale)), max(1, round(h*scale)))
            try:
                jpeg = obj.get_data() if len(filters_in) > 1 else raw
                with Image.open(io.BytesIO(jpeg)) as im:
                    if im.mode != {'/DeviceRGB':'RGB','/DeviceGray':'L','/DeviceCMYK':'CMYK'}[str(color)]:
                        continue
                    icc = im.info.get('icc_profile')
                    im.draft(im.mode, (max(1,w//2), max(1,h//2)) if scale <= .501 else size)
                    im.load()
                    if im.size != size:
                        im = im.resize(size, Image.Resampling.LANCZOS)
                    buf = io.BytesIO()
                    kwargs = {'quality': 65, 'optimize': False}
                    if icc:
                        kwargs['icc_profile'] = icc
                    im.save(buf, 'JPEG', **kwargs)
                    data = buf.getvalue()
                wrapped = zlib.compress(data, 3)
                if len(wrapped) < len(data):
                    data = wrapped
                    filters = ArrayObject([NameObject('/FlateDecode'), NameObject('/DCTDecode')])
                else:
                    filters = NameObject('/DCTDecode')
                if len(data) >= len(raw):
                    continue
                obj._data = data
                obj[NameObject('/Filter')] = filters
                obj[NameObject('/Width')] = NumberObject(size[0])
                obj[NameObject('/Height')] = NumberObject(size[1])
                obj.pop('/DecodeParms', None)
            except (OSError, ValueError, SyntaxError):
                continue
    if time.monotonic() >= deadline:
        return False
    # pypdf versions differ in their optimization API. The subsequent
    # pikepdf rewrite also removes unreachable objects, including editing data.
    optimize = getattr(writer, 'compress_identical_objects', None)
    if callable(optimize):
        try:
            # Both old and current pypdf default to duplicate and orphan removal.
            # Avoid deprecated keyword names removed by pypdf 7.
            optimize()
        except (TypeError, AttributeError):
            pass
    with open(target, 'wb') as fh:
        writer.write(fh)
    # Use a second, lossless structural pass only when the result needs it
    # and there is time available. Keep the first candidate if cleanup fails.
    if time.monotonic() < deadline - 3:
        compact = target + '.compact'
        try:
            import pikepdf
            with pikepdf.open(target) as pdf:
                pdf.save(compact, compress_streams=True,
                         object_stream_mode=pikepdf.ObjectStreamMode.generate)
            if os.path.getsize(compact) < os.path.getsize(target):
                os.replace(compact, target)
        except Exception:
            pass
        finally:
            if os.path.exists(compact):
                os.unlink(compact)
    if os.path.getsize(target) >= os.path.getsize(source):
        return False
    result = PdfReader(target, strict=True)
    if len(result.pages) != len(reader.pages):
        return False
    for i, (before, after) in enumerate(zip(reader.pages, result.pages)):
        if original_text[i] != after.extract_text() or before.mediabox != after.mediabox:
            return False
    return True


if __name__ == '__main__':
    try:
        import resource
        limit = 512 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        sys.exit(0 if smart_compress(sys.argv[1], sys.argv[2], float(sys.argv[3])) else 2)
    except Exception as exc:
        print('Smart compression failed: ' + type(exc).__name__, file=sys.stderr)
        sys.exit(1)
