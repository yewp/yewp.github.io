"""The whole job, start to finish, for the window and the command line."""
import os
import re

from . import scan
from .book import BookIndex
from .build import Builder, contract_number
from .check import check, check_sheet
from .contract import ContractPlans, NoStandardPlansList, StandardPlansList
from .plan import Plan, ranges
from .util import Log, tesseract_cmd


def parse_range(text):
    """'131-168' -> (131, 168); '' -> None."""
    text = (text or "").strip()
    if not text:
        return None
    m = re.fullmatch(r"(\d+)\s*(?:-|to|–)\s*(\d+)", text)
    if not m or int(m.group(1)) > int(m.group(2)):
        raise ValueError(f"Structure sheets must look like 131-168, not '{text}'.")
    return int(m.group(1)), int(m.group(2))


def free_name(path):
    """path, or 'name (2).pdf' etc. if path is taken and can't be replaced
    (e.g. open in Acrobat on Windows)."""
    if not os.path.exists(path):
        return path
    try:
        with open(path, "a+b"):
            pass
        return path
    except OSError:
        base, ext = os.path.splitext(path)
        k = 2
        while os.path.exists(f"{base} ({k}){ext}"):
            k += 1
        return f"{base} ({k}){ext}"


def parse_sheets(text):
    """'116-117, 180-184, 190' -> [116, 117, 180, 181, 182, 183, 184, 190];
    '' -> None.  Commas, semicolons or spaces between the parts."""
    text = re.sub(r"\s*(?:-|–|to)\s*", "-", (text or "").strip())
    out = []
    for part in re.split(r"[,;\s]+", text):
        if not part:
            continue
        m = re.fullmatch(r"(\d{1,4})(?:-(\d{1,4}))?", part)
        if not m or (m.group(2) and int(m.group(1)) > int(m.group(2))):
            raise ValueError(f"Type the sheets like this: 10-15, 20 (not '{part}').")
        out += range(int(m.group(1)), int(m.group(2) or m.group(1)) + 1)
    return sorted(set(out)) or None


