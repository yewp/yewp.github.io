"""Find callouts on a page, find the detail a callout names, and fit
highlights tightly to the printed glyphs."""
import difflib
import re

import numpy as np
import pymupdf as fitz

from . import scan
from .contract import long_x_regions
from .util import (ID_TOKEN_RE, disp, has_text, is_id, lines_of, norm_id, ocr_lines, ocr_tsv_words,
                   page_words, undisp)

STD_CTX = re.compile(r"\b(?:STANDARD|STD\.?)\s+PLANS?\b", re.I)
# A line that ends with "Standard Plan(s)", maybe with plan numbers listed after it.
OPEN_STD = re.compile(r"\b(?:STANDARD|STD\.?)\s+PLANS?(?:[\s,&]+(?:AND|OR|(?:RSP\s*)?[A-Z]{1,2}O?-?\d[A-Z0-9-]*))*[\s,]*$",
                      re.I)
STARTS_WITH_ID = re.compile(r"^\(?(?:RSP\s*)?[A-Z]{1,2}O?-?\d")


def _union(rs):
    u = fitz.Rect(rs[0])
    for r in rs[1:]:
        u |= fitz.Rect(r)
    return u


class PageCallouts:
    """Callouts on one page: bubbles (plan ID over detail) and plan IDs in notes."""

    def __init__(self, page, universe=None):
        self.page = page
        self.universe = universe              # plan IDs worth looking for (None: any ID)
        self.W, self.H = page.rect.width, page.rect.height
        drawings = page.get_drawings()
        rm = page.rotation_matrix
        ma, mb, mc, md, me, mf = rm.a, rm.b, rm.c, rm.d, rm.e, rm.f
        self.xregions = long_x_regions(page, drawings)
        self.circles, self.hsegs = [], []
        for d in drawings:
            it = d["items"]
            if len(it) >= 4 and all(i[0] == "c" for i in it):
                r = d["rect"]
                dr = disp(page, r)
                if 0.008 * self.W < dr.width < 0.06 * self.W and abs(r.width - r.height) < max(2, 0.06 * r.width):
                    if not any(abs(r.x0 - u.x0) < 1.5 and abs(r.y0 - u.y0) < 1.5 and abs(r.x1 - u.x1) < 1.5 for u in self.circles):
                        self.circles.append(fitz.Rect(r))
            for i in it:
                if i[0] == "l":
                    p, q = i[1], i[2]
                    ax, ay = ma * p.x + mc * p.y + me, mb * p.x + md * p.y + mf
                    bx, by = ma * q.x + mc * q.y + me, mb * q.x + md * q.y + mf
                    if abs(ay - by) < 0.6 and abs(ax - bx) > 3:
                        self.hsegs.append((min(ax, bx), max(ax, bx), (ay + by) / 2))
        # On a scan the bubbles are found in the picture and read on their own.
        self.scan_bubbles = [] if has_text(page) else scan.bubbles_on(page)
        for b in self.scan_bubbles:
            self.circles.append(undisp(page, b["rect"]))
            self.hsegs.append(b["div"])
        self._words = None
        self._above, self._boxes = {}, None
        self.lines = self._raw_lines()

    def _raw_lines(self):
        if not has_text(self.page):
            return self._ocr_raw_lines()
        out = []
        for b in self.page.get_text("rawdict")["blocks"]:
            for l in b.get("lines", []):
                chars = [c for s in l["spans"] for c in s["chars"]]
                if not chars:
                    continue
                text = "".join(c["c"] for c in chars)
                out.append(dict(text=text, chars=chars, r=fitz.Rect(l["bbox"]), d=disp(self.page, l["bbox"])))
        return out

    def _ocr_raw_lines(self):
        """Lines from OCR with a box per character (spread evenly over each
        word), so the ID search works the same as on a text layer.  What OCR
        made of the bubbles is replaced by the bubbles read on their own."""
        out = []
        inside = [fitz.Rect(b["rect"]) for b in self.scan_bubbles]

        def line(words):
            chars = []
            for k, (r, t) in enumerate(words):
                if k:
                    pr = words[k - 1][0]
                    chars.append(dict(c=" ", bbox=tuple(undisp(self.page, fitz.Rect(pr.x1, r.y0, max(pr.x1, r.x0), r.y1)))))
                n = max(1, len(t))
                for j, ch in enumerate(t):
                    cr = fitz.Rect(r.x0 + j * r.width / n, r.y0, r.x0 + (j + 1) * r.width / n, r.y1)
                    chars.append(dict(c=ch, bbox=tuple(undisp(self.page, cr))))
            d = fitz.Rect(words[0][0])
            for r, _t in words[1:]:
                d |= r
            return dict(text="".join(c["c"] for c in chars), chars=chars, r=undisp(self.page, d), d=d)
        for words in scan.repaired_words(ocr_lines(self.page)):
            words = [(r, t) for r, t in words
                     if not any(b.contains((fitz.Rect(r).tl + fitz.Rect(r).br) / 2) for b in inside)]
            if words:
                out.append(line(words))
        self._join_std_pieces(out)
        for b in self.scan_bubbles:
            out.append(line([(fitz.Rect(b["id_rect"]), b["id"])]))
            if b["detail"] and b["detail_rect"] is not None:
                out.append(line([(fitz.Rect(b["detail_rect"]), b["detail"])]))
        return out

    def _join_std_pieces(self, lines):
        """OCR can cut one row of a note into pieces: "see Standard Plans" |
        "B0-1".  Put a piece that starts with a plan number back after the
        piece just to its left that ends with "Standard Plan(s)" (and any plan
        numbers listed after it), so the number keeps its context, as on a
        text layer."""
        joined = True
        while joined:
            joined = False
            for a in lines:
                if not OPEN_STD.search(a["text"]):
                    continue
                h = a["d"].height
                for b in lines:
                    if b is a or not STARTS_WITH_ID.match(b["text"]):
                        continue
                    over = min(a["d"].y1, b["d"].y1) - max(a["d"].y0, b["d"].y0)
                    gap = b["d"].x0 - a["d"].x1
                    if over >= 0.6 * min(h, b["d"].height) and -2 <= gap <= 3 * h:
                        sp = fitz.Rect(a["d"].x1, b["d"].y0, max(a["d"].x1, b["d"].x0), b["d"].y1)
                        a["chars"] = a["chars"] + [dict(c=" ", bbox=tuple(undisp(self.page, sp)))] + b["chars"]
                        a["text"] = a["text"] + " " + b["text"]
                        a["d"] = fitz.Rect(a["d"]) | b["d"]
                        a["r"] = undisp(self.page, a["d"])
                        lines.remove(b)
                        joined = True
                        break
                if joined:
                    break

    def _divider(self, circ):
        dc = disp(self.page, circ)
        cy, w = (dc.y0 + dc.y1) / 2, dc.width
        return any(abs(y - cy) < 0.25 * w and x0 >= dc.x0 - 1 and x1 <= dc.x1 + 1 and (x1 - x0) > 0.6 * w
                   for x0, x1, y in self.hsegs)

    def _xregion(self, rect):
        """The crossed-out area (displayed rect) a callout sits in, or None."""
        c = disp(self.page, rect)
        pt = fitz.Point((c.x0 + c.x1) / 2, (c.y0 + c.y1) / 2)
        return next((fitz.Rect(x) for x in self.xregions if x.contains(pt)), None)

    def _crossed(self, rect):
        return self._xregion(rect) is not None

    def _line_above(self, ln):
        key = id(ln)
        if key in self._above:
            return self._above[key]
        if self._boxes is None:
            self._boxes = [(o, o["d"].x0, o["d"].y0, o["d"].x1, o["d"].y1) for o in self.lines]
        d = ln["d"]
        dx0, dy0, dx1, dh, dw = d.x0, d.y0, d.x1, d.height, d.width
        lo, hi = dy0 - 1.8 * dh, dy0 + 0.3 * dh
        best, best_y1 = None, None
        for o, x0, y0, x1, y1 in self._boxes:
            if o is ln or y1 > hi or y1 < lo:
                continue
            ov = (x1 if x1 < dx1 else dx1) - (x0 if x0 > dx0 else dx0)
            if ov > 0.3 * min(x1 - x0, dw) and (best is None or y1 > best_y1):
                best, best_y1 = o, y1
        self._above[key] = best
        return best

    def _std_context(self, ln, start):
        """True if "Standard Plan(s)" comes before the ID in the same clause."""
        ctx = ln["text"][:start]
        cur = ln
        for _ in range(3):
            ms = list(STD_CTX.finditer(ctx))
            if ms:
                tail = ctx[ms[-1].end():]
                return not (";" in tail or re.search(r"\.\s+[A-Z(]", tail))
            if re.search(r"\.\s*$", ctx.strip()[-2:] or "") and ctx.strip():
                return False
            cur = self._line_above(cur)
            if cur is None:
                return False
            ctx = cur["text"] + " " + ctx
        return False

    def find(self, exclude=None):
        """All callouts to plan IDs in the universe.

        Each callout: dict(id, kind 'bubble'|'text', rect (unrotated), detail,
        crossed, divider, ctx (text callouts: Standard Plan context), line, raw).
        """
        out = []
        for ln in self.lines:
            for m in ID_TOKEN_RE.finditer(ln["text"]):
                raw = m.group(1)
                pid = norm_id(raw)
                if not is_id(pid) or pid == exclude:
                    continue
                if self.universe is not None and pid not in self.universe:
                    continue
                r = _union([c["bbox"] for c in ln["chars"][m.start(1):m.end(1)]])
                ctr = fitz.Point((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2)
                circ = next((c for c in self.circles if c.contains(ctr)), None)
                if circ is not None:
                    dc = disp(self.page, circ)
                    tr = disp(self.page, r)
                    div = self._divider(circ)
                    if div and (tr.y0 + tr.y1) / 2 > (dc.y0 + dc.y1) / 2:
                        continue                  # below the divider: the detail name, not a plan
                    det = []
                    if self._words is None:
                        self._words = page_words(self.page)
                    for w in self._words:
                        wc = fitz.Point((w[0] + w[2]) / 2, (w[1] + w[3]) / 2)
                        if not circ.contains(wc):
                            continue
                        wr = disp(self.page, fitz.Rect(w[:4]))
                        if wr.y0 > (dc.y0 + dc.y1) / 2 - 1 and wr.y0 > tr.y1 - 0.5:
                            det.append(w[4])
                    # A plan bubble has a divider line (ID over detail); an ID in a
                    # plain circle (a pier or post label) needs "Standard Plan" before it.
                    out.append(dict(id=pid, kind="bubble", rect=fitz.Rect(circ), detail=" ".join(det),
                                    crossed=self._crossed(circ), xregion=self._xregion(circ), divider=div,
                                    ctx=div or self._std_context(ln, m.start(1)), line=ln["text"], raw=raw))
                else:
                    out.append(dict(id=pid, kind="text", rect=r, detail="", crossed=self._crossed(r), xregion=self._xregion(r),
                                    divider=False, ctx=self._std_context(ln, m.start(1)),
                                    line=ln["text"], raw=raw, line_rect=fitz.Rect(ln["r"])))
        return out


# ------------------------------------------------------------- details --
def detail_core(detail):
    return re.sub(r"(?i)^(?:BRIDGE\s+)?DET(?:AIL|\.)?\s*", "", detail.strip()).strip()


def find_label(page, detail, L=None):
    """Lines that label a detail, e.g. 'BRIDGE DETAIL 3-7', 'DETAIL U-12', 'DETAIL X'."""
    L = L or lines_of(page)
    d = re.escape(detail_core(detail))
    pat = re.compile(r"(?i)(?:BRIDGE\s+)?DET(?:AIL|\.)?\s*" + d)
    return [l for l in L if pat.fullmatch(l["t"].strip())]


def title_for(page, lab, L=None):
    """Title lines that belong to a detail label (below it, else above it)."""
    L = L or lines_of(page)

    def ok(l, ref):
        d, cd = l["d"], ref["d"]
        ov = min(d.x1, cd.x1) - max(d.x0, cd.x0)
        return ov > min(0.5 * min(d.width, cd.width), 15)

    def istitle(l):
        return (l["sz"] >= lab["sz"] * 0.98 and l["t"] == l["t"].upper() and not l["t"].startswith("(")
                and re.search("[A-Z]{3}", l["t"]) and not re.match(r"(?i)(BRIDGE )?(DETAIL|SECTION|VIEW|TABLE) ", l["t"]))

    def walk(sign):
        res, cur, skipped = [], lab, 0
        while True:
            best = None
            for l in L:
                if l is cur or l is lab or l in res or not ok(l, (lab if (skipped and not res) else cur)):
                    continue
                gap = (l["d"].y0 - cur["d"].y1) if sign > 0 else (cur["d"].y0 - l["d"].y1)
                lim = 9 if (res or sign < 0) else (20 if (l["sz"] >= 1.1 * lab["sz"] and l["t"] == l["t"].upper()) else 9)
                if -0.5 < gap < lim and (best is None or gap < best[0]):
                    best = (gap, l)
            if not best:
                break
            l = best[1]
            if istitle(l):
                res.append(l)
                cur = l
            elif not res and skipped == 0 and sign > 0 and l["t"] != l["t"].upper():
                skipped, cur = 1, l
            else:
                break
        return res

    r = walk(1)
    if not r:
        r = walk(-1)[::-1]
    return r


def title_block_lines(page, L=None):
    """The plan title in a standard plan's title block (between the state
    caption and NO SCALE)."""
    L = L or lines_of(page)
    dots = [l for l in L if l["t"].upper().startswith("DEPARTMENT OF TRANSPORTATION")]
    if not dots:
        return []
    dot = max(dots, key=lambda l: l["d"].y0)
    ns = [l for l in L if l["t"].upper().startswith("NO SCALE") and l["d"].y0 > dot["d"].y1]
    ylim = min([l["d"].y0 for l in ns]) if ns else dot["d"].y1 + 40
    c = [l for l in L if l["d"].y0 > dot["d"].y1 - 0.5 and l["d"].y1 < ylim + 0.5
         and l["d"].x1 > dot["d"].x0 - 80 and l["d"].x0 < dot["d"].x1 + 80 and l["t"] != dot["t"]]
    c.sort(key=lambda l: (l["d"].y0, l["d"].x0))
    return c


# -------------------------------------------------------------- snapping --
def snap_line(page, line_r):
    """Tighten a text line's box to the ink actually drawn."""
    rm = page.rotation_matrix
    D = fitz.Rect(line_r) * rm
    clip = fitz.Rect(D.x0 - 0.6 * D.height, D.y0 - 0.1 * D.height, D.x1 + 0.6 * D.height, D.y1 + 0.1 * D.height) & page.rect
    z = max(6, min(16, 48 / max(D.height, 1)))
    pix = page.get_pixmap(clip=clip, matrix=fitz.Matrix(z, z), colorspace=fitz.csGRAY, annots=False)
    a = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.h, pix.w) < 140
    prof = a.sum(axis=1)
    if prof.max() == 0:
        return fitz.Rect(line_r)
    thr = 0.04 * prof.max()
    segs, st = [], None
    for k, v in enumerate(prof):
        if v > thr and st is None:
            st = k
        if v <= thr and st is not None:
            segs.append((st, k))
            st = None
    if st is not None:
        segs.append((st, len(prof)))
    bs = max(segs, key=lambda sg: prof[sg[0]:sg[1]].sum())
    b = a[bs[0]:bs[1]]
    cols = np.nonzero(b.any(axis=0))[0]
    gap = int(0.9 * D.height * z)
    runs, s0, pv = [], cols[0], cols[0]
    for x in cols[1:]:
        if x - pv > gap:
            runs.append((s0, pv))
            s0 = x
        pv = x
    runs.append((s0, pv))
    ex0, ex1 = (D.x0 - clip.x0) * z, (D.x1 - clip.x0) * z
    runs = [r for r in runs if r[1] > ex0 and r[0] < ex1] or runs
    lo, hi = min(r[0] for r in runs), max(r[1] for r in runs) + 1
    rows = np.nonzero(b[:, lo:hi].any(axis=1))[0]
    R = fitz.Rect(clip.x0 + lo / z, clip.y0 + (bs[0] + rows[0]) / z, clip.x0 + hi / z, clip.y0 + (bs[0] + rows[-1] + 1) / z)
    return R * page.derotation_matrix


