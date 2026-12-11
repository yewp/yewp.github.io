"""Index a Caltrans Standard Plans book: which page holds which plan.

Every plan sheet prints its plan number in the box at the bottom-right corner
of the title block.  The indexer reads that number from the page text.  Where
the number is drawn as lines instead of text, it learns where the box sits from
the pages it could read, and reads the box with OCR.  OCR results are checked
against the plan numbers listed in the book's own front pages.

Bookmarks are not used: they differ between editions (the 2022 book has one).
"""
import itertools
import os
import re
from collections import defaultdict

import pymupdf as fitz

from .util import (ID_RE, INDEX_VERSION, Log, disp, file_key, is_id, load_cache,
                   norm_id, ocr_pixmap, save_cache)

CORNER_X, CORNER_Y = 0.80, 0.80        # first-pass search area (fractions of page)
CONFUSABLE = {"O": "0", "0": "O", "I": "1", "1": "I", "L": "1", "S": "5", "5": "S",
              "B": "8", "8": "B", "Z": "2", "2": "Z", "G": "6", "6": "G"}


def _corner_text_id(page):
    """(plan id, displayed rect of its text) from the corner, or (None, None)."""
    W, H = page.rect.width, page.rect.height
    best = None
    for b in page.get_text("dict")["blocks"]:
        for l in b.get("lines", []):
            r = disp(page, l["bbox"])
            if r.x0 < CORNER_X * W or r.y0 < CORNER_Y * H:
                continue
            for s in l["spans"]:
                t = s["text"].strip()
                if ID_RE.match(t) and (best is None or s["size"] > best[0]):
                    best = (s["size"], norm_id(t), disp(page, s["bbox"]))
    return (best[1], best[2]) if best else (None, None)


def _ocr_candidates(raw):
    """Plan-ID readings of an OCR token, fewest character substitutions first."""
    t = re.sub(r"[^A-Z0-9-]", "", raw.upper())
    if not t or len(t) > 10:
        return []
    amb = [i for i, ch in enumerate(t) if ch in CONFUSABLE]
    out = []
    for k in range(0, min(len(amb), 4) + 1):
        for idx in itertools.combinations(amb, k):
            s = list(t)
            for i in idx:
                s[i] = CONFUSABLE[s[i]]
            c = norm_id("".join(s))
            if is_id(c) and c not in out:
                out.append(c)
    return out


def _ocr_box(page, box, prefixes, front_ids):
    """Read a plan number from its box with several OCR passes; majority vote.

    Each pass renders the box at a different resolution or reads it in a
    different Tesseract mode, so one-off misreads ("Ass" for A85) are outvoted.
    """
    from collections import Counter
    votes = Counter()
    first_seen = {}
    for dpi, psm in ((500, 7), (500, 8), (300, 7), (700, 7), (400, 7)):
        pix = page.get_pixmap(clip=box, dpi=dpi, colorspace=fitz.csGRAY)
        raw = " ".join(ocr_pixmap(pix, psm=psm).split())
        seen = set()
        for tok in re.split(r"[\s|_\[\]]+", raw):
            for c in _ocr_candidates(tok):
                if re.match(r"[A-Z]+", c).group(0) in prefixes:
                    if c not in seen:
                        seen.add(c)
                        first_seen.setdefault(c, len(first_seen))
                        votes[c] += 1
                    break                            # best reading of this token only
    if not votes:
        return None, 0
    best = sorted(votes, key=lambda c: (-votes[c], c not in front_ids, first_seen[c]))[0]
    return best, votes[best]