class Job:
    def __init__(self, plans_path, sp_path, book_path, out_dir=None, structure_range=None,
                 log=None, progress=None, scope="structure", sheets=None):
        self.plans_path, self.sp_path, self.book_path = plans_path, sp_path, book_path
        self.out_dir = out_dir or os.path.dirname(os.path.abspath(plans_path))
        self.scope = scope                         # "structure" or "all"
        self.structure_range = structure_range if scope == "structure" else None
        self.sheets = sorted(set(sheets)) if sheets and scope == "all" else None   # only these, of the full set
        self.log = log or Log()
        self.progress = progress or (lambda *a: None)
        self.plan = None

    def prepare(self):
        """Read the three files and choose the pages. Returns the review text."""
        for p, what in ((self.plans_path, "contract plans"), (self.book_path, "Standard Plans")):
            if not p or not os.path.isfile(p):
                raise FileNotFoundError(f"Choose the {what} PDF.")
        if self.sp_path and not os.path.isfile(self.sp_path):         # the Special Provisions are optional
            raise FileNotFoundError("The Special Provisions PDF wasn't found. Choose it again, or leave it blank.")
        tesseract_cmd()                                  # fails early with install help
        self.progress("Reading the Standard Plans book", 0, 1)
        self.book = BookIndex(self.book_path, log=self.log)
        if len(self.book.page_of) < 50:
            raise RuntimeError("That doesn't look like a Standard Plans book: hardly any plan numbers were "
                               "found in its page corners.")
        self.progress("Reading the contract plans", 0, 1)
        self.cp = ContractPlans(self.plans_path, log=self.log, structure_range=self.structure_range)
        if self.scope == "structure" and not self.cp.structure_sheets:
            raise RuntimeError("The structure sheets weren't found in the Index of Plans on the title sheet. "
                               "Choose Full plan set, type the structure sheets in 'Only these sheets' "
                               "(like 131-168) and try again.")
        if self.sheets and not any(s in self.cp.page_of_sheet for s in self.sheets):
            raise RuntimeError(f"None of the sheets you typed ({ranges(self.sheets)}) are in the contract plans.")
        self.progress("Reading the Standard Plans List", 0, 1)
        valid = set(self.book.page_of) | set(self.cp.rsp_pages())
        self.spl = StandardPlansList(self.sp_path, valid, log=self.log) if self.sp_path else NoStandardPlansList()
        # plan numbers the job can confirm, for reading bubbles on scanned sheets
        scan.set_known(valid | set(self.spl.order()), set(self.spl.order()))
        self.plan = Plan(self.cp, self.book, self.spl, log=self.log, progress=self.progress, scope=self.scope,
                         only=self.sheets)
        self.contract = contract_number(self.plans_path, self.sp_path, self.cp.doc, self.spl.doc)
        self.review = self._review_text()
        self.progress("Listing what won't be included", 0, 1)
        self.not_included = self.plan.not_included()
        return self.review

    def _review_text(self):
        head = f"Contract {self.contract}" if self.contract else "Contract number not found"
        return head + "\n" + self.plan.review_text()

    def summary(self):
        """One line on what goes in, for the top of the review."""
        c = self.plan.counts()
        what = ("selected sheets of the plan set" if self.sheets else "sheets of the plan set") \
            if self.scope == "all" else "title and structure sheets"
        lst = (f", the Standard Plans List ({c['list_pages']} page{'s' if c['list_pages'] != 1 else ''})"
               if c["list_pages"] else "")
        return (f"Going in: {c['sheets']} {what}{lst} and {c['plans']} standard plans "
                f"({c['g3']} called out by the {self.plan.sheet_word}, {c['g4']} by other standard plans"
                + (f", {c['g5']} you added" if c['g5'] else "") + ").")

    def out_path(self):
        what = ("SelectedSheets" if self.sheets else "PlanSet") if self.scope == "all" else "StructurePlans"
        name = (f"{self.contract}_" if self.contract else "") + f"{what}_and_StdPlans_Linked.pdf"
        return os.path.join(self.out_dir, name)

    def build(self, make_check_sheet=True, add_index=False, extra=(), bake=True):
        """Make the PDF.  extra: plan numbers to include as well (ticked in the
        review of what won't be included).  add_index: put an index of what's
        in the PDF on the first page(s).  bake: bake the highlights into the
        pages (else they stay markups that can be moved or deleted)."""
        if self.plan is None:
            self.prepare()
        extra = [x for x in dict.fromkeys(extra or ()) if x]
        if extra != self.plan.extra:
            self.progress("Adding the plans you ticked", 0, 1)
            self.plan.set_extra(extra)
            added = [p for p in extra if p in self.plan.plans]
            if added:
                self.log(f"Added at your request: {', '.join(added)}")
            self.review = self._review_text()
        out = free_name(self.out_path())
        if out != self.out_path():
            self.log(f"{os.path.basename(self.out_path())} is open in another program, "
                     f"so this one is saved as {os.path.basename(out)}.")
        b = Builder(self.plan, log=self.log, progress=self.progress, index=add_index, bake=bake)
        info = b.run(out, self.contract)
        self.progress("Checking the links and highlights", 0, 1)
        res = check(out, info, log=self.log, progress=self.progress)
        res["warnings"] = info["warnings"]
        res["baked"] = bake
        res["out_path"] = out
        res["pages"] = len(info["PM"])
        res["details"] = info["details"]
        res["sheet_path"] = None
        if make_check_sheet:
            sheet = os.path.splitext(out)[0] + " - check sheet.pdf"
            sheet = free_name(sheet)
            header = [os.path.basename(out), ""]
            header += self.result_lines(res)
            header += ["", "After this summary come close-ups of every callout that was left out or not "
                       "counted (outlined in red), then of every highlight, in page order. Yellow: called out "
                       "on a structure sheet (or the detail it named); blue: called out by another standard plan"
                       + ("; green: added by you." if self.plan.g5 else "."),
                       "", "WHAT WAS INCLUDED AND WHY", ""] + self.review.split("\n")
            extra = []
            for it in self.plan.exceptions():
                idx = info["PM"].get(f"{it['key'][0]}|{it['key'][1]}")
                if idx is not None:
                    extra.append(dict(it, page=idx))
            check_sheet(out, info, sheet, header_lines=header, extra=extra, progress=self.progress)
            res["sheet_path"] = sheet
        self.result = res
        return res

    @staticmethod
    def result_lines(res):
        L = [f"{res['pages']} pages, {res['n_links']} links, {res['n_highlights']} highlights."]
        if res["problems"]:
            L.append("PROBLEMS FOUND BY THE CHECKS:")
            L += ["  - " + p for p in res["problems"]]
        else:
            L.append("Checks passed: every link is a plain page link to the right page, every callout "
                     "highlight sits on its plan number, " +
                     ("nothing is left unflattened." if res.get("baked", True) else
                      "and every highlight is a markup in its place, under the links."))
        if res["warnings"]:
            L.append("Couldn't do / had to guess:")
            L += ["  - " + w for w in res["warnings"]]
        for n in res["notes"]:
            L.append("Note: " + n)
        return L
