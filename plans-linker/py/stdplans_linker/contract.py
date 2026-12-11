"""Read the contract plans (sheets, addenda, Index of Plans) and the Standard
Plans List in the special provisions."""
import re
from collections import Counter, defaultdict

import numpy as np
import pymupdf as fitz

from .book import _corner_text_id, _ocr_candidates
from .util import (Log, disp, file_key, lines_of, load_cache, ocr_array,
                   ocr_pixmap, ocr_tsv_words, save_cache, undisp)

ADDENDUM_RE = re.compile(r"ADDENDUM\s+No\.?\s*(\d+)", re.I)


def _int_pairs(text):
    ls = [s.strip() for s in text.split("\n")]
    return [(int(a), int(b)) for a, b in zip(ls, ls[1:]) if a.isdigit() and b.isdigit()]


def long_x_regions(page, drawings=None, frac=0.05):
    """Areas crossed out with an X: pairs of long diagonal lines of opposite slope.

    Returned as displayed rects.  Works for lines drawn in the page and for
    Line/Ink annotations (as used by addendum overlays).
    """
    W, H = page.rect.width, page.rect.height
    rm = page.rotation_matrix
    ma, mb, mc, md, me, mf = rm.a, rm.b, rm.c, rm.d, rm.e, rm.f
    mx, my = frac * W, frac * H
    segs = []
    for d in (drawings if drawings is not None else page.get_drawings()):
        for it in d["items"]:
            if it[0] == "l":
                p, q = it[1], it[2]
                ax, ay = ma * p.x + mc * p.y + me, mb * p.x + md * p.y + mf
                bx, by = ma * q.x + mc * q.y + me, mb * q.x + md * q.y + mf
                if abs(ax - bx) > mx and abs(ay - by) > my:
                    segs.append((fitz.Point(ax, ay), fitz.Point(bx, by)))
    for an in page.annots() or []:
        if an.type[1] in ("Line", "Ink", "PolyLine"):
            r = disp(page, an.rect)
            if r.width > 0.4 * W and r.height > 0.4 * H:
                verts = an.vertices or []
                pts = [fitz.Point(v) * rm for v in verts] if verts else [r.tl, r.br]
                for p, q in zip(pts, pts[1:]):
                    if abs(p.x - q.x) > frac * W and abs(p.y - q.y) > frac * H:
                        segs.append((p, q))
    regions = []
    for i, (a1, b1) in enumerate(segs):
        s1 = (b1.y - a1.y) * (b1.x - a1.x)
        r1 = fitz.Rect(a1, a1) | b1
        for a2, b2 in segs[i + 1:]:
            s2 = (b2.y - a2.y) * (b2.x - a2.x)
            if s1 * s2 >= 0:
                continue                                    # same slope direction
            r2 = fitz.Rect(a2, a2) | b2
            inter = r1 & r2
            if inter.is_empty:
                continue
            if inter.get_area() > 0.6 * min(r1.get_area(), r2.get_area()):
                regions.append(r1 | r2)
    out = []
    for r in regions:
        if not any(abs(r.x0 - o.x0) < 2 and abs(r.y0 - o.y0) < 2 for o in out):
            out.append(r)
    return out


def page_crossed_out(page):
    """True when the whole sheet is struck through with an X (superseded)."""
    W, H = page.rect.width, page.rect.height
    for r in long_x_regions(page, drawings=[]):          # annotations only: cheap
        if r.width > 0.6 * W and r.height > 0.6 * H:
            return True
    return False