class BookIndex:
    """Maps plan IDs to 1-based page numbers in a Standard Plans book."""

    def __init__(self, path, log=None, use_cache=True):
        self.path = path
        self.log = log or Log()
        self.page_of = {}        # plan id -> page (1-based)
        self.id_of_page = {}     # page -> plan id
        self.how = {}            # page -> "text" | "ocr" | "ocr?" (not in front list)
        self.front_ids = set()   # plan numbers listed in the book's front pages
        self.problems = []
        self.edition = None
        key = file_key(path)
        data = load_cache("book", key) if use_cache else None
        if data and data.get("version") == INDEX_VERSION:
            self._load(data)
            self.log(f"Book index loaded from cache ({len(self.page_of)} plans, {self.edition or '?'} edition).")
        else:
            self._build()
            save_cache("book", key, self._dump())

    # ------------------------------------------------------------------
    def _dump(self):
        return dict(version=INDEX_VERSION, edition=self.edition,
                    id_of_page={str(k): v for k, v in self.id_of_page.items()},
                    how={str(k): v for k, v in self.how.items()},
                    front_ids=sorted(self.front_ids), problems=self.problems)

    def _load(self, d):
        self.edition = d.get("edition")
        self.id_of_page = {int(k): v for k, v in d["id_of_page"].items()}
        self.how = {int(k): v for k, v in d["how"].items()}
        self.front_ids = set(d.get("front_ids", []))
        self.problems = d.get("problems", [])
        self.page_of = {}
        for pg, pid in sorted(self.id_of_page.items()):
            self.page_of.setdefault(pid, pg)

    @property
    def doc(self):
        if getattr(self, "_doc", None) is None:
            self._doc = fitz.open(self.path)
        return self._doc

    def page(self, pid):
        return self.page_of.get(pid)

    def __contains__(self, pid):
        return pid in self.page_of

    # ------------------------------------------------------------------
    def _detect_edition(self, doc):
        txt = " ".join(doc[i].get_text() for i in range(min(3, doc.page_count)))
        m = re.search(r"\b(20\d\d)\s+Edition\b", txt, re.I)
        if not m:
            m = re.search(r"\b(20\d\d)\b", (doc.metadata or {}).get("title") or "")
        if not m:
            m = re.search(r"\b(20\d\d)\b", os.path.basename(self.path))
        return m.group(1) if m else None

    def _build(self):
        doc = fitz.open(self.path)
        self.edition = self._detect_edition(doc)
        self.log(f"Indexing Standard Plans book ({doc.page_count} pages, {self.edition or 'unknown'} edition)...")
        boxes = defaultdict(list)   # (w, h) of displayed page -> rects of plan-number text
        first_plan = None
        unread = []
        for i, page in enumerate(doc):
            pg = i + 1
            pid, rect = _corner_text_id(page)
            if pid:
                self.id_of_page[pg] = pid
                self.how[pg] = "text"
                boxes[(round(page.rect.width), round(page.rect.height))].append(rect)
                first_plan = first_plan or pg
            elif first_plan is None:
                for w in page.get_text("words"):         # front pages list every plan
                    tok = w[4].strip(",.;:()")
                    if ID_RE.match(tok):
                        self.front_ids.add(norm_id(tok))
            else:
                unread.append(pg)
        # Where the plan-number box sits, learned from the pages read as text.
        region = {}
        for size, rs in boxes.items():
            if len(rs) >= 5:
                u = fitz.Rect(rs[0])
                for r in rs[1:]:
                    u |= r
                region[size] = fitz.Rect(u.x0 - 6, u.y0 - 3, u.x1 + 6, u.y1 + 3)
        self.log(f"  read {len(self.id_of_page)} plan numbers as text; {len(unread)} pages need OCR")
        prefixes = {re.match(r"[A-Z]+", pid).group(0) for pid in self.id_of_page.values()}
        last_plan = max(self.id_of_page) if self.id_of_page else 0
        for pg in unread:
            if pg > last_plan:
                continue                                   # back pages after the last plan
            page = doc[pg - 1]
            size = (round(page.rect.width), round(page.rect.height))
            box = region.get(size)
            if box is None:
                W, H = page.rect.width, page.rect.height
                box = fitz.Rect(0.89 * W, 0.86 * H, 0.98 * W, 0.895 * H)
            pick, votes = _ocr_box(page, box & page.rect, prefixes, self.front_ids)
            if not pick:
                self.problems.append(f"page {pg}: no plan number could be read")
                continue
            if pick in self.page_of_tmp():
                self.problems.append(f"page {pg}: OCR read {pick}, which is already on page {self.page_of_tmp()[pick]}")
                continue
            self.id_of_page[pg] = pick
            self.how[pg] = "ocr" if (votes >= 2 or pick in self.front_ids) else "ocr?"
            if self.how[pg] == "ocr?":
                self.problems.append(f"page {pg}: OCR read {pick} only once; check it")
        dup = defaultdict(list)
        for pg, pid in self.id_of_page.items():
            dup[pid].append(pg)
        for pid, pgs in dup.items():
            if len(pgs) > 1:
                self.problems.append(f"{pid} appears on pages {pgs}")
        self._load(self._dump())
        nocr = sum(1 for v in self.how.values() if v.startswith("ocr"))
        missing = sorted(self.front_ids - set(self.page_of)) if self.front_ids else []
        self.log(f"  {len(self.page_of)} plans indexed ({nocr} by OCR)" +
                 (f"; listed in the book but not found: {', '.join(missing[:12])}" if missing else ""))

    def page_of_tmp(self):
        out = {}
        for pg, pid in sorted(self.id_of_page.items()):
            out.setdefault(pid, pg)
        return out

    def missing_from_front_list(self):
        return sorted(self.front_ids - set(self.page_of))
