"""Shared helpers: plan-ID patterns, OCR, caching and small geometry utilities."""
import hashlib
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

import pymupdf as fitz

APP_NAME = "StdPlansLinker"
WEB = sys.platform == "emscripten"   # running inside a web browser (Pyodide), e.g. Safari on an iPad
INDEX_VERSION = 3  # bump when the book-index format or logic changes

# A Caltrans plan ID: 1-2 letter prefix, optional hyphen, digits, optional
# letter/digit suffix, optional "-digits" part.  Examples: A3A, A77N18, B0-1,
# B11-80A, ES-9A, RS1, T1A, D71.
ID_BODY = r"[A-Z]{1,2}-?\d{1,3}(?:[A-Z]{1,2}\d{0,2}[A-Z]?)?(?:-\d{1,3}[A-Z]?)?"
ID_RE = re.compile(r"^(?:RSP\s*)?(" + ID_BODY + r")$")
# Same, but allowing the letter O where a zero belongs ("BO-5").
ID_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9-])((?:RSP\s*)?(?:[A-Z]{1,2}O|[A-Z]{1,2})-?\d{0,3}(?:[A-Z]{1,2}\d{0,2}[A-Z]?)?(?:-\d{1,3}[A-Z]?)?)(?![A-Za-z0-9])"
)


def norm_id(s):
    """Normalise a plan ID as printed or as named in a bookmark.

    "BO-5" -> "B0-5", "a03a" -> "A3A", "RSP T3F2" -> "T3F2".
    """
    s = s.upper().replace(" ", "")
    s = re.sub(r"^RSP", "", s)
    s = re.sub(r"^([A-Z]{1,2})O-", r"\g<1>0-", s)  # letter O used for zero
    s = re.sub(r"(?<![0-9])0+(?=\d)", "", s)        # leading zeros
    return s


def is_id(s):
    return bool(ID_RE.match(s))


# ----------------------------------------------------------------- OCR ----
_TESS = None
_TESSDATA = None


def tesseract_cmd():
    """Find the Tesseract executable (PATH, then the usual Windows locations)."""
    global _TESS, _TESSDATA
    if WEB:                                      # the browser page brings its own Tesseract
        return "tesseract (in the browser)"
    if _TESS:
        return _TESS
    # The .exe carries its own copy of Tesseract (with its language data).
    for base in (getattr(sys, "_MEIPASS", None), os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else None):
        if base:
            exe = os.path.join(base, "tesseract", "tesseract.exe")
            if os.path.isfile(exe):
                _TESS = exe
                _TESSDATA = os.path.join(base, "tesseract", "tessdata")
                return exe
    cands = [os.environ.get("TESSERACT_CMD"), shutil.which("tesseract")]
    if sys.platform.startswith("win"):
        for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                     os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                     os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")):
            cands.append(os.path.join(base, "Tesseract-OCR", "tesseract.exe"))
    for c in cands:
        if c and os.path.isfile(c):
            _TESS = c
            return c
    raise RuntimeError(
        "Tesseract OCR was not found. Install it from https://github.com/UB-Mannheim/tesseract/wiki "
        "(step 2 in README.txt), then try again. If it's installed somewhere unusual, set the "
        "TESSERACT_CMD environment variable to the full path of tesseract.exe.")


def _run(args):
    kw = {}
    if sys.platform.startswith("win"):
        kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW: no console flashes
    # Tesseract writes UTF-8; Windows would otherwise decode it as cp1252 and
    # can fail on some byte values.
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", **kw)


def ocr_png(png_path, psm=6, tsv=False, whitelist=None):
    """Run Tesseract on an image file; return plain text or TSV text."""
    if WEB:
        return _ocr_png_web(png_path, psm, tsv, whitelist)
    args = [tesseract_cmd(), png_path, "-", "--psm", str(psm)]
    if _TESSDATA:
        args += ["--tessdata-dir", _TESSDATA]
    if whitelist:
        args += ["-c", "tessedit_char_whitelist=" + whitelist]
    if tsv:
        args.append("tsv")
    return _run(args).stdout


def _ocr_png_web(png_path, psm, tsv, whitelist):
    """Browser version: the same PNG goes to Tesseract compiled for the web
    (splOCR in worker.js), which gives the same output as tesseract.exe."""
    import js
    from pyodide.ffi import to_js
    with open(png_path, "rb") as fh:
        data = fh.read()
    return str(js.splOCR(to_js(data), int(psm), bool(tsv), whitelist or ""))


def ocr_pixmap(pix, psm=6, tsv=False, whitelist=None):
    fd, fn = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        pix.save(fn)
        return ocr_png(fn, psm=psm, tsv=tsv, whitelist=whitelist)
    finally:
        try:
            os.remove(fn)
        except OSError:
            pass


