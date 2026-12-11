"""Plan callout bubbles on scanned sheets.

A sheet with a text layer gives the program its circles as drawings and its
text as text.  A scan gives neither: it's one picture, and OCR of the whole
sheet garbles the plan numbers inside bubbles because the circle runs into the
letters.  So on a scan the bubbles are found in the picture (a circle cut by
a horizontal line), the circle and the line are rubbed out, and the plan
number above the line and the detail below it are read on their own.

Plan numbers are read a few ways and the reading the program can confirm wins:
a plan in the Standard Plans book, on the Standard Plans List or among the
Revised Standard Plans.  set_known() gives it those numbers for the job.
"""
import itertools
import re
from collections import Counter

import numpy as np
import pymupdf as fitz

from .util import is_id, norm_id, ocr_array, page_key

ID_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-"
# Characters OCR mixes up in the plan numbers' CAD lettering.
LOOKALIKE = {"O": "0", "0": "O", "I": "1", "1": "I", "L": "1", "S": "5", "5": "S", "B": "8", "8": "B",
             "Z": "2", "2": "Z", "G": "6", "6": "B", "T": "7", "Y": "7", "E": "6", "Q": "0", "D": "0", "4": "A"}
_TH = np.linspace(0, 2 * np.pi, 48, endpoint=False)
_CT, _ST = np.cos(_TH), np.sin(_TH)

KNOWN = set()        # plan numbers the job can confirm (book, List, contract plans)
PREFERRED = set()    # the Standard Plans List
_CACHE = {}


def set_known(known, preferred):
    KNOWN.clear()
    KNOWN.update(known)
    PREFERRED.clear()
    PREFERRED.update(preferred)
    _CACHE.clear()


# --------------------------------------------------------- finding them --
def raster_bubbles(page):
    """Bubbles in the picture of a page: [dict(rect, div)] in displayed
    coordinates, `div` being the dividing line (x0, x1, y)."""
    W, H = page.rect.width, page.rect.height
    dpi = int(min(100, 3600 * 72 / max(W, H)))
    pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY, annots=False)
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w) < 128
    h, w = a.shape
    s = 72.0 / dpi
    # bubble sizes: 1.2 % to 6 % of the sheet width across, like the drawn ones
    rmin, rmax = 0.006 * W / s, 0.03 * W / s
    ad = a.copy()                                   # a pixel of slack all round
    ad[1:, :] |= a[:-1, :]
    ad[:-1, :] |= a[1:, :]
    t = ad.copy()
    ad[:, 1:] |= t[:, :-1]
    ad[:, :-1] |= t[:, 1:]
    z = np.zeros((h, 1), np.int8)
    d = np.diff(np.concatenate([z, a.astype(np.int8), z], axis=1), axis=1)
    ys, x0s = np.nonzero(d == 1)
    _, x1s = np.nonzero(d == -1)
    x1s = x1s - 1
    m = (x1s - x0s + 1) >= rmin                     # horizontal lines at least a bubble's radius long
    ys, x0s, x1s = ys[m], x0s[m], x1s[m]

    def ink(img, px, py):
        return img[np.clip(np.rint(py).astype(int), 0, h - 1), np.clip(np.rint(px).astype(int), 0, w - 1)]

    radii = np.arange(rmin, rmax + 0.01, 1.0)
    band = np.abs(_ST) > 0.5
    found = []
    off = 3
    for y, x0, x1 in zip(ys.tolist(), x0s.tolist(), x1s.tolist()):
        if y < off + 1 or y > h - off - 2:
            continue
        # where a curve crosses the line: ink just above and just below
        lo, hi = max(0, x0 - 3), min(w, x1 + 4)
        xs = np.nonzero(ad[y - off, lo:hi] & ad[y + off, lo:hi])[0]
        if not len(xs):
            continue
        xc = [lo + float(c.mean()) for c in np.split(xs, np.nonzero(np.diff(xs) > 2)[0] + 1)]
        hx, hy, hr = [], [], []
        for x in xc:                                # the circle's left or right end on the line
            hx += [x + radii, x - radii]
            hy += [np.full(len(radii), float(y))] * 2
            hr += [radii, radii]
        for xa, xb in zip(xc, xc[1:]):              # or a chord between two crossings
            half = (xb - xa) / 2
            if half < 0.8 * rmin:
                continue
            rs = radii[radii >= half - 1]
            dy = np.sqrt(np.maximum(rs * rs - half * half, 0))
            ok = dy <= 0.6 * rs
            rs, dy = rs[ok], dy[ok]
            for sgn in (1, -1):
                hx.append(np.full(len(rs), (xa + xb) / 2))
                hy.append(y + sgn * dy)
                hr.append(rs)
        cx, cy, rr = np.concatenate(hx), np.concatenate(hy), np.concatenate(hr)
        if not len(rr):
            continue
        cov = ink(ad, cx[:, None] + rr[:, None] * _CT, cy[:, None] + rr[:, None] * _ST).mean(axis=1)
        good = np.nonzero(cov >= 0.9)[0]
        for k in good[np.argsort(-cov[good])]:
            c, yc, r = cx[k], cy[k], rr[k]
            if any(abs(c - g[1]) < 0.5 * g[3] and abs(yc - g[2]) < 0.5 * g[3] for g in found):
                continue
            # a thin outline around mostly empty paper, not a bold symbol
            if (ink(a, c + 0.55 * r * _CT[band], yc + 0.55 * r * _ST[band]).mean() > 0.35
                    or ink(a, c + 0.8 * r * _CT, yc + 0.8 * r * _ST).mean() > 0.45
                    or ink(a, c + 1.2 * r * _CT, yc + 1.2 * r * _ST).mean() > 0.45):
                continue
            found.append((float(cov[k]), c, yc, r, y))
    found.sort(key=lambda f: -f[0])
    keep = []
    for f in found:
        if not any(abs(f[1] - g[1]) < 0.5 * g[3] and abs(f[2] - g[2]) < 0.5 * g[3] for g in keep):
            keep.append(f)
    out = []
    for _cov, c, yc, r, y in keep:
        half = np.sqrt(max(r * r - (y - yc) ** 2, 0))
        out.append(dict(rect=fitz.Rect((c - r) * s, (yc - r) * s, (c + r) * s, (yc + r) * s),
                        div=((c - half) * s, (c + half) * s, y * s)))
    return out


