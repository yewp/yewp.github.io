"""Check the finished PDF: every link lands where it should, every highlight
covers what it should; optionally make a check sheet of every highlight."""
import re

import pymupdf as fitz

from . import scan
from .callouts import _n, snap_token
from .util import Log, forget_pages, has_text, page_words, undisp


def _link_rect(doc, page, xref):
    ob = doc.xref_object(xref, compressed=True)
    m = re.search(r"/Rect\s*\[([^\]]*)\]", ob)
    v = [float(x) for x in m.group(1).split()]
    r = fitz.Rect(v[0], v[1], v[2], v[3])
    # PDF coords (origin bottom left, unrotated) -> PyMuPDF unrotated coords
    H = page.mediabox.height
    return fitz.Rect(r.x0, H - r.y1, r.x1, H - r.y0), ob


def _has_id(text, pid):
    t = re.sub(r"\b([A-Z]{1,2})O-", r"\g<1>0-", text.upper())
    if re.search(r"(?<![A-Z0-9-])" + re.escape(pid) + r"(?![A-Z0-9])", t):
        return True
    return _n(pid) in _n(re.sub(r"\s+", "", t))


def check(out_path, info, log=None, progress=None):
    """Returns a dict: problems (must look at), notes (fine but worth knowing),
    counts."""
    log = log or Log()
    progress = progress or (lambda *a: None)
    forget_pages(out_path)                               # drop what an earlier check of this file read
    doc = fitz.open(out_path)
    inv = {v: k for k, v in info["PM"].items()}          # page index -> "S|131", "P|B0-1", ...
    xref2page = {doc[i].xref: i for i in range(doc.page_count)}
    problems, notes = [], []
    n_links, small = 0, 0
    found = {}
    for i in range(doc.page_count):
        p = doc[i]
        for l in p.get_links():
            n_links += 1
            r, ob = _link_rect(doc, p, l["xref"])
            m = re.search(r"/Dest\s*\[\s*(\d+)\s+0\s+R\s*/Fit\s*\]", ob)
            if not m or "/A" in ob or "XYZ" in ob or "/NM" in ob:
                problems.append(f"Page {i + 1}: a link isn't a plain page link: {ob[:90]}")
                continue
            tp = xref2page.get(int(m.group(1)))
            if tp is None:
                problems.append(f"Page {i + 1}: a link points outside the document")
                continue
            if min(r.width, r.height) < 23.99:
                small += 1
            found.setdefault(i, []).append((r, tp))
    wcache = {}

    def _words(i):
        if i not in wcache:
            wcache[i] = page_words(doc[i])
        return wcache[i]

    def _scan_reads(i, r, pid):
        """On a scan (no text layer), whether what's under r can be read as
        pid: a word there with a first letter or look-alike put back ("0-1"
        for B0-1), or the bubble there read every way bubbles are read."""
        p = doc[i]
        if has_text(p):
            return False
        if any(fitz.Rect(w[:4]).intersects(r) and pid in scan.readings(w[4], {pid}) for w in _words(i)):
            return True
        c = (r.tl + r.br) * 0.5
        return any(undisp(p, fitz.Rect(b["rect"])).contains(c) and scan.can_read_as(p, b, pid)
                   for b in scan.bubbles_on(p))

    # every planned link is there and goes to the planned page
    for e in info["links"]:
        i, r, t = e["page"], fitz.Rect(e["r"]), e["target"]
        ok = any(abs(fr.x0 - r.x0) < 0.6 and abs(fr.y0 - r.y0) < 0.6 and abs(fr.x1 - r.x1) < 0.6 and abs(fr.y1 - r.y1) < 0.6
                 and tp == t for fr, tp in found.get(i, []))
        if not ok:
            problems.append(f"Page {i + 1}: link for '{e['what']}' missing or going to the wrong page")
        # a link to a standard plan from a callout must sit on that plan's number
        src, tgt = inv[i], inv[t]
        if tgt.startswith("P|") and not e["what"].startswith(("Back to", "List row", "detail", "title of", "plan title", "Index")):
            pid = tgt[2:]
            words = " ".join(w[4] for w in _words(i) if fitz.Rect(w[:4]).intersects(r))
            if not _has_id(words, pid) and not _scan_reads(i, r, pid):
                problems.append(f"Page {i + 1} ({src}): link to {pid} doesn't sit on the text '{pid}'")
    if small:
        notes.append(f"{small} of {n_links} tap areas are under 24 pt in one direction because neighbouring "
                     "links are closer than that (rows on the Standard Plans List and the index, IDs listed close together)")
    # highlights: what's under each one
    items = [(int(k), h) for k, hs in info["highlights"].items() for h in hs]
    for n, (i, h) in enumerate(items):
        progress("Checking highlights", n, len(items))
        p = doc[i]
        r = fitz.Rect(h["r"])
        what = h["what"]
        if what.startswith("List row "):
            continue                       # the List is scanned: see the check sheet
        if h["kind"] == "circle":
            pid = what.split(" / ")[0]
            words = " ".join(w[4] for w in _words(i) if r.contains(fitz.Rect(w[:4]).tl + (fitz.Rect(w[:4]).br - fitz.Rect(w[:4]).tl) * 0.5))
            if not _has_id(words, pid) and not _scan_reads(i, r, pid):
                problems.append(f"Page {i + 1}: bubble highlight for {pid} doesn't contain {pid}")
        elif not what.startswith(("detail", "title of", "plan title")):
            pid = what.split(" / ")[0]
            words = " ".join(w[4] for w in _words(i) if fitz.Rect(w[:4]).intersects(r))
            if not _has_id(words, pid) and not _scan_reads(i, r, pid):
                problems.append(f"Page {i + 1}: highlight for {pid} isn't on the text '{pid}'")
    if info.get("baked", True):
        annots = sum(1 for pg in doc for a in pg.annots())
        if annots:
            problems.append(f"{annots} highlight annotations were not flattened into the pages")
    else:
        problems += _markup_problems(doc, info)
    cat = doc.xref_object(doc.pdf_catalog(), compressed=True)
    if "/Dests" in cat or "/Names" in cat:
        problems.append("The PDF still has named destinations")
    doc.close()
    forget_pages(out_path)
    log(f"Checked {n_links} links and {len(items)} highlights: "
        f"{len(problems)} problem(s), {len(notes)} note(s).")
    return dict(problems=problems, notes=notes, n_links=n_links, n_highlights=len(items))


