"""Assemble the linked PDF: pages, highlights, links, "Back to:" boxes,
legend and bookmarks, made to work in Acrobat on a phone."""
import os
import re

import numpy as np
import pymupdf as fitz

from .callouts import find_label, snap_line, snap_token, title_for
from .plan import plan_title_lines
from .util import Log, lines_of, undisp

YEL = (1, 0.93, 0)
BLU = (0.35, 0.65, 1)
GRN = (0.45, 0.85, 0.45)        # List rows of plans the user added that nothing calls out
OPACITY = 0.45
MIN_TAP = 24.0          # smallest tap area, pt
FS, FONT, BOLD = 8, "helv", "hebo"
IX_W, IX_H, IX_M, IX_TOP, IX_LH = 612, 792, 40, 50, 14.0      # index pages: letter, margins, line height


def _union(rs):
    u = fitz.Rect(rs[0])
    for r in rs[1:]:
        u |= fitz.Rect(r)
    return u


def contract_number(*names_and_docs):
    """Caltrans contract number (e.g. 05-1H4404) from file names, else text."""
    pat = re.compile(r"(?<![0-9A-Z])(\d{2})-?([0-9][A-Z0-9][0-9A-Z]{4})(?![0-9A-Z])")
    for x in names_and_docs:
        if isinstance(x, str):
            m = pat.search(os.path.basename(x).upper())
            if m:
                return f"{m.group(1)}-{m.group(2)}"
    for x in names_and_docs:
        if x is not None and not isinstance(x, str):
            for i in range(min(3, x.page_count)):
                m = re.search(r"(?<![0-9A-Z])(\d{2}-[0-9][A-Z0-9][0-9A-Z]{4})(?![0-9A-Z])", x[i].get_text().upper())
                if m:
                    return m.group(1)
    return None


def _ink(page, zoom=1.0):
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csGRAY, annots=False)
    return np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.h, pix.w) < 200


def blank_spot(ink, w, h, candidates, pad=2.0):
    """First candidate top-left (displayed, pt) where a w x h box covers no ink."""
    H, W = ink.shape
    for x, y in candidates:
        x0, y0 = int(max(0, x - pad)), int(max(0, y - pad))
        x1, y1 = int(min(W, x + w + pad)), int(min(H, y + h + pad))
        if x1 - x0 < w or y1 - y0 < h:
            continue
        sub = ink[y0:y1, x0:x1]
        if sub.sum() <= max(3, 0.0005 * sub.size):     # allow a few specks on scans
            return x, y
    return None


def _annot_xrefs(doc, pno):
    t, val = doc.xref_get_key(doc.page_xref(pno), "Annots")
    if t == "xref":
        val = doc.xref_object(int(val.split()[0]), compressed=True)
    elif t != "array":
        return []
    return [int(x) for x in re.findall(r"(\d+)\s+0\s+R", val)]


def fix_link_objects(doc):
    """Rewrite every link annotation, straight from the PDF objects, to a
    plain [page /Fit] destination with no action and no name.  Returns the
    number of links."""
    n = 0
    for i in range(doc.page_count):
        for xr in _annot_xrefs(doc, i):
            if doc.xref_get_key(xr, "Subtype")[1] != "/Link":
                continue
            ob = doc.xref_object(xr, compressed=True)
            m = re.search(r"/D\s*\[\s*(\d+)\s+0\s+R", ob) or re.search(r"/Dest\s*\[\s*(\d+)\s+0\s+R", ob)
            if not m:
                continue
            ob = re.sub(r"/A\s*<<.*?>>", "", ob)
            ob = re.sub(r"/A\s*null", "", ob)
            ob = re.sub(r"/NM\s*\([^)]*\)", "", ob)
            ob = re.sub(r"/Dest\s*\[[^\]]*\]", "", ob)
            ob = ob.rstrip()[:-2] + f"/Dest[{m.group(1)} 0 R/Fit]>>"
            doc.update_object(xr, ob)
            n += 1
    return n