# --------------------------------------------------------- reading them --
def _parts(page, b, px=360):
    """The text above and below the dividing line as clean pictures, with the
    circle and the line rubbed out: dict(style -> [(image or None, displayed
    rect)] for above and below)."""
    R = fitz.Rect(b["rect"])
    zf = px / R.width
    clip = R + (-0.1 * R.width, -0.1 * R.width, 0.1 * R.width, 0.1 * R.width)
    pix = page.get_pixmap(clip=clip, matrix=fitz.Matrix(zf, zf), colorspace=fitz.csGRAY, annots=False)
    g0 = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w)
    hh, ww = g0.shape
    ink = g0 < 128
    cxp, cyp = ((R.x0 + R.x1) / 2 - clip.x0) * zf, ((R.y0 + R.y1) / 2 - clip.y0) * zf
    yy, xx = np.mgrid[0:hh, 0:ww]
    rad = np.hypot(xx - cxp, yy - cyp)
    # where the outline really is, and how thick: the radii with ink nearly all round
    r0 = px / 2
    th = np.linspace(0, 2 * np.pi, 180, endpoint=False)
    rhos = np.arange(0.85 * r0, 1.12 * r0, 0.5)
    prof = np.array([ink[np.clip(np.rint(cyp + rho * np.sin(th)).astype(int), 0, hh - 1),
                         np.clip(np.rint(cxp + rho * np.cos(th)).astype(int), 0, ww - 1)].mean() for rho in rhos])
    ring = rhos[prof >= 0.5 * prof.max()] if prof.max() > 0 else rhos[:0]
    r_in, r_out = (ring.min(), ring.max()) if len(ring) else (r0 - 3, r0 + 3)
    yd = (b["div"][2] - clip.y0) * zf
    lo = int(max(0, yd - 0.08 * px))
    out = {}
    for style in ("ring", "cut"):
        g = g0.copy()
        if style == "ring":                          # just the outline
            g[(rad >= r_in - 1.5) & (rad <= r_out + 1.5)] = 255
            g[rad > r_out + 1.5] = 255
        else:                                        # everything from the outline out
            g[rad > r_in - 1] = 255
        drows = np.nonzero((g[lo:int(yd + 0.08 * px)] < 128).mean(axis=1) > 0.5)[0]
        d0, d1 = (lo + drows.min(), lo + drows.max()) if len(drows) else (int(yd), int(yd))
        g[max(0, d0 - 2):d1 + 3] = 255               # the dividing line
        parts = []
        for ya, yb in ((0, max(0, d0 - 2)), (min(hh, d1 + 3), hh)):
            sub = g[ya:yb]
            m = sub < 128
            if m.sum() < 30:
                parts.append((None, None))
                continue
            r_, c_ = np.nonzero(m)
            y0, y1, x0, x1 = r_.min(), r_.max() + 1, c_.min(), c_.max() + 1
            rect = fitz.Rect(clip.x0 + x0 / zf, clip.y0 + (ya + y0) / zf, clip.x0 + x1 / zf, clip.y0 + (ya + y1) / zf)
            parts.append((sub[y0:y1, x0:x1], rect))
        out[style] = parts
    return out