def _markup_problems(doc, info):
    """Highlights left as markups: each page has one markup (a rectangle or
    circle) where each highlight was placed, and nothing else, and its links
    come after the markups so a tap follows the link."""
    problems = []
    want = {int(k): hs for k, hs in info["highlights"].items()}
    for i in range(doc.page_count):
        p = doc[i]
        kinds, rects = [], []
        for xr in _annot_xrefs(doc, p):
            sub = doc.xref_get_key(xr, "Subtype")[1].lstrip("/")
            kinds.append(sub)
            if sub != "Link":
                rects.append(_link_rect(doc, p, xr)[0])
        marks = [k for k in kinds if k != "Link"]
        hs = want.get(i, [])
        if any(k not in ("Square", "Circle") for k in marks):
            problems.append(f"Page {i + 1}: unexpected markups: {sorted(set(marks) - {'Square', 'Circle'})}")
        if len(marks) != len(hs):
            problems.append(f"Page {i + 1}: {len(marks)} highlight markups for {len(hs)} highlights")
        for h in hs:
            r = fitz.Rect(h["r"])
            # (a markup's box comes out 1 pt bigger all round than the highlight it draws)
            if not any(max(abs(q.x0 - r.x0), abs(q.y0 - r.y0), abs(q.x1 - r.x1), abs(q.y1 - r.y1)) <= 1.5 for q in rects):
                problems.append(f"Page {i + 1}: no highlight markup where the one for {h['what']} goes")
        if "Link" in kinds and marks and kinds.index("Link") < max(j for j, k in enumerate(kinds) if k != "Link"):
            problems.append(f"Page {i + 1}: a highlight markup is on top of a link, so a tap could pick the "
                            "markup instead of following the link")
    return problems


