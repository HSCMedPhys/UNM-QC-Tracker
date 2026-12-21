"""Measurement tools for the phantom builder beyond plain ROIs.

Every tool is placed in mm from the phantom centre (x right, y down), like ROIs, and is rotated with the
phantom. Each returns a dict of named outputs; the builder turns chosen outputs into scored metrics.

    profile   line profile across a ramp, wedge or wire: FWHM / FWTM (x a factor, e.g. 0.1 for a 10:1 ramp),
              peak centre; with a second line, the crossed-ramp combination 2ab/(a+b)
    mtf       edge (slanted-edge, oversampled ESF) or wire (LSF) in a box: MTF50, MTF10, MTF at a frequency
    bars      bar / hole pattern groups: modulation per group and the finest group resolved
    lcd       low-contrast objects: CNR or Rose score per object, number seen
    geometry  pins found automatically: distances, angles; phantom diameters along chosen angles

These are standard methods, written plainly so a physicist can check them. They are validated on synthetic
images with known answers; compare against your usual method on real images before relying on them.
"""
from __future__ import annotations

import math

import numpy as np
from scipy import ndimage

TOOL_TYPES = {
    "profile": "Line profile (ramp, wedge, wire)",
    "mtf": "MTF (edge or wire)",
    "bars": "Bar / hole pattern groups",
    "lcd": "Low-contrast objects",
    "geometry": "Geometry (pins, diameters)",
}


class ToolError(ValueError):
    pass


# ------------------------------------------------------------------ placement helpers
def place(x, y, centre, spacing, angle_deg):
    a = math.radians(angle_deg)
    x, y = float(x), float(y)
    xr, yr = x * math.cos(a) - y * math.sin(a), x * math.sin(a) + y * math.cos(a)
    return centre[0] + yr / spacing[0], centre[1] + xr / spacing[1]


def sample_strip(img, p0, p1, width_px, spacing, step=0.5):
    """Average profile along p0 -> p1 (row, col pixels) over a strip width_px wide.
    Returns (positions in mm from p0, profile)."""
    dr, dc = p1[0] - p0[0], p1[1] - p0[1]
    length = math.hypot(dr, dc)
    if length < 2:
        raise ToolError("Line is too short")
    n = int(length / step) + 1
    u = np.array([dr, dc]) / length
    v = np.array([-u[1], u[0]])
    m = max(1, int(round(width_px / step)))
    t = np.linspace(0, length, n)
    s = (np.arange(m) - (m - 1) / 2) * step
    rr = p0[0] + t[:, None] * u[0] + s[None, :] * v[0]
    cc = p0[1] + t[:, None] * u[1] + s[None, :] * v[1]
    if rr.min() < 0 or cc.min() < 0 or rr.max() > img.shape[0] - 1 or cc.max() > img.shape[1] - 1:
        raise ToolError("Line runs off the image")
    vals = ndimage.map_coordinates(img, [rr.ravel(), cc.ravel()], order=1).reshape(n, m)
    mm_len = math.hypot(dr * spacing[0], dc * spacing[1])
    return np.linspace(0, mm_len, n), vals.mean(axis=1)