def _bolder(img, k):
    if not k:
        return img
    m = img < 128
    o = m.copy()
    for dy, dx in itertools.product(range(-k, k + 1), repeat=2):
        o |= np.roll(np.roll(m, dy, 0), dx, 1)
    return np.where(o, 0, 255).astype(np.uint8)


def _ocr(img, psm):
    return ocr_array(np.pad(img, 16, constant_values=255), psm=psm, whitelist=ID_CHARS).strip()


def readings(raw, known=None):
    """Plan numbers an OCR reading could be, with how many characters had to
    change: look-alike characters swapped, or a first letter OCR dropped.
    Only numbers in `known` (if given), else any well-formed plan number."""
    t = re.sub(r"[^A-Z0-9-]", "", raw.upper()).strip("-")
    if len(t) < 2 or len(t) > 10:
        return {}
    forms = [(t, 0)]
    if t[0].isdigit() and "-" in t:                # "11-79" for B11-79
        firsts = sorted({k[0] for k in (PREFERRED or known or ())}) or ["B"]
        forms += [(L + t, 1) for L in firsts]
    out = {}
    for f, extra in forms:
        amb = [i for i, ch in enumerate(f) if ch in LOOKALIKE]
        for k in range(0, min(len(amb), 3) + 1):
            for idx in itertools.combinations(amb, k):
                s = list(f)
                for i in idx:
                    s[i] = LOOKALIKE[s[i]]
                c = norm_id("".join(s))
                if is_id(c) and (known is None or c in known):
                    cost = k + extra
                    if cost < out.get(c, 99):
                        out[c] = cost
    return out


_STD_WORD = re.compile(r"^(?:STANDARD|STD)$")
_PLAN_WORD = re.compile(r"^PLANS?$")
_GLUE = {"", "AND", "&", "OR", "THRU", "THROUGH", "TO"}


def repaired_words(lines):
    """The words of each OCR line [(displayed rect, text)], one list per
    line, with the plan numbers listed right after "Standard Plan(s)" read
    again the way the bubbles are: a first letter OCR dropped ("0-1" for
    B0-1) or a look-alike character put back, when that gives exactly one
    plan number the job knows.  Anything else is left as OCR read it.  A
    list can go on in the next piece of the row or on the row below."""
    lines = list(lines)
    if not KNOWN:
        return [list(l["words"]) for l in lines]
    out, still_open = [], []
    for l in lines:
        w, op = _repair_line(l["words"], False)
        out.append(w)
        still_open.append(op)
    rects = [fitz.Rect(l["d"]) if l.get("d") is not None else None for l in lines]
    for _ in range(3):                             # a list can run over a few pieces
        opened = [j for j, op in enumerate(still_open) if op and rects[j] is not None]
        changed = False
        for i, l in enumerate(lines):
            if rects[i] is None or not any(j != i and _follows(rects[j], rects[i]) for j in opened):
                continue
            w, op = _repair_line(l["words"], True)
            if w != out[i] or op != still_open[i]:
                out[i], still_open[i], changed = w, op, True
        if not changed:
            break
    return out


def _follows(a, b):
    """Whether a line at b could carry on one at a: further along the same
    row, or starting on the row just below it."""
    h = max(a.height, 1.0)
    over_y = min(a.y1, b.y1) - max(a.y0, b.y0)
    if over_y >= 0.6 * min(h, max(b.height, 1.0)) and -2 <= b.x0 - a.x1 <= 3 * h:
        return True
    return -0.3 * h <= b.y0 - a.y1 <= h and min(a.x1, b.x1) - max(a.x0, b.x0) > 0


def _repair_line(words, listing):
    """One line's words with the listed plan numbers put right; and whether
    the line ends still listing them."""
    words = list(words)
    prev = ""
    for k, (r, t) in enumerate(words):
        u = t.upper()
        bare = u.strip(".,;:()[]")
        if _PLAN_WORD.match(bare) and _STD_WORD.match(prev):
            listing = True
        elif listing:
            core = re.sub(r"[^A-Z0-9-]", "", u).strip("-")
            if bare in _GLUE or norm_id(core) in KNOWN:
                pass
            elif any(ch.isdigit() for ch in core) and len(core) <= 8 and not re.search(r"['\"]", t):
                got = readings(core, KNOWN)
                best = min(got.values(), default=99)
                top = [c for c, n in got.items() if n == best]
                if best <= 2 and len(top) == 1:
                    c = top[0]
                    r = fitz.Rect(r)
                    if len(c) > len(core):             # a first letter put back: widen the box over it
                        r = fitz.Rect(r.x0 - r.width / len(core), r.y0, r.x1, r.y1)
                    m = re.match(r"^(\W*).*?(\W*)$", t)
                    words[k] = (r, m.group(1) + c + m.group(2))
                else:
                    listing = False
            else:
                listing = False
            if u.endswith((";", ".", ":")):
                listing = False
        prev = bare
    return words, listing