def ocr_array(arr, psm=7, whitelist=None):
    """OCR a grayscale numpy image (uint8, 0 = black)."""
    from PIL import Image
    fd, fn = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        Image.fromarray(arr).save(fn)
        return ocr_png(fn, psm=psm, whitelist=whitelist)
    finally:
        try:
            os.remove(fn)
        except OSError:
            pass


def ocr_tsv_words(pix, psm=6):
    """OCR a pixmap and return [(left, top, width, height, text)] in pixels."""
    import csv
    import io
    out = ocr_pixmap(pix, psm=psm, tsv=True)
    rows = csv.DictReader(io.StringIO(out), delimiter="\t", quoting=csv.QUOTE_NONE)
    words = []
    for r in rows:
        t = (r.get("text") or "").strip()
        if t:
            words.append((int(r["left"]), int(r["top"]), int(r["width"]), int(r["height"]), t))
    return words


# --------------------------------------------------------------- cache ----
def cache_dir():
    if WEB:
        d = "/cache"                             # kept in the browser's storage by worker.js
    elif sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        d = os.path.join(base, APP_NAME, "cache")
    else:
        d = os.path.join(os.path.expanduser("~"), ".cache", APP_NAME)
    os.makedirs(d, exist_ok=True)
    return d


def file_key(path):
    """Fast fingerprint of a big file: size + first and last MiB."""
    h = hashlib.sha1()
    size = os.path.getsize(path)
    h.update(str(size).encode())
    with open(path, "rb") as fh:
        h.update(fh.read(1 << 20))
        if size > (1 << 20):
            fh.seek(max(0, size - (1 << 20)))
            h.update(fh.read(1 << 20))
    return h.hexdigest()