def _annot_xrefs(doc, page):
    t, val = doc.xref_get_key(page.xref, "Annots")
    if t == "xref":
        val = doc.xref_object(int(val.split()[0]), compressed=True)
    elif t != "array":
        return []
    return [int(x) for x in re.findall(r"(\d+)\s+0\s+R", val)]


class _Grid:
    """Close-ups laid out in rows on landscape pages, each with a caption."""
    PW, PH, M, GAP = 792, 612, 28, 10

    def __init__(self, doc):
        self.doc = doc
        self.page = None
        self.W0 = (self.PW - 2 * self.M - 4 * self.GAP) / 5        # up to five per row

    def _new_page(self):
        self.page = self.doc.new_page(width=self.PW, height=self.PH)
        self.x, self.y, self.rowh = self.M, self.M, 0

    def section(self, title, note=""):
        self._new_page()
        self.page.insert_text((self.M, self.y + 10), title, fontsize=11, fontname="hebo")
        self.y += 16
        if note:
            self.page.insert_text((self.M, self.y + 8), note, fontsize=7.5, fontname="helv", color=(0.3, 0.3, 0.3))
            self.y += 14
        self.y += 4

    def _wrap(self, text, width, fsz):
        words, lines, cur = text.split(), [], ""
        for w in words:
            t = (cur + " " + w).strip()
            if fitz.get_text_length(t, "helv", fsz) <= width or not cur:
                cur = t
            else:
                lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        return lines

    def add(self, src, clip, caption, mark=None, oval=False, hmax=118, wide=False, xmark=False):
        """Put a close-up of `clip` (displayed coords of page `src`) on the sheet.
        `mark`: displayed rect to outline in red.  `xmark`: a red X in the
        top right corner (the thing shown is not in the PDF)."""
        wmax = 2 * self.W0 + self.GAP if wide else self.W0
        s = min(wmax / max(clip.width, 1), hmax / max(clip.height, 1), 3.0)
        w, hh = clip.width * s, clip.height * s
        z = min(4.0, max(1.5, 2 * s))
        pix = src.get_pixmap(clip=clip, matrix=fitz.Matrix(z, z))
        capw = max(w, 150)
        fsz = 6.5
        lines = self._wrap(caption, capw, fsz)
        if len(lines) > 2:
            fsz = 5.5
            lines = self._wrap(caption, capw, fsz)[:3]
        caph = len(lines) * (fsz + 1.5) + 3
        if self.page is None:
            self._new_page()
        if self.x + max(w, capw) > self.PW - self.M and self.x > self.M:
            self.x, self.y, self.rowh = self.M, self.y + self.rowh + 12, 0
        if self.y + caph + hh > self.PH - self.M:
            self._new_page()
        x, y = self.x, self.y
        for k, ln in enumerate(lines):
            self.page.insert_text((x, y + (k + 1) * (fsz + 1.5)), ln, fontsize=fsz, fontname="helv", color=(0.7, 0, 0))
        box = fitz.Rect(x, y + caph, x + w, y + caph + hh)
        self.page.insert_image(box, pixmap=pix)
        self.page.draw_rect(box, color=(0.6, 0.6, 0.6), width=0.4)
        if mark is not None:
            m = fitz.Rect(x + (mark.x0 - clip.x0) * s, y + caph + (mark.y0 - clip.y0) * s,
                          x + (mark.x1 - clip.x0) * s, y + caph + (mark.y1 - clip.y0) * s) + (-2, -2, 2, 2)
            if oval:
                self.page.draw_oval(m, color=(0.85, 0, 0), width=1.2)
            else:
                self.page.draw_rect(m, color=(0.85, 0, 0), width=1.2)
        if xmark:
            q = fitz.Rect(box.x1 - 15, box.y0 + 2, box.x1 - 2, box.y0 + 15)
            self.page.draw_rect(q, color=None, fill=(1, 1, 1))
            self.page.draw_line(q.tl + (2, 2), q.br - (2, 2), color=(0.85, 0, 0), width=1.8)
            self.page.draw_line(fitz.Point(q.x1 - 2, q.y0 + 2), fitz.Point(q.x0 + 2, q.y1 - 2), color=(0.85, 0, 0), width=1.8)
        self.x += max(w, capw) + self.GAP
        self.rowh = max(self.rowh, caph + hh)