class ContractPlans:
    """The contract plan set: sheet numbers, superseded sheets, Index of Plans."""

    def __init__(self, path, log=None, structure_range=None, use_cache=True):
        self.path = path
        self.use_cache = use_cache
        self.log = log or Log()
        self.doc = fitz.open(path)
        self.notes = []
        self.sheet_of_page = {}
        self.page_of_sheet = {}
        self.crossed = set()
        self.addendum = {}
        self.index_rows = []
        self.structure_sheets = []
        self.rsp_sheets = []
        self.bridges = []
        self.total = None
        self._read_sheets()
        self._read_index()
        if structure_range:
            a, b = structure_range
            self.structure_sheets = [s for s in range(a, b + 1)]
            self.notes.append(f"Structure sheets set by hand: {a}-{b}")
        missing = [s for s in self.structure_sheets if s not in self.page_of_sheet]
        if missing:
            self.notes.append(f"Structure sheets listed in the Index but not found in the plans: {missing}")
        self.structure_sheets = [s for s in self.structure_sheets if s in self.page_of_sheet]
        self.rsp_sheets = [s for s in self.rsp_sheets if s in self.page_of_sheet]

    # -------------------------------------------------------------- sheets
    @staticmethod
    def _header_numbers(page):
        """(sheet, total) from the box at the top right of a plan sheet, found
        by its TOTAL SHEETS label; the sheet number sits just left of the
        total on the same row.  Returns (sheet, total, sheet rect, total rect),
        rects displayed; Nones when the label isn't there."""
        W, H = page.rect.width, page.rect.height
        region = fitz.Rect(0.55 * W, 0, W, 0.20 * H)
        ws = []
        for w in page.get_text("words", clip=undisp(page, region)):
            d = disp(page, fitz.Rect(w[:4]))
            if d.x0 > region.x0 and d.y1 < region.y1:
                ws.append((d, w[4]))
        labels = [d for d, t in ws if t.upper() == "SHEETS"]
        for lab in labels:
            h = lab.height
            cx = (lab.x0 + lab.x1) / 2
            vals = [(d, t) for d, t in ws if t.isdigit() and lab.y1 - 1 < d.y0 < lab.y1 + 4 * h
                    and abs((d.x0 + d.x1) / 2 - cx) < 0.75 * lab.width]
            if not vals:
                continue
            td, tt = min(vals, key=lambda v: abs((v[0].x0 + v[0].x1) / 2 - cx) + 0.5 * (v[0].y0 - lab.y1))
            cy = (td.y0 + td.y1) / 2
            left = [(d, t) for d, t in ws if t.isdigit() and abs((d.y0 + d.y1) / 2 - cy) < 0.5 * td.height
                    and d.x1 < td.x0 + 1 and td.x0 - d.x1 < 6 * td.height]
            if not left:
                return None, int(tt), None, td
            sd, st = max(left, key=lambda v: v[0].x1)
            return int(st), int(tt), sd, td
        return None, None, None, None

    CACHE_FORMAT = 2      # bump when the cached readings change shape or meaning

    def _read_sheets(self):
        key = file_key(self.path)
        c = load_cache("contract", key) if self.use_cache else None
        if c and c.get("format") == self.CACHE_FORMAT:
            self.total = c["total"]
            self.sheet_of_page = {int(k): v for k, v in c["sheet_of_page"].items()}
            self.sheet_how = {int(k): v for k, v in c["sheet_how"].items()}
            self.crossed = set(c["crossed"])
            self.addendum = {int(k): v for k, v in c["addendum"].items()}
            self.notes = list(c["notes"])
            cached = True
        else:
            self._read_sheets_fresh()
            save_cache("contract", key, dict(format=self.CACHE_FORMAT, total=self.total,
                                             sheet_of_page=self.sheet_of_page, sheet_how=self.sheet_how,
                                             crossed=sorted(self.crossed), addendum=self.addendum, notes=self.notes))
            cached = False
        self._choose_versions()
        if cached:
            self.log(f"Contract plans loaded from cache ({len(self.page_of_sheet)} sheets of {self.total}).")
        else:
            self.log(f"Contract plans: {self.doc.page_count} pages, {len(self.page_of_sheet)} sheets (of {self.total}).")

    def _choose_versions(self):
        """Where a sheet number appears on more than one page (addenda), use
        the page stamped with the highest ADDENDUM No.  If no copy is stamped
        (or two tie), use the last copy in the PDF.  An X across the page is
        not used to decide; it only raises a warning if it disagrees."""
        by_sheet = defaultdict(list)
        for pg, sh in self.sheet_of_page.items():
            by_sheet[sh].append(pg)
        self.page_of_sheet = {}
        for sh, pgs in sorted(by_sheet.items()):
            pick = max(pgs, key=lambda p: (self.addendum.get(p, 0), p))
            self.page_of_sheet[sh] = pick
            if len(pgs) > 1:
                dropped = sorted(p for p in pgs if p != pick)
                if self.addendum.get(pick):
                    how = f"stamped ADDENDUM No. {self.addendum[pick]}, the highest"
                else:
                    how = "no copy has an addendum stamp, so the last copy in the PDF"
                self.notes.append(f"Sheet {sh}: using PDF page {pick} ({how}); left out page(s) {dropped}")
                if pick in self.crossed:
                    self.notes.append(f"Sheet {sh}: CHECK PDF page {pick}. It has the highest addendum stamp, "
                                      "but it looks crossed out with an X.")
        missing = [s for s in range(1, self.total + 1) if s not in self.page_of_sheet]
        if missing:
            self.notes.append(f"Sheets not found in the plans: {missing}")

    def _read_sheets_fresh(self):
        doc = self.doc
        texts = [p.get_text() for p in doc]
        heads = [self._header_numbers(p) for p in doc]
        totals = Counter(h[1] for h in heads if h[1])
        if totals:
            self.total = totals.most_common(1)[0][0]
        else:
            # No labelled sheet box: the total is the number that pairs with
            # the most different sheet numbers ("n" line followed by "m" line).
            partners = defaultdict(set)
            for t in texts:
                for n, m in _int_pairs(t):
                    if 1 <= n <= m:
                        partners[m].add(n)
            self.total = max(partners, key=lambda m: len(partners[m])) if partners else None
        if not self.total:
            raise RuntimeError("Could not find the sheet numbers in the contract plans.")
        self.sheet_how = {}
        # Where the sheet number and total are printed, learned from the
        # sheets that have text (as fractions of the page), for OCR of scans.
        cells = []
        for (hs, ht, sd, td), page in zip(heads, doc):
            if hs and ht == self.total:
                W, H = page.rect.width, page.rect.height
                cells.append(((sd.x0 / W, sd.y0 / H, sd.x1 / W, sd.y1 / H), (td.x0 / W, td.y0 / H, td.x1 / W, td.y1 / H)))
        self._cells = None
        if len(cells) >= 3:
            med = lambda vals: sorted(vals)[len(vals) // 2]
            self._cells = tuple(tuple(med([c[k][j] for c in cells]) for j in range(4)) for k in range(2))
        for i, (page, t, (hs, ht, _sd, _td)) in enumerate(zip(doc, texts, heads)):
            pg = i + 1
            if hs and ht == self.total and hs <= self.total:
                self.sheet_of_page[pg], self.sheet_how[pg] = hs, "label"
            else:
                ns = [n for n, m in _int_pairs(t) if m == self.total and 1 <= n <= self.total]
                if ns:
                    self.sheet_of_page[pg], self.sheet_how[pg] = max(ns), "pair"
                elif len(t.strip()) < 50:                  # scanned sheet: OCR its sheet box
                    n = self._ocr_sheet_number(page)
                    if n:
                        self.sheet_of_page[pg], self.sheet_how[pg] = n, "ocr"
            if page_crossed_out(page):
                self.crossed.add(pg)
            adds = [int(x) for x in ADDENDUM_RE.findall(t)]
            if adds:
                self.addendum[pg] = max(adds)
        self._check_sequence()
        unread = [pg for pg in range(1, doc.page_count + 1) if pg not in self.sheet_of_page]
        if unread:
            self.notes.append(f"No sheet number found on PDF page(s) {unread}")

    def _ocr_sheet_number(self, page):
        """Sheet number of a scanned sheet, read from the place where the other
        sheets print it.  The total must read right too, or it's rejected."""
        if not self._cells:
            return None
        W, H = page.rect.width, page.rect.height
        sc, tc = self._cells
        area = fitz.Rect(min(sc[0], tc[0]) * W - 24, min(sc[1], tc[1]) * H - 14,
                         max(sc[2], tc[2]) * W + 24, max(sc[3], tc[3]) * H + 14) & page.rect
        dpi = 400
        z = dpi / 72
        pix = page.get_pixmap(clip=area, dpi=dpi, colorspace=fitz.csGRAY)   # one render per page
        img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.h, pix.w)

        def cell(frac, pad_x, pad_y):
            r = fitz.Rect(frac[0] * W - pad_x, frac[1] * H - pad_y, frac[2] * W + pad_x, frac[3] * H + pad_y) & area
            a = img[int((r.y0 - area.y0) * z):int((r.y1 - area.y0) * z),
                    int((r.x0 - area.x0) * z):int((r.x1 - area.x0) * z)].copy()
            if a.size == 0:
                return None
            dark = a < 150
            a[:, dark.mean(axis=0) > 0.55] = 255             # vertical table lines
            a[dark.mean(axis=1) > 0.55, :] = 255             # horizontal table lines
            d = re.sub(r"\D", "", ocr_array(np.pad(a, 20, constant_values=255), psm=7, whitelist="0123456789"))
            return int(d) if d else None

        if cell(tc, 10, 5) == self.total:
            n = cell(sc, 10, 5)
        elif cell(tc, 18, 10) == self.total:          # the scan may sit a little off
            n = cell(sc, 6, 10)
        else:
            return None
        return n if n and 1 <= n <= self.total else None

    def _check_sequence(self):
        """Sheets run in page order.  A reading that is less sure (not from the
        labelled box) and breaks the order is dropped; then runs of unread
        pages that fit exactly between two read sheets are filled in."""
        pages = sorted(self.sheet_of_page)
        vals = [self.sheet_of_page[p] for p in pages]
        drop = []
        for k, pg in enumerate(pages):
            if self.sheet_how.get(pg) == "label":
                continue
            prev, nxt = vals[max(0, k - 3):k], vals[k + 1:k + 4]
            if len(prev) >= 2 and len(nxt) >= 2:
                pm, nm = sorted(prev)[len(prev) // 2], sorted(nxt)[len(nxt) // 2]
                if pm <= nm and not (pm - 1 <= vals[k] <= nm + 1):
                    drop.append(pg)
                    self.notes.append(f"PDF page {pg}: read sheet {vals[k]}, out of order (between {pm} and {nm}); ignored")
        for pg in drop:
            del self.sheet_of_page[pg]
            self.sheet_how.pop(pg, None)
        pages = sorted(self.sheet_of_page)
        for a, b in zip(pages, pages[1:]):
            gap_pages = list(range(a + 1, b))
            sa, sb = self.sheet_of_page[a], self.sheet_of_page[b]
            if gap_pages and len(gap_pages) == sb - sa - 1:
                for j, pg in enumerate(gap_pages):
                    self.sheet_of_page[pg], self.sheet_how[pg] = sa + 1 + j, "fill"
                    self.notes.append(f"PDF page {pg}: sheet number not readable; taken as sheet {sa + 1 + j} from its place in the set")

    def title_page(self):
        return self.page_of_sheet.get(1)

    # --------------------------------------------------------------- index
    def _read_index(self):
        tp = self.title_page()
        if not tp:
            self.notes.append("Title sheet (sheet 1) not found.")
            return
        page = self.doc[tp - 1]
        L = lines_of(page)
        heads = [l for l in L if "INDEX OF PLANS" in l["t"].upper()]
        if not heads:
            self.notes.append("Index of Plans not found on the title sheet.")
            return
        h = heads[0]["d"]
        col = [l for l in L if l["d"].y0 > h.y1 - 1 and h.x0 - 150 < l["d"].x0 < h.x0 + 450]
        col.sort(key=lambda l: (l["d"].y0, l["d"].x0))
        rows = []
        for l in col:                                   # group lines into table rows
            if rows and abs(rows[-1][0]["d"].y0 - l["d"].y0) < 4:
                rows[-1].append(l)
            else:
                rows.append([l])
        num_x = None
        section = None
        for r in rows:
            r.sort(key=lambda l: l["d"].x0)
            text = re.sub(r"\s+", " ", " ".join(l["t"] for l in r)).strip()
            m = re.match(r"^(\d+)\s*(?:-\s*(\d+))?\s+(.*)$", text)
            if m:
                num_x = num_x or r[0]["d"].x0
                a, b = int(m.group(1)), int(m.group(2) or m.group(1))
                desc = m.group(3)
                self.index_rows.append((a, b, desc, section))
                if section == "STRUCTURE" or "STRUCTURE PLANS" in desc.upper():
                    self.structure_sheets += list(range(a, b + 1))
                    self.bridges.append(desc.strip())
                if "REVISED STANDARD PLANS" in desc.upper():
                    self.rsp_sheets += list(range(a, b + 1))
            elif num_x is None or abs(r[0]["d"].x0 - num_x) < 15:
                section = "STRUCTURE" if text.upper().strip() == "STRUCTURE PLANS" else None
        if self.structure_sheets:
            self.log(f"  Index of Plans: structure sheets {self.structure_sheets[0]}-{self.structure_sheets[-1]}"
                     + (f", revised standard plans {self.rsp_sheets[0]}-{self.rsp_sheets[-1]}" if self.rsp_sheets else ""))
        else:
            self.notes.append("The Index of Plans has no STRUCTURE PLANS range; enter it by hand.")

    # ----------------------------------------------------------- RSP pages
    def rsp_pages(self):
        """Revised Standard Plans in the contract plans: {plan id: PDF page}."""
        out = {}
        if getattr(self, "_rsp_cache", None) is not None:
            return self._rsp_cache
        for sh in self.rsp_sheets:
            pg = self.page_of_sheet[sh]
            page = self.doc[pg - 1]
            pid, _ = _corner_text_id(page)
            if not pid:                                    # scanned RSP sheet
                W, H = page.rect.width, page.rect.height
                clip = fitz.Rect(0.55 * W, 0.93 * H, 0.995 * W, 0.998 * H)
                txt = ocr_pixmap(page.get_pixmap(clip=clip, dpi=300, colorspace=fitz.csGRAY), psm=6)
                m = re.search(r"RSP\s*([A-Z]{1,2}-?[0-9OIl][A-Z0-9-]*)", txt.upper())
                if m:
                    cands = _ocr_candidates(m.group(1))
                    pid = cands[0] if cands else None
            if pid:
                out.setdefault(pid, pg)
            else:
                self.notes.append(f"Sheet {sh} (Revised Standard Plans): plan number not readable")
        self._rsp_cache = out
        return out

    def sheet_title(self, sheet):
        """Title of a structure sheet, read from its title block."""
        page = self.doc[self.page_of_sheet[sheet] - 1]
        W, H = page.rect.width, page.rect.height
        corner = fitz.Rect(0.55 * W, 0.80 * H, W, H)
        L = [l for l in lines_of(page, clip=corner, ocr=False) if l["d"].x0 > 0.55 * W and l["d"].y0 > 0.80 * H]
        anchors = []
        for b in self.bridges:
            key = re.sub(r"\W+", "", b.upper())[:18]
            anchors += [l for l in L if key and key in re.sub(r"\W+", "", l["t"].upper())]
        if anchors:
            a = max(anchors, key=lambda l: l["d"].y0)
            c = [l for l in L if a["d"].y1 - 1 < l["d"].y0 < a["d"].y1 + 40
                 and abs((l["d"].x0 + l["d"].x1) / 2 - (a["d"].x0 + a["d"].x1) / 2) < 200
                 and l["sz"] >= a["sz"] * 0.8]
            c.sort(key=lambda l: l["d"].y0)
            if c:
                return " ".join(l["t"] for l in c[:2])
        return None


class StandardPlansList:
    """The Standard Plans List pages in the special provisions (often scanned)."""
    missing = False

    HEAD = re.compile(r"(?<!CANCELED )(?<!CANCELLED )STANDARD\s+PLANS\s+LIST", re.I)
    CANCEL = re.compile(r"CANCEL+ED\s+STANDARD\s+PLANS\s+LIST", re.I)

    def __init__(self, path, valid_ids, log=None, max_scan=80, use_cache=True):
        self.path = path
        self.log = log or Log()
        self.doc = fitz.open(path)
        self.valid = set(valid_ids)
        self.pages = []
        self.rows = []          # dict(id, page, rect, rsp, raw), in List order
        self.unmatched = []
        self.notes = []
        # OCR results are kept between runs (the slow part on scanned pages).
        self._key = file_key(path)
        self._ocr = (load_cache("splist-ocr", self._key) or {}) if use_cache else {}
        self._ocr_dirty = False
        self._find(max_scan)
        if self._ocr_dirty:
            save_cache("splist-ocr", self._key, self._ocr)

    def _page_text(self, page):
        t = page.get_text()
        if len(t.strip()) > 200:
            return t
        k = f"text-{page.number}"
        if k not in self._ocr:
            self._ocr[k] = ocr_pixmap(page.get_pixmap(dpi=150, colorspace=fitz.csGRAY), psm=3)
            self._ocr_dirty = True
        return self._ocr[k]

    def _words(self, page, dpi):
        k = f"words-{page.number}-{dpi}"
        if k not in self._ocr:
            self._ocr[k] = ocr_tsv_words(page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY), psm=4)
            self._ocr_dirty = True
        return [tuple(w) for w in self._ocr[k]]

    def _find(self, max_scan):
        start = None
        for i in range(min(self.doc.page_count, max_scan)):
            t = self._page_text(self.doc[i])
            if self.HEAD.search(t):
                start = i
                break
        if start is None:
            raise RuntimeError("Could not find the STANDARD PLANS LIST in the special provisions.")
        for i in range(start, self.doc.page_count):
            rows, stop = self._rows_on_page(i)
            if len(rows) < 3 and i > start:
                break
            self.pages.append(i + 1)
            self.rows += rows
            if stop:
                break
        self.log(f"Standard Plans List: SP pages {self.pages}, {len(self.rows)} plans listed.")

    def _rows_on_page(self, i):
        page = self.doc[i]
        W = page.rect.width
        dpi = 300
        s = 72 / dpi
        words = self._words(page, dpi)
        # Canceled list on this page: rows below its heading don't count.
        stop_y = None
        line_words = defaultdict(list)
        for (x, y, w, h, t) in words:
            line_words[round((y + h / 2) / 12)].append((x, y, w, h, t))
        joined = []
        for k in sorted(line_words):
            ws = sorted(line_words[k])
            joined.append((ws, " ".join(w[4] for w in ws)))
        for ws, txt in joined:
            if self.CANCEL.search(txt):
                stop_y = min(w[1] for w in ws) * s
        rows = []
        for ws, txt in joined:
            first = ws[0]
            if first[0] * s > 0.35 * W:
                continue
            toks = [w for w in ws[:3]]
            rsp = toks[0][4].upper().strip("(") == "RSP"
            cand_w = toks[1] if rsp and len(toks) > 1 else toks[0]
            raw = cand_w[4].strip("()[]{}.,;:|")
            pid = self._match(raw)
            y0 = min(w[1] for w in ws) * s
            if stop_y is not None and y0 > stop_y:
                continue
            if pid:
                x0 = (toks[0][0]) * s
                rect = fitz.Rect(x0, cand_w[1] * s, (cand_w[0] + cand_w[2]) * s, (cand_w[1] + cand_w[3]) * s)
                rows.append(dict(id=pid, page=i + 1, idrect=list(rect), rsp=rsp, raw=raw))
            elif re.match(r"^[A-Z0-9]{1,3}[-\dA-Z]{1,6}$", raw) and any(ch.isdigit() for ch in raw):
                self.unmatched.append((i + 1, raw))
        self._row_rects(page, rows)
        return rows, stop_y is not None

    def _match(self, raw):
        t = raw.upper().replace("O-", "0-")
        cands = _ocr_candidates(t)
        for c in cands:
            if c in self.valid:
                return c
        # extra OCR slips seen on scanned lists ("TSE" for T3E)
        swaps = {"S": "3", "E": "F", "C": "G", "D": "0", "Q": "0", "T": "7"}
        for k, v in swaps.items():
            if k in t[1:]:
                for c in _ocr_candidates(t[0] + t[1:].replace(k, v)):
                    if c in self.valid:
                        return c
        return None

    def _row_rects(self, page, rows):
        """Each row's highlight area: the ID down to the next row, trimmed to ink."""
        if not rows:
            return
        W = page.rect.width
        dpi = 200
        s = 72 / dpi
        pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
        ink = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.h, pix.w) < 140
        rows.sort(key=lambda r: r["idrect"][1])
        gaps = [b["idrect"][1] - a["idrect"][1] for a, b in zip(rows, rows[1:])]
        pitch = float(np.median(gaps)) if gaps else 20.0
        for k, r in enumerate(rows):
            y0 = r["idrect"][1] - 1.5
            y1 = (rows[k + 1]["idrect"][1] - 2.5) if k + 1 < len(rows) else r["idrect"][1] + 1.6 * pitch
            x0 = r["idrect"][0] - 3
            sub = ink[int(y0 / s):int(y1 / s), int(x0 / s):int(0.965 * W / s)]
            ys, xs = np.nonzero(sub)
            if len(xs):
                r["rect"] = [x0 + xs.min() * s, y0 + ys.min() * s, x0 + (xs.max() + 1) * s, y0 + (ys.max() + 1) * s]
            else:
                r["rect"] = list(fitz.Rect(r["idrect"]))

    def order(self):
        return [r["id"] for r in self.rows]

    def row(self, pid):
        return next((r for r in self.rows if r["id"] == pid), None)


class NoStandardPlansList:
    """Stands in for the Standard Plans List when no special provisions were
    chosen: no pages and no rows, so every plan that's called out and has a
    page goes in."""
    missing = True

    def __init__(self):
        self.path = self.doc = None
        self.pages, self.rows, self.unmatched = [], [], []
        self.notes = ["No Special Provisions were chosen, so there's no Standard Plans List: the plans the sheets "
                      "call out go in, and the plans those call out. Plans further down the chain are listed as "
                      "left out, so you can tick any you want."]

    def order(self):
        return []

    def row(self, pid):
        return None
