"""Entry points for the browser version (Safari on an iPad, or any browser).

worker.js runs this in Pyodide inside a Web Worker.  The three PDFs are
mounted read-only under /in, results are written to /out, and the caches live
in /cache (kept in the browser's storage).  Progress and log lines go to the
page with postMessage.  prepare() and build() return JSON text and never
raise, so the page can show any problem plainly.
"""
import gc
import json
import os
import shutil
import time
import traceback

import js
from pyodide.ffi import to_js

from .pipeline import Job, parse_sheets
from .util import Log

OUT = "/out"
_job = None
_last = [0.0, None]


def _limit_image_memory():
    """A scanned 34 x 22 inch sheet at 400 dpi decodes to over 100 MB, and
    MuPDF keeps decoded images in its cache.  A browser tab has far less room
    than a PC, so empty that cache before rendering a page with a big image."""
    import pymupdf as fitz
    if getattr(fitz.Page.get_pixmap, "_spl_limited", False):
        return
    orig = fitz.Page.get_pixmap

    def get_pixmap(self, *args, **kw):
        try:
            if any(im[2] * im[3] > 20_000_000 for im in self.get_images()):
                fitz.TOOLS.store_shrink(100)
        except Exception:
            pass
        return orig(self, *args, **kw)
    get_pixmap._spl_limited = True
    fitz.Page.get_pixmap = get_pixmap


_limit_image_memory()


def _post(kind, **kw):
    kw["kind"] = kind
    js.postMessage(to_js(kw, dict_converter=js.Object.fromEntries))


def _log(msg):
    _post("log", text=str(msg))


def _progress(stage, k, n):
    # Fast steps call this many times a second: send a new stage at once,
    # then about ten updates a second.
    now = time.time()
    if stage != _last[1] or now - _last[0] > 0.1 or (n and k >= n - 1):
        _last[0], _last[1] = now, stage
        _post("progress", stage=str(stage), k=int(k), n=int(n))


def _failure(exc):
    expected = isinstance(exc, (FileNotFoundError, RuntimeError, ValueError))
    return json.dumps(dict(ok=False, error=str(exc) or exc.__class__.__name__, expected=expected,
                           trace="".join(traceback.format_exception(exc))))


def _close_docs():
    if _job is None:
        return
    docs = [getattr(getattr(_job, "cp", None), "doc", None),
            getattr(getattr(_job, "spl", None), "doc", None),
            getattr(getattr(_job, "book", None), "_doc", None)]
    for d in docs:
        try:
            if d is not None and not d.is_closed:
                d.close()
        except Exception:
            pass


def reset():
    """Forget the last job and free its memory."""
    global _job
    _close_docs()
    _job = None
    gc.collect()


def prepare(plans, sp, book, scope, range_text):
    """Read the three PDFs and choose the pages."""
    global _job
    try:
        reset()
        shutil.rmtree(OUT, ignore_errors=True)
        os.makedirs(OUT, exist_ok=True)
        sheets = parse_sheets(range_text) if scope == "all" else None      # "Only these sheets" of the full set
        _job = Job(plans, sp or None, book, out_dir=OUT, log=Log(_log), progress=_progress, scope=scope,
                   sheets=sheets)                                    # (no Special Provisions: sp is "")
        review = _job.prepare()
        return json.dumps(dict(ok=True, review=review, summary=_job.summary(), items=_job.not_included))
    except Exception as e:                                   # shown to the user
        return _failure(e)


def build(check_sheet, add_index=False, extra_json="[]", bake=True):
    """Make the linked PDF (and the check sheet).  extra_json: the plan
    numbers ticked in the review, as a JSON list.  bake: bake the highlights
    into the pages (else they stay markups)."""
    try:
        extra = [str(x) for x in json.loads(extra_json or "[]")]
        res = _job.build(make_check_sheet=bool(check_sheet), add_index=bool(add_index), extra=extra, bake=bool(bake))
        out = dict(ok=True, out=res["out_path"], sheet=res.get("sheet_path"), lines=Job.result_lines(res),
                   problems=len(res["problems"]), pages=res["pages"], links=res["n_links"],
                   highlights=res["n_highlights"])
    except Exception as e:                                   # shown to the user
        out = None
        fail = _failure(e)
    reset()
    return json.dumps(out) if out else fail