def check_sheet(out_path, info, sheet_path, header_lines=(), extra=(), progress=None):
    """A PDF for spot-checking: the summary, then a close-up of every callout
    that was left out or not counted (outlined in red), then of every highlight."""
    progress = progress or (lambda *a: None)
    doc = fitz.open(out_path)
    inv = {v: k for k, v in info["PM"].items()}
    sheet = fitz.open()
    write_text_pages(sheet, header_lines)
    grid = _Grid(sheet)
    items = [(int(k), h) for k, hs in sorted(info["highlights"].items(), key=lambda kv: int(kv[0])) for h in hs]
    total = len(items) + len(extra)
    n = 0
    if extra:
        grid.section("LEFT OUT AND NOT COUNTED",
                     "Every callout the program found but didn't use, outlined in red, with the reason. A red X in "
                     "the corner means it's not in the PDF. Crossed-out ones show the whole crossed-out area.")
        for it in extra:
            progress("Making the check sheet", n, total)
            n += 1
            p = doc[it["page"]]
            ur = fitz.Rect(it["rect"])
            if it["kind"] == "text" and it.get("raw") and it.get("line_rect"):
                # the text layer of CAD sheets can sit a character off the letters
                ur, _how = snap_token(p, it["raw"], ur, it["line"], fitz.Rect(it["line_rect"]))
            r = ur * p.rotation_matrix
            if it.get("region"):
                clip = (fitz.Rect(it["region"]) | r) + (-15, -15, 15, 15)
                hmax, wide = 250, True
            else:
                pad = max(30, 0.8 * max(r.width, r.height))
                clip = r + (-pad, -pad * 0.7, pad, pad * 0.7)
                hmax, wide = 118, False
            clip &= p.rect
            grid.add(p, clip, f"{it['section']}: {it['label']} (PDF p{it['page'] + 1})", mark=r,
                     oval=(it["kind"] == "bubble"), hmax=hmax, wide=wide, xmark=True)
    grid.section("HIGHLIGHTS", "Every highlight in the PDF, in page order.")
    for i, h in items:
        progress("Making the check sheet", n, total)
        n += 1
        p = doc[i]
        r = fitz.Rect(h["r"]) * p.rotation_matrix
        if h["what"].startswith("List row"):
            clip = (r + (-8, -3, 8, 3)) & p.rect
        else:
            pad = max(20, 0.5 * max(r.width, r.height)) if r.width < 200 else 10
            clip = (r + (-pad, -pad / (2 if r.width > 200 else 1), pad, pad / (2 if r.width > 200 else 1))) & p.rect
        key = (inv[i].replace("S|", "Sheet ").replace("L|", "SP page ").replace("P|", "")
               .replace("C|sp", "Special provisions, first page").replace("C|book", "Standard Plans book, first page"))
        col = {"Y": "yellow", "B": "blue", "G": "green"}.get(h["color"], "blue")
        grid.add(p, clip, f"p{i + 1} {key}: {h['what']} ({col})", wide=r.width >= 200)
    sheet.save(sheet_path, garbage=3, deflate=True)
    sheet.close()
    doc.close()


def write_text_pages(doc, lines, fontsize=7.5, font="cour"):
    """Plain text on portrait pages, wrapped and paginated (monospaced so the
    review's columns line up)."""
    PW, PH, M = 612, 792, 36
    lh = fontsize * 1.28
    maxw = PW - 2 * M
    page, y = None, None
    for raw in lines:
        parts = [""] if not raw else []
        rest = raw
        while rest:
            cut = len(rest)
            while fitz.get_text_length(rest[:cut], font, fontsize) > maxw:
                sp = rest.rfind(" ", 0, cut - 1)
                cut = sp if sp > 10 else cut - 1
            parts.append(rest[:cut])
            rest = rest[cut:].lstrip()
            if rest:
                rest = "            " + rest
        for part in parts:
            if page is None or y + lh > PH - M:
                page = doc.new_page(width=PW, height=PH)
                y = M + fontsize
            page.insert_text((M, y), part, fontsize=fontsize, fontname=font)
            y += lh