def load_cache(kind, key):
    fn = os.path.join(cache_dir(), f"{kind}-{key}.json")
    if os.path.isfile(fn):
        try:
            with open(fn, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None
    return None


def save_cache(kind, key, data):
    fn = os.path.join(cache_dir(), f"{kind}-{key}.json")
    with open(fn, "w", encoding="utf-8") as fh:
        json.dump(data, fh)


# ------------------------------------------------------------ geometry ----
def _mats(page):
    """(rotation matrix, derotation matrix) of a page, kept on the page object:
    PyMuPDF recomputes them on every access, which is slow in loops."""
    m = getattr(page, "_spl_mats", None)
    if m is None:
        m = (page.rotation_matrix, page.derotation_matrix)
        try:
            page._spl_mats = m
        except AttributeError:
            pass
    return m


def disp(page, rect):
    """Unrotated page rect -> rect as displayed (rotation applied)."""
    return fitz.Rect(rect) * _mats(page)[0]


def undisp(page, rect):
    """Displayed rect -> unrotated page rect."""
    return fitz.Rect(rect) * _mats(page)[1]


def has_text(page, minimum=100):
    """True when the page has a real text layer (not a scan or outlined text)."""
    t = page.get_text()
    t = t.replace("Return to Table of Contents", "")
    return len(t.strip()) >= minimum


_OCR_LINES = {}


_DOC_TOKENS = itertools.count(1)


def page_key(page):
    """Which page this is, for the per-page caches: the document as opened
    (two documents opened from the same file, like the PDF rebuilt and
    checked again, are different, and so are two unnamed ones) and the page
    in it.  Each opened document gets a number of its own the first time."""
    doc = page.parent
    tok = getattr(doc, "_spl_key", None)
    if tok is None:
        tok = next(_DOC_TOKENS)
        try:
            doc._spl_key = tok
        except Exception:                          # a document that takes no attributes
            tok = ("id", id(doc))
    return (tok, doc.name, page.number, page.rotation)


def forget_pages(path=None):
    """Drop what the caches hold for the pages of `path` (or everything)."""
    from . import scan
    for cache in (_OCR_LINES, scan._CACHE):
        for k in [k for k in cache if path is None or k[0][1] == path]:
            del cache[k]


def ocr_lines(page, dpi=300):
    """Text lines read by OCR, for pages with no text layer (scans, or CAD
    text turned into outlines).  Same form as lines_of(); each line also has
    'words': [(displayed rect, text)]."""
    # Full-size plan sheets would make huge images at 300 dpi: keep the long
    # side to about 6000 pixels (still ~170 dpi on a 34 x 22 inch sheet).
    dpi = int(min(dpi, 6000 * 72 / max(page.rect.width, page.rect.height)))   # get_pixmap wants a whole number
    key = (page_key(page), round(dpi))
    if key in _OCR_LINES:
        return _OCR_LINES[key]
    import csv
    import io
    pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY, annots=False)
    out = ocr_pixmap(pix, psm=11, tsv=True)
    groups = {}
    for r in csv.DictReader(io.StringIO(out), delimiter="\t", quoting=csv.QUOTE_NONE):
        t = (r.get("text") or "").strip()
        if r.get("level") != "5" or not t:
            continue
        k = (r["block_num"], r["par_num"], r["line_num"])
        groups.setdefault(k, []).append((int(r["left"]), int(r["top"]), int(r["width"]), int(r["height"]), t))
    s = 72.0 / dpi
    lines = []
    junk = " |~\u2014\u2013-\u201c\u201d\"'`.,:;_"
    for ws in groups.values():
        ws.sort()
        words = [(fitz.Rect(x * s, y * s, (x + w) * s, (y + h) * s), t) for x, y, w, h, t in ws]
        # trim stray marks OCR picks up from leader lines at either end
        while words and not words[0][1].strip(junk):
            words.pop(0)
        while words and not words[-1][1].strip(junk):
            words.pop()
        if not words:
            continue
        r0, t0 = words[0]
        k = len(t0) - len(t0.lstrip(junk))
        if k:
            words[0] = (fitz.Rect(r0.x0 + k / len(t0) * r0.width, r0.y0, r0.x1, r0.y1), t0[k:])
        r1, t1 = words[-1]
        k = len(t1) - len(t1.rstrip(junk))
        if k:
            words[-1] = (fitz.Rect(r1.x0, r1.y0, r1.x1 - k / len(t1) * r1.width, r1.y1), t1[:len(t1) - k])
        text = " ".join(t for _r, t in words)
        D = fitz.Rect(words[0][0])
        for r_, _t in words[1:]:
            D |= r_
        lines.append(dict(t=text, r=undisp(page, D), d=D, sz=D.height / 0.72, spans=[], words=words, ocr=True))
    # OCR sometimes splits one line of text at a wide space: join pieces on the
    # same baseline that nearly touch (left to right, looking only at lines in
    # nearby height bands).
    lines.sort(key=lambda l: l["d"].x0)
    out, bands = [], {}
    for l in lines:
        d = l["d"]
        band = int(d.y0 // 4)
        target = None
        for k in (band - 1, band, band + 1):
            for o in bands.get(k, ()):
                od = o["d"]
                h = max(od.height, d.height)
                if (abs(od.y0 - d.y0) < 0.3 * h and abs(od.y1 - d.y1) < 0.3 * h
                        and -0.2 * h <= d.x0 - od.x1 < 1.0 * h):
                    target = o
                    break
            if target:
                break
        if target:
            D = target["d"] | d
            target.update(t=target["t"] + " " + l["t"], d=D, r=undisp(page, D), sz=D.height / 0.72,
                          words=target["words"] + l["words"])
        else:
            out.append(l)
            bands.setdefault(band, []).append(l)
    lines = sorted(out, key=lambda l: (round(l["d"].y0), l["d"].x0))
    _OCR_LINES[key] = lines
    if len(_OCR_LINES) > 64:
        _OCR_LINES.pop(next(iter(_OCR_LINES)))
    return lines


def page_words(page):
    """get_text('words')-style tuples (x0, y0, x1, y1, text), unrotated; by
    OCR when the page has no text layer (with the plan bubbles read on their
    own, see scan.py)."""
    if has_text(page):
        return page.get_text("words")
    from .scan import bubbles_on, repaired_words
    bubbles = bubbles_on(page)
    out = []
    for words in repaired_words(ocr_lines(page)):
        for r, t in words:
            r = fitz.Rect(r)
            if any(fitz.Rect(b["rect"]).contains((r.tl + r.br) / 2) for b in bubbles):
                continue
            u = undisp(page, r)
            out.append((u.x0, u.y0, u.x1, u.y1, t))
    for b in bubbles:
        for t, r in ((b["id"], b["id_rect"]), (b["detail"], b["detail_rect"])):
            if t and r is not None:
                u = undisp(page, r)
                out.append((u.x0, u.y0, u.x1, u.y1, t))
    return out


def lines_of(page, clip=None, ocr=True):
    """Text lines with unrotated rect, displayed rect, max font size (by OCR
    when the page has no text layer, unless ocr=False).  clip: a displayed
    rect to read only part of the page."""
    if not has_text(page):
        if not ocr:
            return []
        L = ocr_lines(page)
        return [l for l in L if clip is None or fitz.Rect(clip).intersects(l["d"])]
    out = []
    for b in page.get_text("dict", clip=undisp(page, clip) if clip is not None else None)["blocks"]:
        for l in b.get("lines", []):
            s = "".join(x["text"] for x in l["spans"]).strip()
            if not s:
                continue
            out.append(dict(t=s, r=fitz.Rect(l["bbox"]), d=disp(page, l["bbox"]),
                            sz=max(x["size"] for x in l["spans"]), spans=l["spans"]))
    return out


class Log:
    """Collects progress messages; optionally forwards them to a callback."""

    def __init__(self, cb=None):
        self.cb = cb
        self.lines = []

    def __call__(self, msg):
        self.lines.append(msg)
        if self.cb:
            self.cb(msg)
        else:
            print(msg, flush=True)


def close_splash():
    """Close the start-up picture the .exe shows while it unpacks."""
    try:
        import pyi_splash
        pyi_splash.close()
    except Exception:                            # not running as the .exe
        pass