def read_plan_number(images):
    """The plan number in a bubble's top part, read several ways.  Returns
    (number or None, every reading tried)."""
    tries = [("ring", 0, 7), ("ring", 1, 8), ("cut", 0, 7), ("ring", 2, 7)]
    raws, score, cost = [], Counter(), {}
    for style, k, psm in tries:
        img = images.get(style)
        if img is None:
            continue
        raw = _ocr(_bolder(img, k), psm)
        raws.append(raw)
        for c, n in readings(raw, KNOWN or None).items():
            score[c] += 1
            cost[c] = min(cost.get(c, 99), n)
        if score:
            best = max(score, key=lambda c: (score[c], c in PREFERRED, -cost[c]))
            if score[best] >= 2 or (cost[best] == 0 and best in PREFERRED):
                return best, raws
    if score:
        return max(score, key=lambda c: (score[c], c in PREFERRED, -cost[c])), raws
    # Not a number the job knows (it will be listed as left out): take a
    # well-formed reading at least two tries agree on.  Prefer one from a
    # family the job knows ("B11-62" next to B11-63, not "I-62"), then more
    # tries, more exact readings, and the longer number (OCR drops thin
    # characters more often than it adds them).  A number from a family the
    # job doesn't know has to be read exactly, twice.
    votes, exact = Counter(), Counter()
    for raw in raws:
        for c, n in readings(raw).items():
            if n <= 1:
                votes[c] += 1
                exact[c] += n == 0
    known_fams = {_family(k) for k in KNOWN}
    best = None
    for c in votes:
        known_fam = _family(c) in known_fams
        if votes[c] < 2 or (known_fams and not known_fam and exact[c] < 2):
            continue
        rank = (known_fam, votes[c], exact[c], len(c))
        if best is None or rank > best[0]:
            best = (rank, c)
    return (best[1] if best else None), raws


_ALL_TRIES = (("ring", 0, 7), ("ring", 1, 8), ("cut", 0, 7), ("ring", 2, 7),
              ("ring", 0, 8), ("cut", 1, 8), ("ring", 1, 7), ("cut", 2, 7))


def can_read_as(page, bub, pid):
    """Whether a bubble from bubbles_on() can be read as plan `pid`, trying
    every way there is.  For the checks: on a scan, a highlight is checked
    against what OCR can make of the bubble under it, not only against its
    best reading (the highlight itself can tip OCR to a look-alike)."""
    if bub.get("id") == pid:
        return True
    parts = _parts(page, bub)
    top = {s: parts[s][0][0] for s in parts}
    for style, k, psm in _ALL_TRIES:
        img = top.get(style)
        if img is not None and pid in readings(_ocr(_bolder(img, k), psm), {pid}):
            return True
    return False


def _family(pid):
    """The part of a plan number before its dash: "B11" for B11-62."""
    return pid.split("-")[0]


def read_detail(images):
    """The detail name in a bubble's lower part ("5-11", "B-1"), or ""."""
    got = []
    for style, k, psm in (("ring", 0, 7), ("ring", 1, 8)):
        img = images.get(style)
        if img is not None:
            t = re.sub(r"[^A-Z0-9-]", "", _ocr(_bolder(img, k), psm).upper()).strip("-")
            if t:
                got.append(t)
    if not got:
        return ""
    return Counter(got).most_common(1)[0][0]


def bubbles_on(page):
    """The plan bubbles on a scanned page, read: [dict(rect, div, id, id_rect,
    detail, detail_rect)], displayed coordinates.  Kept per page."""
    key = (page_key(page), len(KNOWN))
    if key in _CACHE:
        return _CACHE[key]
    out = []
    for b in raster_bubbles(page):
        parts = _parts(page, b)
        top = {s: parts[s][0][0] for s in parts}
        bottom = {s: parts[s][1][0] for s in parts}
        pid, _raws = read_plan_number(top)
        if not pid:
            continue
        det = read_detail(bottom)
        out.append(dict(rect=b["rect"], div=b["div"], id=pid, id_rect=parts["ring"][0][1] or parts["cut"][0][1],
                        detail=det, detail_rect=parts["ring"][1][1]))
    _CACHE[key] = out
    if len(_CACHE) > 64:
        _CACHE.pop(next(iter(_CACHE)))
    return out
