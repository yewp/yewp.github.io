"""Choose the pages for the linked PDF and work out what calls out what.

Rules (from the build specification):
  1. Title sheet and every structure sheet (newest version of each).
  2. The Standard Plans List pages from the special provisions.
  3. Every standard plan the structure sheets call out, in List order
     (taken from the book; Revised Standard Plans from the contract plans).
  4. The standard plans those plans call out, if they're on the List,
     repeated until nothing new turns up, all together in List order.
  5. Any plan the user ticked in the review of what was left out.
"""
import re
from collections import OrderedDict

from .callouts import PageCallouts, detail_core, title_block_lines
from .util import Log, file_key, has_text, load_cache, save_cache


def detail_key(detail):
    """Normalised detail name from a bubble ('Det X' -> 'X', '3-7' -> '3-7')."""
    return re.sub(r"\s+", " ", detail_core(detail or "")).strip().upper()


class Plan:
    def __init__(self, contract, book, splist, log=None, progress=None, scope="structure", extra=(), only=None):
        self.cp, self.book, self.spl = contract, book, splist
        self.log = log or Log()
        self.progress = progress or (lambda *a: None)
        self.rsp = contract.rsp_pages()
        self.list_order = []
        for pid in splist.order():
            if pid not in self.list_order:
                self.list_order.append(pid)
        self.on_list = set(self.list_order)
        self.no_list = getattr(splist, "missing", False)     # no special provisions: nothing to check against
        # scope "structure": the title sheet and the structure sheets;
        # scope "all": every sheet of the plan set, or only the sheets typed
        # (`only`), with the title sheet first.
        self.scope = scope
        self.sheet_word = "plan sheets" if scope == "all" else "structure sheets"
        self.only = sorted(set(only)) if only and scope == "all" else None
        self.notes = []
        if scope == "all" and self.only:
            keep = set(self.only) | {1}
            self.sheets = [s for s in sorted(contract.page_of_sheet) if s in keep]
            missing = [s for s in self.only if s not in contract.page_of_sheet]
            if missing:
                self.notes.append(f"Sheets you typed that aren't in the contract plans: {ranges(missing)}")
        elif scope == "all":
            self.sheets = sorted(contract.page_of_sheet)
        else:
            self.sheets = ([1] if contract.title_page() else []) + [s for s in contract.structure_sheets if s != 1]
        self.scanned_sheets = []
        self.s_callouts = []        # counted callouts on structure sheets
        self.p_callouts = []        # counted callouts on included standard plans
        self.ignored = []           # dict(where, id, why, line)
        self.left_out = OrderedDict()   # pid -> dict(why, by=[labels])
        self.round_of = {}
        self._titles = {}
        self._book_titles = None
        self.extra = []             # plans the user chose to include as well
        self._sheet_found = {}      # sheet -> (counted, not counted) callouts
        self._plan_found = {}       # plan -> (counted, not counted) callouts
        self._read_sheets()
        self.set_extra(extra)

    # ----------------------------------------------------------- sources --
    def source(self, pid):
        """Where a plan's page comes from: ('rsp', contract page),
        ('book', book page) or None."""
        if pid in self.rsp:
            return ("rsp", self.rsp[pid])
        if pid in self.book.page_of:
            return ("book", self.book.page_of[pid])
        return None

    def page(self, pid):
        src = self.source(pid)
        if not src:
            return None
        doc = self.cp.doc if src[0] == "rsp" else self.book.doc
        return doc[src[1] - 1]

    def title(self, pid):
        """A standard plan's title from its title block (book copy preferred,
        since RSP sheets are often scanned)."""
        if pid in self._titles:
            return self._titles[pid]
        t = ""
        pages = []
        if pid in self.book.page_of:
            pages.append(self.book.doc[self.book.page_of[pid] - 1])
        if pid in self.rsp:
            pages.insert(0, self.cp.doc[self.rsp[pid] - 1])
        for pg in pages:
            ls = plan_title_lines(pg)
            if ls:
                t = " ".join(l["t"] for l in ls)
                break
        t = re.sub(r"\s+", " ", t).strip()
        self._titles[pid] = t
        return t

    def usable(self, pid):
        have = self.source(pid) is not None
        if self.no_list:
            return (True, "") if have else (False, f"not in the {self.book.edition} book or the contract plans")
        if pid not in self.on_list:
            return False, ("not on the Standard Plans List" if have else
                           f"not on the Standard Plans List and not in the {self.book.edition} book")
        if not have:
            return False, f"on the List, but not in the {self.book.edition} book or the contract plans"
        return True, ""

    # --------------------------------------------------------- selection --
    def _collect(self, page, where, key, exclude=None):
        """(counted, not counted) callouts on a page."""
        counted, ignored = [], []
        for c in PageCallouts(page).find(exclude=exclude):
            g = dict(where=where, key=key, id=c["id"], line=c["line"], rect=c["rect"], kind=c["kind"],
                     xregion=c.get("xregion"), raw=c.get("raw"), line_rect=c.get("line_rect"), callout=c)
            if not c["ctx"]:
                ignored.append(dict(g, why="look-alike"))
            elif c["crossed"]:
                ignored.append(dict(g, why="crossed out"))
            else:
                counted.append(c)
        return counted, ignored

    def _leave_out(self, pid, why, by):
        e = self.left_out.setdefault(pid, dict(why=why, by=[]))
        if by not in e["by"]:
            e["by"].append(by)

    def _read_sheets(self):
        n = len(self.sheets)
        for k, sh in enumerate(self.sheets):
            self.progress("Reading the structure sheets", k, n)
            pg = self.cp.page_of_sheet[sh]
            page = self.cp.doc[pg - 1]
            if self.scope == "all" and sh != 1 and sh not in self.cp.structure_sheets and not has_text(page):
                self.scanned_sheets.append(sh)          # a scan: reading it by OCR would take minutes
                continue
            counted, ignored = self._collect(page, f"Sheet {sh}", ("S", sh))
            for c in counted:
                c.update(sheet=sh, src_page=pg)
            for g in ignored:
                g["callout"].update(sheet=sh, src_page=pg)
            self._sheet_found[sh] = (counted, ignored)
        if self.scanned_sheets:
            self.notes.append(f"Sheet(s) {ranges(self.scanned_sheets)} are scans with no text, so their callouts "
                              "weren't read")

    def _plan_callouts(self, pid):
        if pid not in self._plan_found:
            page = self.page(pid)
            if not has_text(page):
                self.notes.append(f"{pid}: the page has no text layer (scanned or outlined), "
                                  "so its callouts were read by OCR")
            counted, ignored = self._collect(page, pid, ("P", pid), exclude=pid)
            for c in counted:
                c.update(plan=pid)
            for g in ignored:
                g["callout"].update(plan=pid)
            self._plan_found[pid] = (counted, ignored)
        return self._plan_found[pid]

    def _order(self, ids):
        """List order, then plans that aren't on the List (all of them, with no
        special provisions) in the order of the Standard Plans book."""
        ids = list(dict.fromkeys(ids))
        on = set(ids)
        return ([p for p in self.list_order if p in on] +
                sorted((p for p in ids if p not in self.on_list), key=self._book_order))

    def _book_order(self, pid):
        """Where a plan comes in the book; plans that aren't in it after the
        rest, by number (A3A, A10A, B0-1, B11-58, ...)."""
        natural = [(0, int(t), "") if t.isdigit() else (1, 0, t) for t in re.findall(r"\d+|\D+", pid)]
        pg = self.book.page_of.get(pid)
        return (0, pg, natural) if pg is not None else (1, 0, natural)

    def set_extra(self, extra):
        """Choose the pages again, also including the plans in `extra` (picked
        by the user from what would have been left out)."""
        self.extra = [p for p in dict.fromkeys(extra or ()) if self.source(p)]
        self._select()
        self._relations()

    def _select(self):
        extra = set(self.extra)
        self.s_callouts, self.p_callouts, self.ignored = [], [], []
        self.left_out = OrderedDict()
        self.round_of = {}

        def take(counted, ignored, into):
            into.extend(counted)
            for g in ignored:
                if g["id"] in extra:        # ticked by the user: counts after all
                    into.append(g["callout"])
                else:
                    self.ignored.append(g)
        for sh in self.sheets:
            if sh in self._sheet_found:
                take(*self._sheet_found[sh], self.s_callouts)
        cand = list(dict.fromkeys(c["id"] for c in self.s_callouts))
        included = set()
        for pid in cand:
            ok, why = self.usable(pid)
            if ok or pid in extra:
                included.add(pid)
                self.round_of[pid] = 1
            else:
                for c in self.s_callouts:
                    if c["id"] == pid:
                        self._leave_out(pid, why, f"Sheet {c['sheet']}")
        # Ticked plans that nothing has called out yet go in too, and what
        # they call out is followed like everything else.
        seeds = [p for p in self._order(extra) if p not in included]
        included |= set(seeds)
        frontier = self._order([p for p in included if self.round_of.get(p) == 1] + seeds)
        rnd = 1
        while frontier:
            rnd += 1
            new = []
            for k, pid in enumerate(frontier):
                self.progress(f"Reading the standard plans (round {rnd - 1})", k, len(frontier))
                before = len(self.p_callouts)
                take(*self._plan_callouts(pid), self.p_callouts)
                for c in self.p_callouts[before:]:
                    t = c["id"]
                    if t in included and t not in self.round_of:      # a ticked plan, now called out
                        self.round_of[t] = rnd
                    if t in included or t in new:
                        continue
                    ok, why = self.usable(t)
                    if ok and self.no_list and rnd > 2:
                        # No List to bound the chain: the plans the sheets call out and the
                        # plans those call out go in; further ones can be ticked.
                        ok, why = False, "further down the chain, with no Standard Plans List to check"
                    if ok or t in extra:
                        new.append(t)
                        self.round_of[t] = rnd
                    else:
                        self._leave_out(t, why, pid)
            included |= set(new)
            frontier = self._order(new)
        self.g3 = self._order([p for p in included if self.round_of.get(p) == 1])
        self.g4 = self._order([p for p in included if self.round_of.get(p, 0) > 1])
        self.g5 = self._order([p for p in included if p not in self.round_of])     # ticked, called out by nothing
        self.plans = self.g3 + self.g4 + self.g5
        self.rsp_notes = []
        for pid in self.plans:
            row = self.spl.row(pid)
            if row and row.get("rsp") and pid not in self.rsp:
                self.rsp_notes.append(f"{pid}: the List marks it as a Revised Standard Plan, but no RSP sheet for it "
                                      f"was found in the contract plans; the {self.book.edition} book page is used")
        added = f" and {len(self.g5)} you added" if self.g5 else ""
        self.log(f"Selected {len(self.g3)} plans called out by the structure sheets and "
                 f"{len(self.g4)} called out by other standard plans{added}.")

    # --------------------------------------------------------- relations --
    def _relations(self):
        inc = set(self.plans)
        self.struct_callers = OrderedDict((p, []) for p in self.plans)   # pid -> [sheet]
        self.std_citers = OrderedDict((p, []) for p in self.plans)       # pid -> [plan]
        for c in self.s_callouts:
            if c["id"] in inc and c["sheet"] not in self.struct_callers[c["id"]]:
                self.struct_callers[c["id"]].append(c["sheet"])
        order = {p: i for i, p in enumerate(self.plans)}
        for c in sorted(self.p_callouts, key=lambda c: order[c["plan"]]):
            if c["id"] in inc and c["plan"] not in self.std_citers[c["id"]]:
                self.std_citers[c["id"]].append(c["plan"])
        # Details to highlight on the target plans.
        self.yellow_details = OrderedDict()   # (pid, detail key) -> (first sheet, detail as printed)
        for c in self.s_callouts:
            if c["id"] in inc:
                k = (c["id"], detail_key(c["detail"]))
                self.yellow_details.setdefault(k, (c["sheet"], c["detail"]))
        self.blue_details = OrderedDict()     # (pid, detail key) -> (first citing plan, detail)
        for c in sorted(self.p_callouts, key=lambda c: order[c["plan"]]):
            if c["id"] in inc and c["detail"]:
                k = (c["id"], detail_key(c["detail"]))
                if k not in self.yellow_details:
                    self.blue_details.setdefault(k, (c["plan"], c["detail"]))

    # -------------------------------------------------------- exceptions --
    def shown_as_not_counted(self, g):
        """Not-counted callouts worth showing: real plan numbers used as labels
        (on the structure sheets or the standard plans), and anything inside a
        crossed-out detail."""
        known = set(self.book.page_of) | self.on_list | set(self.rsp)
        return g["id"] in known or g["why"] != "look-alike"

    def exceptions(self):
        """Every callout that was left out or not counted, with where it is:
        dict(section, key, rect, kind, region, label), in review order."""
        items, seen = [], set()

        def add(section, key, c, label, region=None):
            k = (key, tuple(round(v, 1) for v in c["rect"]))
            if k not in seen:
                seen.add(k)
                items.append(dict(section=section, key=key, rect=list(c["rect"]), kind=c["kind"],
                                  region=list(region) if region is not None else None, label=label,
                                  raw=c.get("raw"), line=c.get("line"),
                                  line_rect=list(c["line_rect"]) if c.get("line_rect") is not None else None))
        for c in self.s_callouts:
            if c["id"] in self.left_out:
                add("Left out", ("S", c["sheet"]), c, f"Sheet {c['sheet']}: {c['id']} - {self.left_out[c['id']]['why']}")
        # A label like "T2" can appear many times on one page: show it once,
        # with the count.  Crossed-out callouts are each shown.
        counts = OrderedDict()
        for g in self.ignored:
            if self.shown_as_not_counted(g):
                k = (g["key"], g["id"], g["why"]) if g["why"] == "look-alike" else (id(g),)
                counts.setdefault(k, [g, 0])[1] += 1
        for g, n in counts.values():
            why = ("plan number used as a label: no 'Standard Plan' before it and not in a plan bubble"
                   if g["why"] == "look-alike" else "inside a crossed-out detail")
            times = f" ({n} times on this page)" if n > 1 else ""
            add("Not counted", g["key"], g, f"{g['where']}: {g['id']} - {why}{times}", g.get("xregion"))
        for c in self.p_callouts:
            if c["id"] in self.left_out:
                add("Left out", ("P", c["plan"]), c, f"{c['plan']} calls out {c['id']} - {self.left_out[c['id']]['why']}")
        return items

    # ------------------------------------------------------------ review --
    def review_text(self):
        cp = self.cp
        L = []
        L.append(f"Standard Plans book: {self.book.edition} edition")
        L.append("")
        if self.scope == "all":
            what = "SELECTED SHEETS OF THE FULL PLAN SET" if self.only else "THE FULL PLAN SET"
            L.append(f"1. {what} ({len(self.sheets)} sheets of {cp.total})")
            for a, b, desc, _sec in cp.index_rows:
                have = [s for s in self.sheets if a <= s <= b]
                if self.only and not have:
                    continue
                rng = f"{a}" if a == b else f"{a}-{b}"
                if self.only:
                    rng = ranges(have)
                miss = [] if self.only else [s for s in range(a, b + 1) if s not in cp.page_of_sheet]
                extra = f"  (not found: {ranges(miss)})" if miss else ""
                L.append(f"   {rng:<8} {desc.title()}  [{len(have)} sheet{'s' if len(have) != 1 else ''}]{extra}")
            adds = [f"{sh} (Addendum {cp.addendum[cp.page_of_sheet[sh]]})" for sh in self.sheets
                    if cp.page_of_sheet[sh] in cp.addendum]
            if adds:
                L.append("   Sheets from addenda: " + ", ".join(adds))
        else:
            L.append(f"1. TITLE SHEET AND STRUCTURE SHEETS ({len(self.sheets)} sheets)")
            if cp.bridges:
                L.append("   " + "; ".join(cp.bridges))
            for sh in self.sheets:
                pg = cp.page_of_sheet[sh]
                add = f"  (Addendum {cp.addendum[pg]})" if pg in cp.addendum else ""
                t = "Title sheet" if sh == 1 else (cp.sheet_title(sh) or "")
                L.append(f"   Sheet {sh:<4} {t}{add}")
        L.append("")
        if self.no_list:
            L.append("2. SPECIAL PROVISIONS: none chosen, so there's no Standard Plans List")
        else:
            first = "the first page, then " if 1 not in self.spl.pages else ""
            L.append(f"2. SPECIAL PROVISIONS: {first}the Standard Plans List, page(s) "
                     f"{', '.join(map(str, self.spl.pages))} ({len(self.list_order)} plans listed)")
        L.append("")
        order = "" if self.no_list else ", List order"
        L.append(f"3. CALLED OUT BY THE {self.sheet_word.upper()} ({len(self.g3)} plans{order}), "
                 f"after the first page of the {self.book.edition or ''} Standard Plans book".replace("  ", " "))
        for pid in self.g3:
            by = []
            for sh in self.struct_callers[pid]:
                dets = sorted({c["detail"] or "plan" for c in self.s_callouts if c["id"] == pid and c["sheet"] == sh})
                kinds = sorted({c["kind"] for c in self.s_callouts if c["id"] == pid and c["sheet"] == sh})
                what = ", ".join(("Det " + d if d != "plan" and not d.upper().startswith("DET") else d) for d in dets)
                by.append(f"Sheet {sh} ({'note' if kinds == ['text'] else what})")
            src = " [RSP from the contract plans]" if pid in self.rsp else ""
            L.append(f"   {pid:<8} {self.title(pid)}{src}{self._ticked(pid)}")
            L.append(f"            called out on: {', '.join(by)}")
        L.append("")
        L.append(f"4. CALLED OUT BY THOSE STANDARD PLANS ({len(self.g4)} plans, List order)")
        for pid in self.g4:
            src = " [RSP from the contract plans]" if pid in self.rsp else ""
            L.append(f"   {pid:<8} {self.title(pid)}{src}{self._ticked(pid)}")
            L.append(f"            called out by: {', '.join(self.std_citers[pid])}")
        L.append("")
        if self.g5:
            L.append(f"5. ADDED BY YOU ({len(self.g5)} plans, List order): ticked in the review, called out by nothing")
            for pid in self.g5:
                src = " [RSP from the contract plans]" if pid in self.rsp else ""
                L.append(f"   {pid:<8} {self.title(pid)}{src}")
            L.append("")
        lo_s = [(p, e) for p, e in self.left_out.items() if any(b.startswith("Sheet ") for b in e["by"])]
        lo_p = [(p, e) for p, e in self.left_out.items() if not any(b.startswith("Sheet ") for b in e["by"])]
        L.append("LEFT OUT")
        if not self.left_out:
            L.append("   Nothing: every plan called out is on the List and available.")
        for p, e in lo_s:
            L.append(f"   {p:<8} called out on {', '.join(e['by'])}: {e['why']}")
        if lo_p:
            notlist = [p for p, e in lo_p if e["why"].startswith("not on")]
            other = [(p, e) for p, e in lo_p if not e["why"].startswith("not on")]
            if notlist:
                L.append(f"   Called out by included standard plans but not on the Standard Plans List "
                         f"({len(notlist)}): {', '.join(notlist)}")
            for p, e in other:
                L.append(f"   {p:<8} called out by {', '.join(e['by'])}: {e['why']}")
        sheet_ign = OrderedDict()
        for g in self.ignored:
            # Only IDs that really are standard plans are worth a mention;
            # labels like RW-19-1 or BM3 are obviously something else.
            if self.shown_as_not_counted(g):
                sheet_ign.setdefault((g["where"], g["why"]), [])
                if g["id"] not in sheet_ign[(g["where"], g["why"])]:
                    sheet_ign[(g["where"], g["why"])].append(g["id"])
        if sheet_ign:
            L.append("")
            L.append("NOT COUNTED AS CALLOUTS")
            for (where, why), ids in sheet_ign.items():
                reason = ("plan numbers used as labels: no 'Standard Plan' before them and not in a plan bubble"
                          if why == "look-alike" else "inside a crossed-out detail")
                L.append(f"   {where}: {', '.join(ids)} - {reason}")
        notes = self._contract_notes() + list(self.spl.notes) + list(self.notes) + list(self.rsp_notes)
        if notes:
            L.append("")
            L.append("NOTES")
            for n in notes:
                L.append("   " + n)
        return "\n".join(L)


    def _ticked(self, pid):
        """' (added by you)' for a plan the program would have left out."""
        return " (added by you)" if pid in self.extra else ""

    def book_title(self, pid):
        """A plan's title from its page in the book (no OCR), kept between runs."""
        if self._book_titles is None:
            self._book_key = file_key(self.book.path)
            self._book_titles = load_cache("book-titles", self._book_key) or {}
            self._book_titles_dirty = False
        if pid not in self._book_titles:
            t = ""
            if pid in self.book.page_of:
                pg = self.book.doc[self.book.page_of[pid] - 1]
                if has_text(pg):
                    t = re.sub(r"\s+", " ", " ".join(l["t"] for l in plan_title_lines(pg))).strip()
            self._book_titles[pid] = t
            self._book_titles_dirty = True
        return self._book_titles[pid]

    def not_included(self):
        """What won't go in the PDF, for the review where the user can tick
        plans to include after all: [dict(id, title, group, why, where, can)].
        group: "left out" (called out, but not on the List or not in the book),
        "not counted" (a plan number used as a label, or crossed out),
        "on the list" (on the Standard Plans List, but nothing calls it out).
        can: False when there's no page for it anywhere."""
        inc = set(self.plans)
        items = []
        for pid, e in self.left_out.items():
            items.append(dict(id=pid, group="left out", why=e["why"], where=list(e["by"]),
                              can=self.source(pid) is not None))
        nc = OrderedDict()
        for g in self.ignored:
            if g["id"] in inc or g["id"] in self.left_out or not self.shown_as_not_counted(g):
                continue
            e = nc.setdefault(g["id"], dict(why=[], where=[]))
            why = ("used as a label (no 'Standard Plan' before it, not in a plan bubble)"
                   if g["why"] == "look-alike" else "inside a crossed-out detail")
            if why not in e["why"]:
                e["why"].append(why)
            if g["where"] not in e["where"]:
                e["where"].append(g["where"])
        for pid, e in nc.items():
            ok, why = self.usable(pid)
            items.append(dict(id=pid, group="not counted", why="; ".join(e["why"]) + ("" if ok else f"; {why}"),
                              where=e["where"], can=self.source(pid) is not None))
        listed = {it["id"] for it in items}
        for pid in self.list_order:
            if pid not in inc and pid not in listed:
                have = self.source(pid) is not None
                items.append(dict(id=pid, group="on the list",
                                  why="nothing calls it out" if have else
                                  f"nothing calls it out, and it's not in the {self.book.edition} book or the contract plans",
                                  where=[], can=have))
        for it in items:
            it["title"] = (self.title(it["id"]) if it["group"] != "on the list" else self.book_title(it["id"])) \
                if it["can"] else ""
            it["rsp"] = it["id"] in self.rsp
        if self._book_titles is not None and self._book_titles_dirty:
            save_cache("book-titles", self._book_key, self._book_titles)
            self._book_titles_dirty = False
        return items

    def counts(self):
        """How much goes in, for the review's first line."""
        return dict(sheets=len(self.sheets), list_pages=len(self.spl.pages), plans=len(self.plans),
                    g3=len(self.g3), g4=len(self.g4), g5=len(self.g5))

    def _contract_notes(self):
        """Contract-plan notes about the sheets that go in the PDF."""
        cp = self.cp
        used_sheets = set(self.sheets) | {s for s in cp.rsp_sheets}
        used_pages = set()
        for sh in used_sheets:
            used_pages.add(cp.page_of_sheet.get(sh))
        for pg, sh in cp.sheet_of_page.items():
            if sh in used_sheets:
                used_pages.add(pg)
        out = []
        for n in cp.notes:
            m = re.match(r"Sheet (\d+):", n)
            if m and int(m.group(1)) not in used_sheets:
                continue
            m = re.match(r"PDF page (\d+):", n)
            if m and int(m.group(1)) not in used_pages:
                continue
            if (self.scope != "all" or self.only) and (n.startswith("Sheets not found in the plans")
                                                       or n.startswith("No sheet number found")):
                continue
            out.append(n)
        return out


def ranges(nums):
    """[9, 115, 116, 117] -> '9, 115-117'."""
    nums = sorted(nums)
    out, a = [], None
    for k, n in enumerate(nums):
        if a is None:
            a = n
        if k + 1 == len(nums) or nums[k + 1] != n + 1:
            out.append(f"{a}" if a == n else f"{a}-{n}")
            a = None
    return ", ".join(out)


def plan_title_lines(page):
    """Title lines of a standard plan's title block (the larger type only)."""
    ls = title_block_lines(page)
    big = [l for l in ls if l["sz"] >= 8]
    return big or ls