class Builder:
    def __init__(self, plan, log=None, progress=None, index=False, bake=True):
        self.plan = plan
        self.index = index      # an index of what's in the PDF on the first page(s), every line linked
        self.bake = bake        # highlights baked into the pages; else left as markups (under the links)
        self.cp, self.book, self.spl = plan.cp, plan.book, plan.spl
        self.log = log or Log()
        self.progress = progress or (lambda *a: None)
        self.warnings = []
        self.out = fitz.open()
        self.PM = {}            # key -> output page index
        self.H = {}             # out index -> [dict(kind, r (unrotated), color, m, what)]
        self.LK = {}            # out index -> [dict(r, t, box, what)]
        self.detail_report = []

    # ------------------------------------------------------------ pages --
    def _add(self, doc, pno, key):
        self.out.insert_pdf(doc, from_page=pno - 1, to_page=pno - 1, links=False, annots=False, widgets=False)
        self.PM[key] = self.out.page_count - 1

    def assemble(self):
        cp, plan = self.cp, self.plan
        if self.index:
            self.index_lines = self._index_lines()
            for k in range(self._index_pages(self.index_lines)):
                self.out.new_page(width=IX_W, height=IX_H)
                self.PM[("I", k)] = self.out.page_count - 1
        for sh in plan.sheets:
            self._add(cp.doc, cp.page_of_sheet[sh], ("S", sh))
        # The first page of the special provisions goes before its Standard
        # Plans List, and the first page of the book before the standard plans.
        if self.spl.doc is not None and 1 not in self.spl.pages:      # (no special provisions: none of it)
            self._add(self.spl.doc, 1, ("C", "sp"))
        for pg in self.spl.pages:
            self._add(self.spl.doc, pg, ("L", pg))
        if plan.plans and all(plan.source(pid) != ("book", 1) for pid in plan.plans):
            self._add(self.book.doc, 1, ("C", "book"))
        for pid in plan.plans:
            kind, pg = plan.source(pid)
            sh = cp.sheet_of_page.get(pg) if kind == "rsp" else None
            if sh is not None and ("S", sh) in self.PM and cp.page_of_sheet.get(sh) == pg:
                # A Revised Standard Plan that is already in the PDF as a plan
                # sheet: link to that page rather than adding it twice.
                self.PM[("P", pid)] = self.PM[("S", sh)]
                continue
            self._add(cp.doc if kind == "rsp" else self.book.doc, pg, ("P", pid))

    def pno(self, key):
        return self.PM[key] + 1

    def src_page(self, key):
        """The source page a key came from (for reading text and rendering)."""
        if key[0] == "S":
            return self.cp.doc[self.cp.page_of_sheet[key[1]] - 1]
        if key[0] == "L":
            return self.spl.doc[key[1] - 1]
        return self.plan.page(key[1])

    # ------------------------------------------------------- highlights --
    def hl(self, key, kind, r, color, what, margin=1.0):
        self.H.setdefault(self.PM[key], []).append(dict(kind=kind, r=fitz.Rect(r), color=color, m=margin, what=what))

    def lk(self, key, r, target, what, box=False):
        self.LK.setdefault(self.PM[key], []).append(dict(r=fitz.Rect(r), t=self.PM[target], box=box, what=what))

    def callout_highlights(self):
        plan = self.plan
        inc = set(plan.plans)
        snaps = {}
        n = len(plan.s_callouts) + len(plan.p_callouts)
        k = 0
        for c, key, color in ([(c, ("S", c["sheet"]), YEL) for c in plan.s_callouts] +
                              [(c, ("P", c["plan"]), BLU) for c in plan.p_callouts]):
            k += 1
            self.progress("Placing highlights", k, n)
            if c["id"] not in inc:
                continue
            page = self.src_page(key)
            if c["kind"] == "bubble":
                r, kind = c["rect"], "circle"
            else:
                sk = (key, tuple(round(v, 2) for v in c["rect"]))
                if sk not in snaps:
                    snaps[sk] = snap_token(page, c["raw"], c["rect"], c["line"], c["line_rect"])
                r, how = snaps[sk]
                kind = "rect"
                if how != "ocr":
                    self.warnings.append(f"{self._label(key)}: couldn't fit the box to '{c['raw']}' exactly "
                                         "(used the text position)")
            what = f"{c['id']}" + (f" / {c['detail']}" if c["detail"] else "")
            self.hl(key, kind, r, color, what)
            self.lk(key, r, ("P", c["id"]), what)

    def _label(self, key):
        return f"Sheet {key[1]}" if key[0] == "S" else (f"SP page {key[1]}" if key[0] == "L" else key[1])

    def detail_highlights(self):
        plan = self.plan
        for (pid, dk), (sheet, detail) in plan.yellow_details.items():
            back = ("S", sheet)
            if dk:
                self._detail(pid, detail, YEL, back)
            else:
                self._title_block(pid, YEL, back)
        for (pid, dk), (citer, detail) in plan.blue_details.items():
            self._detail(pid, detail, BLU, ("P", citer))

    def _detail(self, pid, detail, color, back):
        page = self.src_page(("P", pid))
        L = lines_of(page)
        labs = find_label(page, detail, L)
        if not labs:
            self.warnings.append(f"{pid}: detail '{detail}' (called out by {self._label(back)}) "
                                 "not found on the plan, so it isn't highlighted")
            return
        for lab in labs:
            tl = title_for(page, lab, L)
            lr = snap_line(page, lab["r"])
            self.hl(("P", pid), "rect", lr, color, f"detail {detail}")
            self.lk(("P", pid), lr, back, f"detail {detail}")
            if tl:
                tr = _union([snap_line(page, t["r"]) for t in tl])
                self.hl(("P", pid), "rect", tr, color, f"title of detail {detail}")
                self.lk(("P", pid), tr, back, f"title of detail {detail}")
            self.detail_report.append(f"{pid}: {lab['t']} + title {[t['t'] for t in tl]}")

    def _title_block(self, pid, color, back):
        page = self.src_page(("P", pid))
        tl = plan_title_lines(page)
        if not tl:
            self.warnings.append(f"{pid}: plan title not found in the title block, so it isn't highlighted")
            return
        tr = _union([snap_line(page, t["r"]) for t in tl])
        self.hl(("P", pid), "rect", tr, color, "plan title")
        self.lk(("P", pid), tr, back, "plan title")
        self.detail_report.append(f"{pid}: title block {[t['t'] for t in tl]}")

    def list_rows(self):
        plan = self.plan
        for pid in plan.plans:
            row = self.spl.row(pid)
            if not row:
                if pid in plan.on_list:            # plans you added that aren't on the List have no row
                    self.warnings.append(f"{pid}: its row on the Standard Plans List wasn't found")
                continue
            key = ("L", row["page"])
            r = undisp(self.src_page(key), fitz.Rect(row["rect"]))
            col = YEL if pid in plan.g3 else (BLU if pid in plan.g4 else GRN)
            self.hl(key, "rect", r, col, f"List row {pid}", margin=1.5)
            self.lk(key, r, ("P", pid), f"List row {pid}")

    # ----------------------------------------- keep highlights apart ------
    @staticmethod
    def _shape_rect(s, m):
        return s["r"] + (-m, -m, m, m)

    def _gap(self, a, ma, b, mb):
        if a["kind"] == "circle" and b["kind"] == "circle":
            ca = (a["r"].tl + a["r"].br) / 2
            cb = (b["r"].tl + b["r"].br) / 2
            return abs(ca - cb) - (a["r"].width / 2 + ma) - (b["r"].width / 2 + mb)
        ra, rb = self._shape_rect(a, ma), self._shape_rect(b, mb)
        dx = max(rb.x0 - ra.x1, ra.x0 - rb.x1, 0)
        dy = max(rb.y0 - ra.y1, ra.y0 - rb.y1, 0)
        if dx == 0 and dy == 0:
            return -min(ra.x1 - rb.x0, rb.x1 - ra.x0, ra.y1 - rb.y0, rb.y1 - ra.y0)
        return (dx * dx + dy * dy) ** 0.5

    def separate(self):
        """Drop duplicate shapes, then shrink margins so neighbours keep 1 pt apart."""
        self.adjusted = []
        for idx, ss in self.H.items():
            u = []
            for s in ss:
                if not any(t["kind"] == s["kind"] and abs(t["r"].x0 - s["r"].x0) < 0.5 and abs(t["r"].y0 - s["r"].y0) < 0.5
                           and abs(t["r"].x1 - s["r"].x1) < 0.5 and abs(t["r"].y1 - s["r"].y1) < 0.5 for t in u):
                    u.append(s)
            self.H[idx] = ss = u
            for _ in range(3):
                for i in range(len(ss)):
                    for j in range(i + 1, len(ss)):
                        a, b = ss[i], ss[j]
                        if self._gap(a, a["m"], b, b["m"]) < 1.0:
                            g0 = self._gap(a, 0, b, 0)
                            nm = max((g0 - 1.0) / 2, -3)
                            if nm < min(a["m"], b["m"]):
                                a["m"] = min(a["m"], nm)
                                b["m"] = min(b["m"], nm)
                                self.adjusted.append((idx + 1, round(g0, 2), round(nm, 2)))

    def annotate(self):
        why = {YEL: f"called out on the {self.plan.sheet_word}", BLU: "called out by another standard plan",
               GRN: "added by you"}
        for idx, ss in self.H.items():
            p = self.out[idx]
            for s in ss:
                r = self._shape_rect(s, s["m"])
                a = p.add_circle_annot(r) if s["kind"] == "circle" else p.add_rect_annot(r)
                a.set_colors(stroke=s["color"], fill=s["color"])
                a.set_border(width=0)
                a.set_opacity(OPACITY)
                a.set_blendmode("Multiply")
                if not self.bake:           # kept as a markup: say what it is in the markups/comments list
                    a.set_info(title="Standard Plans Linker", subject="Highlight",
                               content=f"{s['what']} ({why.get(s['color'], '')})")
                a.update()

    # ------------------------------------------------------ back-to box --
    def back_boxes(self):
        plan = self.plan
        for k, pid in enumerate(plan.plans):
            self.progress("Adding Back to: boxes", k, len(plan.plans))
            key = ("P", pid)
            idx = self.PM[key]
            p = self.out[idx]
            items, targets, gaps = [], [], []
            callers = plan.struct_callers[pid]
            for k2, s_ in enumerate(callers):
                if len(callers) > 3:          # many sheets: "Sheets 71 72 75 ..." each tappable
                    items.append(f"Sheets {s_}" if k2 == 0 else f"{s_}")
                    gaps.append(6)
                else:
                    items.append(f"Sheet {s_} (p{self.pno(('S', s_))})")
                    gaps.append(12)
                targets.append(self.PM[("S", s_)])
            row = self.spl.row(pid)
            if row:
                items.append(f"Std Plans List (p{self.pno(('L', row['page']))})")
                targets.append(self.PM[("L", row["page"])])
                gaps.append(12)
            for q in plan.std_citers[pid]:
                items.append(f"{q} (p{self.pno(('P', q))}) (sub)")
                targets.append(self.PM[("P", q)])
                gaps.append(12)
            head = "Back to:"
            H0, pad = 26, 6
            Wd = p.rect.width
            hw = fitz.get_text_length(head, BOLD, FS)

            def layout(x):
                rows, cx = [[]], x + pad + hw + 8
                for it, t, g in zip(items, targets, gaps):
                    w = max(fitz.get_text_length(it, FONT, FS), 24)
                    if cx + w > Wd - 20 and rows[-1]:
                        rows.append([])
                        cx = x + pad + hw + 8
                    rows[-1].append((it, t, cx, w))
                    cx += w + g
                bw = max(r[-1][2] + r[-1][3] for r in rows) + pad - x
                return rows, bw

            x, y = 14, 6
            rows, bw = layout(x)
            ink = _ink(p)
            cands = [(14, 6)] + [(xx, yy) for yy in (6, 3, 10) for xx in range(14, int(Wd - bw - 14), 10)]
            spot = blank_spot(ink, bw, H0 * len(rows), cands)
            if spot is None:
                self.warnings.append(f"{pid}: no clear space at the top of the page for the Back to: box; "
                                     "it was placed at the top left and may cover part of the drawing")
            else:
                if spot[0] != x:
                    rows, bw = layout(spot[0])
                x, y = spot
            box = fitz.Rect(x, y, x + bw, y + H0 * len(rows))
            dm = p.derotation_matrix
            p.draw_rect(box * dm, color=(0.1, 0.3, 0.7), fill=(0.93, 0.96, 1), width=0.8, overlay=True)

            def put(txt, dx, dy, bold=False):
                p.insert_text(fitz.Point(dx, dy) * dm, txt, fontsize=FS, fontname=BOLD if bold else FONT,
                              rotate=p.rotation, color=(0, 0, 0) if bold else (0, 0, 0.55))
            put(head, x + pad, y + H0 / 2 + 3, True)
            for ri, row in enumerate(rows):
                for it, t, cx0, w in row:
                    put(it, cx0, y + ri * H0 + H0 / 2 + 3)
                    r = fitz.Rect(cx0 - 3, y + ri * H0 + 1, cx0 + w + 3, y + (ri + 1) * H0 - 1) * dm
                    self.LK.setdefault(idx, []).append(dict(r=r, t=t, box=True, what=f"Back to: {it}"))

    def legend(self):
        # On the first page of the Standard Plans List; with no special
        # provisions, on the first page of the book.
        if self.spl.pages:
            key, where = ("L", self.spl.pages[0]), "the first Standard Plans List page"
        elif ("C", "book") in self.PM:
            key, where = ("C", "book"), "the first page of the Standard Plans book"
        else:
            return
        p = self.out[self.PM[key]]
        rows = [(YEL, f"Called out on the {self.plan.sheet_word}"), (BLU, "Called out only by another standard plan")]
        if self.plan.g5:
            rows.append((GRN, "Added by you (nothing calls it out)"))
        w, h = 272, 18 + 10 * len(rows)
        Wd = p.rect.width
        ink = _ink(p)
        cands = [(xx, yy) for yy in (12, 6, 20, 30, 40) for xx in range(int(Wd - w - 22), 10, -8)]
        spot = blank_spot(ink, w, h, cands)
        if spot is None:
            spot = (Wd - w - 22, 12)
            self.warnings.append(f"No clear space on {where} for the legend; it was placed at the top right")
        x, y = spot
        dm = p.derotation_matrix
        lg = fitz.Rect(x, y, x + w, y + h)
        p.draw_rect(lg * dm, color=(0.4, 0.4, 0.4), fill=(1, 1, 1), width=0.6)
        head = "Highlight legend (tap a highlighted row to open the plan):" if key[0] == "L" else "Highlight legend:"
        p.insert_text(fitz.Point(x + 6, y + 12) * dm, head,
                      fontsize=7.5, fontname=BOLD, rotate=p.rotation)
        for i, (col, txt) in enumerate(rows):
            yy = y + 18 + i * 10
            sw = fitz.Rect(x + 8, yy, x + 24, yy + 7) * dm
            if self.bake:
                a = p.add_rect_annot(sw)
                a.set_colors(stroke=col, fill=col)
                a.set_border(width=0)
                a.set_opacity(OPACITY)
                a.set_blendmode("Multiply")
                a.update()
            else:                           # part of the page even when the highlights stay markups
                p.draw_rect(sw, color=None, fill=col, width=0, fill_opacity=OPACITY)
            p.insert_text(fitz.Point(x + 30, yy + 6.3) * dm, txt, fontsize=7.5, fontname=FONT, rotate=p.rotation)

    # ------------------------------------------------------------ links --
    @staticmethod
    def _expand(r):
        r = fitz.Rect(r)
        if r.width < MIN_TAP:
            c = (r.x0 + r.x1) / 2
            r.x0, r.x1 = c - MIN_TAP / 2, c + MIN_TAP / 2
        if r.height < MIN_TAP:
            c = (r.y0 + r.y1) / 2
            r.y0, r.y1 = c - MIN_TAP / 2, c + MIN_TAP / 2
        return r

    def links(self):
        """Insert the links: same-target neighbours merged, tap areas grown to
        24 pt, overlapping areas split halfway between their texts."""
        self.small = []
        self.link_log = []      # (out page, rect, target, what)
        for idx, ls in self.LK.items():
            p = self.out[idx]
            merged = True
            while merged:
                merged = False
                for i in range(len(ls)):
                    for j in range(i + 1, len(ls)):
                        if (ls[i]["t"] == ls[j]["t"] and not ls[i]["box"] and not ls[j]["box"]
                                and self._expand(ls[i]["r"]).intersects(self._expand(ls[j]["r"]))):
                            ls[i] = dict(r=ls[i]["r"] | ls[j]["r"], t=ls[i]["t"], box=False, what=ls[i]["what"])
                            del ls[j]
                            merged = True
                            break
                    if merged:
                        break
            base = [l["r"] for l in ls]
            ex = [self._expand(l["r"]) for l in ls]
            for i in range(len(ex)):
                for j in range(i + 1, len(ex)):
                    a, b = ex[i], ex[j]
                    if not a.intersects(b):
                        continue
                    A, B = base[i], base[j]
                    if A.y1 <= B.y0 or B.y1 <= A.y0:
                        if A.y1 <= B.y0:
                            m = (A.y1 + B.y0) / 2
                            a.y1, b.y0 = min(a.y1, m), max(b.y0, m)
                        else:
                            m = (B.y1 + A.y0) / 2
                            b.y1, a.y0 = min(b.y1, m), max(a.y0, m)
                    elif A.x1 <= B.x0 or B.x1 <= A.x0:
                        if A.x1 <= B.x0:
                            m = (A.x1 + B.x0) / 2
                            a.x1, b.x0 = min(a.x1, m), max(b.x0, m)
                        else:
                            m = (B.x1 + A.x0) / 2
                            b.x1, a.x0 = min(b.x1, m), max(a.x0, m)
            for l, r in zip(ls, ex):
                if min(r.width, r.height) < MIN_TAP - 0.01:
                    self.small.append((idx + 1, round(r.width, 1), round(r.height, 1), l["what"]))
                p.insert_link({"kind": fitz.LINK_GOTO, "from": r, "page": l["t"], "to": fitz.Point(0, 0), "zoom": 0})
                self.link_log.append((idx, fitz.Rect(r), l["t"], l["what"]))
        del p
        self.n_links = fix_link_objects(self.out)

    # -------------------------------------------------------- bookmarks --
    def bookmarks(self):
        plan, cp = self.plan, self.cp
        def sheet_entry(sh, level):
            pg = cp.page_of_sheet[sh]
            add = f" (Addendum {cp.addendum[pg]})" if pg in cp.addendum else ""
            t = "Title Sheet" if sh == 1 else (cp.sheet_title(sh) or "")
            return [level, f"Sheet {sh} - {t}{add}" if t else f"Sheet {sh}{add}", self.pno(("S", sh))]

        if plan.scope == "all":
            # Grouped like the Index of Plans on the title sheet.
            toc = [[1, "Contract Plans", self.pno(("S", plan.sheets[0]))]]
            done = set()
            for a, b, desc, _sec in cp.index_rows:
                shs = [sh for sh in plan.sheets if a <= sh <= b and sh not in done]
                if not shs:
                    continue
                rng = f"{a}" if a == b else f"{a}-{b}"
                toc.append([2, f"{rng} {desc.title()}", self.pno(("S", shs[0]))])
                for sh in shs:
                    toc.append(sheet_entry(sh, 3))
                    done.add(sh)
            rest = [sh for sh in plan.sheets if sh not in done]
            if rest:
                toc.append([2, "Other Sheets", self.pno(("S", rest[0]))])
                toc += [sheet_entry(sh, 3) for sh in rest]
        else:
            toc = [[1, "Title Sheet and Structure Plans", self.pno(("S", plan.sheets[0]))]]
            toc += [sheet_entry(sh, 2) for sh in plan.sheets]
        n = len(self.spl.pages)
        if ("C", "sp") in self.PM:
            toc.append([1, "Special Provisions", self.pno(("C", "sp"))])
            toc.append([2, "Special Provisions - First Page", self.pno(("C", "sp"))])
        elif self.spl.pages:
            toc.append([1, "Special Provisions", self.pno(("L", self.spl.pages[0]))])
        for k, pg in enumerate(self.spl.pages):
            toc.append([2, f"Standard Plans List ({k + 1} of {n})", self.pno(("L", pg))])
        if ("C", "book") in self.PM:
            ed = f" ({self.book.edition} Edition)" if self.book.edition else ""
            toc.append([1, f"Standard Plans Book - First Page{ed}", self.pno(("C", "book"))])
        for group, label in ((plan.g3, f"Standard Plans Called Out by {plan.sheet_word.title()}"),
                             (plan.g4, "Standard Plans Called Out by Other Standard Plans"),
                             (plan.g5, "Standard Plans Added by You")):
            if not group:
                continue
            toc.append([1, label, self.pno(("P", group[0]))])
            for pid in group:
                pre = "RSP " if pid in plan.rsp else ""
                t = plan.title(pid)
                toc.append([2, f"{pre}{pid} - {t}" if t else f"{pre}{pid}", self.pno(("P", pid))])
        if self.index:
            toc.insert(0, [1, "Index", self.pno(("I", 0))])
        out = self.out
        out.set_toc(toc)
        for it in out.get_toc(simple=False):
            xr = it[3].get("xref")
            if xr:
                out.xref_set_key(xr, "Dest", f"[{out[it[2] - 1].xref} 0 R /Fit]")
                ob = out.xref_object(xr, compressed=True)
                ob = re.sub(r"/A\s*null", "", ob)
                ob = re.sub(r"/A\s*<<[^<>]*(<<[^<>]*>>[^<>]*)*>>", "", ob)
                out.update_object(xr, ob)
        cat = out.pdf_catalog()
        ob = out.xref_object(cat, compressed=True)
        for k in ("Dests", "Names", "OpenAction"):
            ob = re.sub(r"/" + k + r"\s*null", "", ob)
        out.update_object(cat, ob)
        self.toc = toc

    # ------------------------------------------------------------ index --
    def _index_lines(self):
        """The index of what's in the PDF: [(kind, text, key, id)] where kind is
        "head" (a heading) or "item" (a line linked to the page of `key`)."""
        plan, cp = self.plan, self.cp
        L = []

        def sheet_text(sh):
            pg = cp.page_of_sheet[sh]
            add = f"  (Addendum {cp.addendum[pg]})" if pg in cp.addendum else ""
            t = "Title sheet" if sh == 1 else (cp.sheet_title(sh) or "")
            return f"{t}{add}"
        if plan.scope == "all":
            L.append(("head", f"{'SELECTED SHEETS OF THE PLAN SET' if plan.only else 'THE PLAN SET'} "
                              f"({len(plan.sheets)} sheets)", None, None))
            done = set()
            for a, b, desc, _sec in cp.index_rows:
                shs = [sh for sh in plan.sheets if a <= sh <= b and sh not in done]
                if not shs:
                    continue
                rng = f"{a}" if a == b else f"{a}-{b}"
                L.append(("sub", f"{rng}  {desc.title()}", None, None))
                for sh in shs:
                    L.append(("item", sheet_text(sh), ("S", sh), f"Sheet {sh}"))
                    done.add(sh)
            rest = [sh for sh in plan.sheets if sh not in done]
            if rest:
                L.append(("sub", "Other sheets", None, None))
                L += [("item", sheet_text(sh), ("S", sh), f"Sheet {sh}") for sh in rest]
        else:
            L.append(("head", f"TITLE SHEET AND STRUCTURE SHEETS ({len(plan.sheets)} sheets)", None, None))
            L += [("item", sheet_text(sh), ("S", sh), f"Sheet {sh}") for sh in plan.sheets]
        if self.spl.doc is not None:
            L.append(("head", "SPECIAL PROVISIONS", None, None))
            if 1 not in self.spl.pages:
                L.append(("item", "First page", ("C", "sp"), ""))
            n = len(self.spl.pages)
            for k, pg in enumerate(self.spl.pages):
                L.append(("item", f"Standard Plans List ({k + 1} of {n})", ("L", pg), ""))
        first_book = plan.plans and all(plan.source(pid) != ("book", 1) for pid in plan.plans)
        for k, (group, label) in enumerate(((plan.g3, f"STANDARD PLANS CALLED OUT BY THE {plan.sheet_word.upper()}"),
                                            (plan.g4, "STANDARD PLANS CALLED OUT BY OTHER STANDARD PLANS"),
                                            (plan.g5, "STANDARD PLANS ADDED BY YOU"))):
            if not group:
                continue
            L.append(("head", f"{label} ({len(group)})", None, None))
            if first_book:
                ed = f" ({self.book.edition} edition)" if self.book.edition else ""
                L.append(("item", f"Standard Plans book, first page{ed}", ("C", "book"), ""))
                first_book = False
            for pid in group:
                pre = "RSP " if pid in plan.rsp else ""
                L.append(("item", plan.title(pid), ("P", pid), f"{pre}{pid}"))
        return L

    @staticmethod
    def _index_pages(lines):
        """How many pages the index takes (laid out as front_index does)."""
        n, y = 1, IX_M + IX_TOP
        for kind, *_ in lines:
            need = 2 * IX_LH if kind == "head" else IX_LH
            if y + need > IX_H - IX_M:
                n, y = n + 1, IX_M + IX_TOP
            y += need
        return n

    def front_index(self):
        """Write the index pages: one line per sheet, page and plan, each line a
        link to its page (no highlights)."""
        pages = [self.out[self.PM[("I", k)]] for k in range(len([k for k in self.PM if k[0] == "I"]))]
        contract = getattr(self, "contract_no", None)
        head = (f"{contract} " if contract else "") + f"{self._what()} and Standard Plans"
        pi, y = -1, None
        x0, x1 = IX_M, IX_W - IX_M
        idw = 66                                     # the ID column

        def new_page():
            nonlocal pi, y
            pi += 1
            p = pages[pi]
            p.insert_text((x0, IX_M + 14), head, fontsize=14, fontname=BOLD)
            p.insert_text((x0, IX_M + 30), "Index" + (f" ({pi + 1} of {len(pages)})" if len(pages) > 1 else "")
                          + "   Tap a line to go to that page.", fontsize=9, fontname=FONT, color=(0.35, 0.35, 0.35))
            p.draw_line((x0, IX_M + 38), (x1, IX_M + 38), color=(0.6, 0.6, 0.6), width=0.6)
            y = IX_M + IX_TOP
            return p
        p = new_page()
        for kind, text, key, ident in self.index_lines:
            need = 2 * IX_LH if kind == "head" else IX_LH
            if y + need > IX_H - IX_M:
                p = new_page()
            if kind == "head":
                y += IX_LH * 0.6
                p.insert_text((x0, y + 9), text, fontsize=9.5, fontname=BOLD, color=(0, 0.25, 0.17))
                y += IX_LH * 1.4
                continue
            if kind == "sub":
                p.insert_text((x0 + 6, y + 9), text, fontsize=8.5, fontname=BOLD, color=(0.3, 0.3, 0.3))
                y += IX_LH
                continue
            pno = f"p{self.pno(key)}"
            pw = fitz.get_text_length(pno, FONT, 9)
            tx = x0 + 10 + (idw if ident else 0)
            room = x1 - pw - 12 - tx
            t = text or ""
            while t and fitz.get_text_length(t, FONT, 9) > room:
                t = t[:-2].rstrip() + "…" if len(t) > 2 else ""
                t = t.replace("……", "…")
            if ident:
                p.insert_text((x0 + 10, y + 9), ident, fontsize=9, fontname=BOLD)
            p.insert_text((tx, y + 9), t, fontsize=9, fontname=FONT)
            p.insert_text((x1 - pw, y + 9), pno, fontsize=9, fontname=FONT, color=(0.1, 0.3, 0.7))
            r = fitz.Rect(x0, y - 1, x1, y + IX_LH - 1)
            self.LK.setdefault(self.PM[("I", pi)], []).append(
                dict(r=r, t=self.PM[key], box=False, what=f"Index: {(ident + ' ' + t).strip()}"))
            y += IX_LH

    def _what(self):
        """What the PDF holds of the contract plans, for its title and the index."""
        if self.plan.scope == "all":
            return "Selected Sheets" if self.plan.only else "Plan Set"
        return "Structure Plans"

    # -------------------------------------------------------------- run --
    def run(self, out_path, contract_no=None):
        self.contract_no = contract_no
        self.log("Assembling pages...")
        self.assemble()
        self.log("Placing highlights and links...")
        self.callout_highlights()
        self.detail_highlights()
        self.list_rows()
        self.separate()
        self.annotate()
        self.back_boxes()
        self.legend()
        if self.index:
            self.front_index()
        if self.bake:
            self.log("Flattening highlights...")
            self.out.bake(annots=True, widgets=True)
        else:
            self.log("Leaving the highlights as markups (not baked into the pages)...")
        self.links()
        self.bookmarks()
        title = (f"{contract_no} " if contract_no else "") + f"{self._what()} and Standard Plans (Linked)"
        self.out.set_metadata({"title": title, "author": "", "subject": f"Contract {contract_no}" if contract_no else "",
                               "creator": "StdPlansLinker", "producer": "StdPlansLinker (PyMuPDF)"})
        tmp = out_path + ".part"
        self.out.save(tmp, garbage=4, deflate=True, clean=True)
        self.out.close()
        os.replace(tmp, out_path)
        self.log(f"Saved {os.path.basename(out_path)}: {len(self.PM)} pages, {self.n_links} links.")
        return self.info()

    def info(self):
        """What was built, for the checks."""
        return dict(
            PM={f"{k[0]}|{k[1]}": v for k, v in self.PM.items()},
            highlights={idx: [dict(kind=s["kind"], r=list(self._shape_rect(s, s["m"])),
                                   color="Y" if s["color"] == YEL else ("B" if s["color"] == BLU else "G"),
                                   what=s["what"]) for s in ss] for idx, ss in self.H.items()},
            links=[dict(page=i, r=list(r), target=t, what=w) for i, r, t, w in self.link_log],
            n_links=self.n_links, small=self.small, adjusted=self.adjusted, baked=self.bake,
            details=self.detail_report, warnings=self.warnings, toc=self.toc)