def width_at(xs, prof, frac=0.5, polarity=None):
    """Full width at `frac` of the peak above background (ends of the profile). Returns (width, centre, amp)."""
    k = max(2, len(prof) // 10)
    bg = float(np.median(np.r_[prof[:k], prof[-k:]]))
    d = prof - bg
    if polarity is None:
        polarity = 1 if d.max() >= -d.min() else -1
    d = d * polarity
    i = int(np.argmax(d))
    amp = float(d[i])
    if amp <= 0:
        raise ToolError("No peak found on the profile")
    level = frac * amp
    left = i
    while left > 0 and d[left] > level:
        left -= 1
    right = i
    while right < len(d) - 1 and d[right] > level:
        right += 1
    if d[left] > level or d[right] > level:
        raise ToolError("Peak runs off the end of the line; make the line longer")

    def cross(a, b):
        return xs[a] + (level - d[a]) * (xs[b] - xs[a]) / (d[b] - d[a])
    xl, xr = cross(left, left + 1), cross(right, right - 1)
    return xr - xl, (xl + xr) / 2, amp * polarity


# ------------------------------------------------------------------ profile
def tool_profile(img, t, centre, spacing, angle, ctx):
    factor = float(t.get("factor", 1.0) or 1.0)
    width_px = float(t.get("width", 2.0)) / ((spacing[0] + spacing[1]) / 2)
    pol = {"bright": 1, "dark": -1}.get(t.get("polarity"))
    out, lines, res = {}, [], []
    for suffix, k in (("", ("x1", "y1", "x2", "y2")), ("2", ("x3", "y3", "x4", "y4"))):
        if suffix and t.get("x3") in (None, ""):
            continue
        p0 = place(t[k[0]], t[k[1]], centre, spacing, angle)
        p1 = place(t[k[2]], t[k[3]], centre, spacing, angle)
        xs, prof = sample_strip(img, p0, p1, width_px, spacing)
        w50, c50, amp = width_at(xs, prof, 0.5, pol)
        w10, _, _ = width_at(xs, prof, 0.1, pol)
        res.append((w50 * factor, w10 * factor, (c50 - xs[-1] / 2) * factor, amp))
        lines.append((p0, p1))
    a = res[0]
    out.update({"fwhm": a[0], "fwtm": a[1], "centre": a[2], "peak": a[3]})
    if len(res) == 2:
        b = res[1]
        out.update({"fwhm_a": a[0], "fwhm_b": b[0],
                    "fwhm": 2 * a[0] * b[0] / (a[0] + b[0]) if a[0] + b[0] else None,
                    "centre_diff": a[2] - b[2], "length_diff": a[0] - b[0]})
    ctx["lines"] += lines
    return out


# ------------------------------------------------------------------ MTF
def _box(img, t, centre, spacing, angle):
    r, c = place(t["x"], t["y"], centre, spacing, angle)
    h, w = float(t.get("h", 20)) / spacing[0], float(t.get("w", 20)) / spacing[1]
    r0, r1 = int(round(r - h / 2)), int(round(r + h / 2))
    c0, c1 = int(round(c - w / 2)), int(round(c + w / 2))
    if r0 < 0 or c0 < 0 or r1 > img.shape[0] or c1 > img.shape[1] or r1 - r0 < 6 or c1 - c0 < 6:
        raise ToolError("Box is off the image or too small")
    return img[r0:r1, c0:c1].astype(float), (r, c, h, w)


def _mtf_from_lsf(lsf, dx_mm):
    lsf = lsf - np.median(np.r_[lsf[:3], lsf[-3:]])
    n = len(lsf)
    lsf = lsf * np.hanning(n)
    nfft = max(256, 1 << (int(n) - 1).bit_length() + 1)
    spec = np.abs(np.fft.rfft(lsf, nfft))
    if spec[0] <= 0:
        raise ToolError("Could not form the line spread function")
    return np.fft.rfftfreq(nfft, dx_mm), spec / spec[0]


def _freq_at(f, mtf, level):
    below = np.nonzero(mtf < level)[0]
    if len(below) == 0 or below[0] == 0:
        return None
    i = below[0]
    return float(f[i - 1] + (level - mtf[i - 1]) * (f[i] - f[i - 1]) / (mtf[i] - mtf[i - 1]))


def tool_mtf(img, t, centre, spacing, angle, ctx):
    sub, (r, c, h, w) = _box(img, t, centre, spacing, angle)
    mode = t.get("mode", "edge")
    if mode == "wire":
        sub = sub - np.median(np.r_[sub[0], sub[-1], sub[:, 0], sub[:, -1]])
        if abs(sub.min()) > abs(sub.max()):
            sub = -sub
        fx, mx = _mtf_from_lsf(sub.sum(axis=0), spacing[1])
        fy, my = _mtf_from_lsf(sub.sum(axis=1), spacing[0])
        f = fx
        mtf = (mx + np.interp(fx, fy, my)) / 2
    else:
        gy, gx = np.gradient(sub)
        vertical = np.abs(gx).sum() >= np.abs(gy).sum()
        a = sub if vertical else sub.T
        px = spacing[1] if vertical else spacing[0]
        d = np.abs(np.diff(ndimage.uniform_filter1d(a, 3, axis=0), axis=1))
        rows, pos = [], []
        for i, row in enumerate(d):                 # edge position per row: centroid near the steepest point
            j = int(np.argmax(row))
            lo, hi = max(0, j - 3), min(len(row), j + 4)
            wsum = row[lo:hi].sum()
            if wsum > 0:
                rows.append(i)
                pos.append(float((row[lo:hi] * (np.arange(lo, hi) + 0.5)).sum() / wsum))
        if len(rows) < 5:
            raise ToolError("No edge found in the box")
        slope, icpt = np.polyfit(rows, pos, 1)
        resid = np.array(pos) - np.polyval([slope, icpt], rows)
        keep = np.abs(resid) < 3 * max(resid.std(), 0.05)       # drop rows where noise won
        slope, icpt = np.polyfit(np.array(rows)[keep], np.array(pos)[keep], 1)
        rr, cc = np.mgrid[:a.shape[0], :a.shape[1]]
        dist = (cc - (slope * rr + icpt)) / math.sqrt(1 + slope ** 2)       # px across the edge
        binw = 0.25
        idx = np.round(dist / binw).astype(int)
        idx -= idx.min()
        cnt = np.bincount(idx.ravel())
        esf = np.bincount(idx.ravel(), a.ravel()) / np.maximum(cnt, 1)
        good = cnt > 0
        xs = np.arange(len(esf))
        esf = np.interp(xs, xs[good], esf[good])
        # keep the central part where every bin is well filled
        lo, hi = int(len(esf) * 0.1), int(len(esf) * 0.9)
        esf = esf[lo:hi]
        lsf = np.gradient(esf)
        if abs(lsf.min()) > abs(lsf.max()):
            lsf = -lsf
        # keep a window around the LSF peak (noise in the tails otherwise biases the MTF)
        k = int(np.argmax(lsf))
        above = np.nonzero(lsf >= lsf[k] / 2)[0]
        fw = max(1, above[-1] - above[0])
        half = int(max(6 / binw, 4 * fw))
        lsf = lsf[max(0, k - half): k + half + 1]
        f, mtf = _mtf_from_lsf(lsf, binw * px)
        edge_deg = math.degrees(math.atan(slope))
        if abs(edge_deg) < 1:
            ctx["notes"].append(f"{t.get('label') or t['key']}: edge is only {edge_deg:.1f} deg from the pixel grid; "
                                "2-8 deg gives reliable oversampling")
    nyq = 0.5 / min(spacing)
    keep = f <= (2 * nyq if mode != "wire" else nyq)
    f, mtf = f[keep], mtf[keep]
    out = {"mtf50": _freq_at(f, mtf, 0.5), "mtf10": _freq_at(f, mtf, 0.1), "nyquist": nyq}
    if t.get("at") not in (None, ""):
        out["mtf_at"] = float(np.interp(float(t["at"]), f, mtf))
    ctx["boxes"].append((r, c, h, w))
    ctx["curves"][t["key"]] = (f.tolist(), mtf.tolist())
    return out


# ------------------------------------------------------------------ bar / hole groups
def tool_bars(img, t, centre, spacing, angle, ctx):
    groups = t.get("groups") or []
    if not groups:
        raise ToolError("Add at least one group")
    ref = None
    if t.get("ref_a") and t.get("ref_b"):
        ma, mb = ctx["means"].get(t["ref_a"]), ctx["means"].get(t["ref_b"])
        if ma is None or mb is None:
            raise ToolError("Reference ROIs for the bar contrast are missing")
        ref = abs(ma - mb)
    amps = []
    pxm = (spacing[0] + spacing[1]) / 2
    for g in groups:
        w, h = float(g.get("w", 8)), float(g.get("h", 8))
        horizontal = g.get("orient", "x") == "x"            # profile runs along x: bars are vertical
        L, W = (w, h) if horizontal else (h, w)
        ang = angle + (0 if horizontal else 90)
        gx, gy = float(g["x"]), float(g["y"])
        a = math.radians(ang - angle)
        dx, dy = math.cos(a) * L / 2, math.sin(a) * L / 2
        p0 = place(gx - dx, gy - dy, centre, spacing, angle)
        p1 = place(gx + dx, gy + dy, centre, spacing, angle)
        xs, prof = sample_strip(img, p0, p1, W * 0.8 / pxm, spacing, step=0.25)
        k = max(1, int(len(prof) * 0.15))                        # skip the group's own borders
        xs, prof = xs[k:-k], prof[k:-k]
        prof = prof - np.polyval(np.polyfit(xs, prof, 1), xs)
        val = g.get("value")
        freq = None
        if val not in (None, "") and float(val) > 0:
            freq = float(val) if t.get("finer", "higher") != "lower" else 1.0 / (2 * float(val))
        if freq:
            # amplitude of the pattern's own frequency (ignores noise and other frequencies)
            ph = np.exp(-2j * math.pi * freq * xs)
            amps.append(2 * 2 * abs((prof * ph).mean()))           # peak-to-peak of the fundamental
        else:
            amps.append(2 * math.sqrt(2) * float(prof.std()))
        rr, cc = place(gx, gy, centre, spacing, angle)
        ctx["boxes"].append((rr, cc, h / spacing[0], w / spacing[1]))
    norm = ref if ref else max(amps)
    mods = [a / norm if norm else 0.0 for a in amps]
    thr = float(t.get("threshold", 0.2) or 0.2)
    out = {f"g{i + 1}": m for i, m in enumerate(mods)}
    values = [float(g.get("value")) if g.get("value") not in (None, "") else float(i + 1) for i, g in enumerate(groups)]
    finer_high = t.get("finer", "higher") != "lower"
    order = sorted(range(len(groups)), key=lambda i: values[i], reverse=not finer_high)   # coarse -> fine
    resolved, count = None, 0
    for i in order:
        if mods[i] < thr:
            break
        resolved, count = values[i], count + 1
    out["resolved"] = resolved
    out["groups_resolved"] = float(count)
    return out


# ------------------------------------------------------------------ low-contrast detectability
def tool_lcd(img, t, centre, spacing, angle, ctx):
    objs = t.get("objects") or []
    if not objs:
        raise ToolError("Add at least one object")
    pxm = (spacing[0] + spacing[1]) / 2
    rr, cc = np.ogrid[:img.shape[0], :img.shape[1]]
    method = t.get("method", "rose")
    thr = float(t.get("threshold", 5.0 if method == "rose" else 1.0) or 0)
    scores, seen = [], []
    for o in objs:
        r, c = place(o["x"], o["y"], centre, spacing, angle)
        if o.get("refine"):
            from .roi_phantom import refine
            r, c = refine(img, r, c, {"r": o.get("r", 3), "search": o.get("search", 2)}, spacing,
                          float(np.median(img[(rr - r) ** 2 + (cc - c) ** 2 <= (3 * float(o.get("r", 3)) / pxm) ** 2])))
        rad = float(o.get("r", 3)) / pxm
        d2 = (rr - r) ** 2 + (cc - c) ** 2
        inner = d2 <= (0.8 * rad) ** 2
        ring = (d2 >= (1.5 * rad) ** 2) & (d2 <= (2.5 * rad) ** 2)
        if inner.sum() < 3 or ring.sum() < 10:
            raise ToolError("Object is too small for the pixel size")
        mo, mb, sb = float(img[inner].mean()), float(img[ring].mean()), float(img[ring].std(ddof=1))
        cnr = abs(mo - mb) / sb if sb else 0.0
        s = cnr * math.sqrt(inner.sum()) if method == "rose" else cnr
        scores.append(s)
        seen.append(s >= thr)
        ctx["circles"].append((r, c, rad, s >= thr))
    out = {f"o{i + 1}": s for i, s in enumerate(scores)}
    if t.get("count", "consecutive") == "consecutive":
        n = 0
        for ok in seen:
            if not ok:
                break
            n += 1
    else:
        n = sum(seen)
    out["seen"] = float(n)
    return out


# ------------------------------------------------------------------ geometry
def _diameter(img, centre, spacing, angle_deg, ph_bright):
    a = math.radians(angle_deg)
    span = max(img.shape)
    u = np.array([math.sin(a) / spacing[0], math.cos(a) / spacing[1]])      # row, col per mm
    best = None
    for sign in (1, -1):
        pts = []
        for k in range(0, int(span * max(spacing)), 1):
            p = (centre[0] + sign * u[0] * k, centre[1] + sign * u[1] * k)
            m = 3 / min(spacing)                               # keep the 3 mm strip inside the image
            if not (m <= p[0] <= img.shape[0] - 1 - m and m <= p[1] <= img.shape[1] - 1 - m):
                break
            pts.append(p)
        if len(pts) < 10:
            raise ToolError("Phantom edge not found")
        p_end = pts[-1]
        xs, prof = sample_strip(img, centre, p_end, 3 / ((spacing[0] + spacing[1]) / 2), spacing, step=0.25)
        inside = float(np.median(prof[: max(5, len(prof) // 4)]))
        outside = float(np.median(prof[-max(5, len(prof) // 10):]))
        half = (inside + outside) / 2
        sgn = 1 if inside > outside else -1
        idx = np.nonzero((prof - half) * sgn < 0)[0]
        if len(idx) == 0:
            raise ToolError("Phantom edge not found")
        i = idx[0]
        x = xs[i - 1] + (half - prof[i - 1]) * (xs[i] - xs[i - 1]) / (prof[i] - prof[i - 1])
        best = (best or 0) + x
    return best


def tool_geometry(img, t, centre, spacing, angle, ctx):
    from .roi_phantom import refine
    pts = {}
    pxm = (spacing[0] + spacing[1]) / 2
    rr, cc = np.ogrid[:img.shape[0], :img.shape[1]]
    for p in t.get("points") or []:
        r, c = place(p["x"], p["y"], centre, spacing, angle)
        local = (rr - r) ** 2 + (cc - c) ** 2 <= (float(p.get("search", 4)) * 3 / pxm) ** 2
        bg = float(np.median(img[local])) if local.any() else 0.0
        r, c = refine(img, r, c, {"r": p.get("r", 1.5), "search": p.get("search", 4)}, spacing, bg)
        pts[p["key"]] = (r, c)
        ctx["points"].append((r, c, p["key"]))
    out = {}
    for pair in t.get("distances") or []:
        a, b = [s.strip() for s in str(pair).split("-")][:2]
        if a in pts and b in pts:
            (r1, c1), (r2, c2) = pts[a], pts[b]
            out[f"{a}_{b}"] = math.hypot((r1 - r2) * spacing[0], (c1 - c2) * spacing[1])
            ctx["lines"].append((pts[a], pts[b]))
    for tri in t.get("angles") or []:
        parts = [s.strip() for s in str(tri).split("-")]
        if len(parts) == 3 and all(p in pts for p in parts):
            (ra, ca), (rb, cb), (rc, ccc) = (pts[p] for p in parts)
            v1 = np.array([(ca - cb) * spacing[1], (ra - rb) * spacing[0]])
            v2 = np.array([(ccc - cb) * spacing[1], (rc - rb) * spacing[0]])
            cosv = float(v1 @ v2 / (np.linalg.norm(v1) * np.linalg.norm(v2)))
            out[f"ang_{parts[0]}_{parts[1]}_{parts[2]}"] = math.degrees(math.acos(max(-1, min(1, cosv))))
    for ang in t.get("diameters") or []:
        ang = float(ang)
        out[f"d{int(round(ang)) % 180}"] = _diameter(img, ctx["phantom_centre"], spacing, ang + angle, True)
    return out


TOOLS = {"profile": tool_profile, "mtf": tool_mtf, "bars": tool_bars, "lcd": tool_lcd, "geometry": tool_geometry}


def outputs_for(t: dict) -> list[str]:
    """Names a tool will produce, so measurements can be chosen before running it."""
    ty = t.get("type")
    if ty == "profile":
        return ["fwhm", "fwtm", "centre", "peak"] + (["fwhm_a", "fwhm_b", "centre_diff", "length_diff"] if t.get("x3") not in (None, "") else [])
    if ty == "mtf":
        return ["mtf50", "mtf10", "nyquist"] + (["mtf_at"] if t.get("at") not in (None, "") else [])
    if ty == "bars":
        return ["resolved", "groups_resolved"] + [f"g{i + 1}" for i in range(len(t.get("groups") or []))]
    if ty == "lcd":
        return ["seen"] + [f"o{i + 1}" for i in range(len(t.get("objects") or []))]
    if ty == "geometry":
        names = []
        for pair in t.get("distances") or []:
            names.append("_".join(s.strip() for s in str(pair).split("-")[:2]))
        for tri in t.get("angles") or []:
            names.append("ang_" + "_".join(s.strip() for s in str(tri).split("-")))
        names += [f"d{int(round(float(a))) % 180}" for a in t.get("diameters") or []]
        return names
    return []


def run_tools(img, tools, centre, spacing, angle, means, phantom_centre):
    ctx = {"lines": [], "boxes": [], "circles": [], "points": [], "notes": [], "curves": {}, "means": means,
           "phantom_centre": phantom_centre}
    outputs = {}
    for t in tools or []:
        fn = TOOLS.get(t.get("type"))
        if not fn:
            continue
        try:
            outputs[t["key"]] = fn(img, t, centre, spacing, angle, ctx)
        except (ToolError, KeyError, ValueError, ZeroDivisionError, IndexError) as exc:
            ctx["notes"].append(f"{t.get('label') or t['key']}: {exc}")
            outputs[t["key"]] = {}
    return outputs, ctx