def _n(t):
    return (t.upper().replace("O", "0").replace("I", "1").replace("L", "1").replace("|", "1")
            .replace("S", "5").replace("Z", "2").replace("B", "8"))


def snap_token(page, raw, tok_r, line_text, line_r):
    """Fit a plan ID's box to its glyphs.

    CAD fonts often report character positions that are off from the drawn
    glyphs, so the line is OCR'd and the ID located in the OCR result.
    Returns (rect, how).
    """
    rm = page.rotation_matrix
    D, T = fitz.Rect(line_r) * rm, fitz.Rect(tok_r) * rm
    cwe = D.width / max(1, len(line_text))
    clip = fitz.Rect(D.x0 - 3 * cwe, D.y0 - 0.15 * D.height, D.x1 + 3 * cwe, D.y1 + 0.15 * D.height) & page.rect
    z = max(8, min(20, 48 / max(D.height, 1)))
    pix = page.get_pixmap(clip=clip, matrix=fitz.Matrix(z, z), colorspace=fitz.csGRAY, annots=False)
    ws = ocr_tsv_words(pix, psm=7)
    mg = []
    for w in sorted(ws):
        if mg and w[0] - (mg[-1][0] + mg[-1][2]) < 0.55 * max(w[3], mg[-1][3]):
            m = mg[-1]
            x0, y0 = min(m[0], w[0]), min(m[1], w[1])
            x1, y1 = max(m[0] + m[2], w[0] + w[2]), max(m[1] + m[3], w[1] + w[3])
            mg[-1] = (x0, y0, x1 - x0, y1 - y0, m[4] + w[4])
        else:
            mg.append(w)
    ws = mg
    a = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.h, pix.w) < 140
    est = ((T.x0 + T.x1) / 2 - clip.x0) * z
    nt = _n(raw)
    words = list(re.finditer(r"\S+", line_text))
    ci = None
    for m in re.finditer(r"(?<![A-Za-z0-9-])" + re.escape(raw) + r"(?![A-Za-z0-9])", line_text):
        if ci is None or abs(m.start() / len(line_text) - (T.x0 - D.x0) / D.width) < abs(ci / len(line_text) - (T.x0 - D.x0) / D.width):
            ci = m.start()
    if ci is None or not ws:
        return fitz.Rect(tok_r), "fallback"
    tw = [m for m in words if m.start() <= ci < m.end()][0]
    cands = [w for w in ws if nt in _n(w[4])]
    if cands:
        w = min(cands, key=lambda w: abs(w[0] + w[2] / 2 - est))
        txt = w[4]
    else:
        def score(w):
            return difflib.SequenceMatcher(None, _n(w[4]), _n(tw.group())).ratio() - abs(w[0] + w[2] / 2 - est) / (a.shape[1] + 1)
        w = max(ws, key=score)
        if difflib.SequenceMatcher(None, _n(w[4]), _n(tw.group())).ratio() < 0.5:
            return fitz.Rect(tok_r), "fallback"
        txt = tw.group()
    x0, y0, ww, hh, _t = w
    ya, yb = max(0, y0 - 2), min(a.shape[0], y0 + hh + 2)
    prof = a[ya:yb, x0:x0 + ww].sum(axis=1)
    segs, st = [], None
    thr = 0.04 * prof.max() if prof.max() > 0 else 0
    for k, v in enumerate(prof):
        if v > thr and st is None:
            st = k
        if v <= thr and st is not None:
            segs.append((st, k))
            st = None
    if st is not None:
        segs.append((st, len(prof)))
    if segs:
        bs = max(segs, key=lambda sg: prof[sg[0]:sg[1]].sum())
        ya, yb = ya + bs[0], ya + bs[1]
    a = a[ya:yb]
    clip = fitz.Rect(clip.x0, clip.y0 + ya / z, clip.x1, clip.y0 + yb / z)
    sub = a[:, x0:x0 + ww]
    cols = np.nonzero(sub.any(axis=0))[0]
    blobs = []
    if len(cols):
        s0, pv = cols[0], cols[0]
        for x in cols[1:]:
            if x - pv > 1:
                blobs.append([s0, pv])
                s0 = x
            pv = x
        blobs.append([s0, pv])

    def bh(b):
        return len(np.nonzero(sub[:, b[0]:b[1] + 1].any(axis=1))[0])
    blobs = [b for b in blobs if not (b is blobs[-1] and bh(b) <= 3 and (b[1] - b[0]) < 0.3 * ww / max(1, len(txt)))]
    k = _n(txt).find(nt)
    lead, trail = (txt[:k], txt[k + len(raw):]) if k >= 0 else ("", "")

    def small(b):
        rr = np.nonzero(sub[:, b[0]:b[1] + 1].any(axis=1))[0]
        med = np.median([bb[1] - bb[0] + 1 for bb in blobs]) if blobs else 1
        return ((rr[-1] - rr[0] + 1) < 0.45 * hh or (b[1] - b[0] + 1) < 0.6 * med) if len(rr) else True
    for ch in reversed(trail):
        if blobs and ((ch in ".,;:" and small(blobs[-1])) or ch in ")"):
            blobs.pop()
        elif blobs and ch.isalnum():
            blobs.pop()
    for _ch in lead:
        if blobs:
            blobs.pop(0)
    if not blobs:
        return fitz.Rect(tok_r), "fallback"
    lo, hi = x0 + blobs[0][0], x0 + blobs[-1][1] + 1
    rr = np.nonzero(a[:, lo:hi].any(axis=1))[0]
    R = fitz.Rect(clip.x0 + lo / z, clip.y0 + rr[0] / z, clip.x0 + hi / z, clip.y0 + (rr[-1] + 1) / z)
    return R * page.derotation_matrix, "ocr"
