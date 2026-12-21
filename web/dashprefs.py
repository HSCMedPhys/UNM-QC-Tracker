"""Per-person dashboard layouts.

Each user keeps one or more named *views* (for example "CT" and "IR / fluoro").  A view chooses:

* which modalities and machines it covers (empty = everything),
* which panels appear, and in what order,
* pinned charts: one measurement's trend on one machine, or one measurement compared across machines,
* the chart period and whether machines show as cards or a compact table.

Views are stored as JSON on the user's own row, so nothing leaves the server and an administrator never has to
set them up.  Presets give a quick starting point that the person can then change.
"""
from __future__ import annotations

import copy

from fastapi import Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..config import MODALITIES
from ..db import User
from . import tiles

PANELS = {
    "custom": ("My tiles", "Number and chart tiles you built yourself (Customize > Build a tile)"),
    "tiles": ("Summary tiles", "Counts of results awaiting review, drifts, statistical signals, overdue tests and signatures"),
    "todo": ("To do today", "Tests that are due or overdue, with an Enter button for checklists"),
    "today": ("Today's results", "Everything received since midnight"),
    "pinned": ("Pinned charts", "Trend and comparison charts you pinned"),
    "latest": ("Latest numbers", "Each machine's most recent measured values in one table"),
    "forecasts": ("Trending toward a limit", "Straight-line drift expected to reach a limit within 3 weeks"),
    "signals": ("Unusual for that machine", "Control-chart rule breaks in the last 7 days"),
    "review": ("Awaiting review", "Warnings, failures and errors not yet signed off"),
    "pending": ("Waiting for my signature", "Last completed review period you have not signed (annual for physicists by default)"),
    "expiring": ("Expiring or overdue", "Credentials, CE, experience, aprons and documents"),
    "machines": ("Machine status", "Every machine in this view with its tests and due dates"),
    "recent": ("Latest received", "The 15 most recent results"),
}

ROLE_PANELS = {
    "physicist": ["tiles", "custom", "pinned", "forecasts", "signals", "review", "pending", "machines", "expiring", "recent"],
    "admin": ["tiles", "custom", "pinned", "forecasts", "signals", "review", "pending", "machines", "expiring", "recent"],
    "tech": ["todo", "custom", "today", "pinned", "pending", "machines", "expiring", "recent"],
}
OTHER_PANELS = ["custom", "pinned", "pending", "review", "machines", "expiring", "recent"]

PRESETS = {
    "role": {"label": "Default for my role", "modalities": []},
    "ct": {"label": "CT physicist", "modalities": ["CT"], "role": "physicist", "latest": True},
    "mr": {"label": "MRI physicist", "modalities": ["MR"], "role": "physicist", "latest": True},
    "mg": {"label": "Mammography physicist", "modalities": ["MG", "DISPLAY"], "role": "physicist", "latest": True},
    "ir": {"label": "IR / fluoroscopy physicist", "modalities": ["RF", "DX"], "role": "physicist", "latest": True},
    "nm": {"label": "Nuclear medicine / PET physicist", "modalities": ["NM", "PT", "METER"], "role": "physicist",
           "latest": True},
    "tech": {"label": "Technologist (my machines only)", "modalities": [], "role": "tech"},
}
MAX_VIEWS, MAX_PINS, MAX_TILES = 8, 24, 24
DAYS = (30, 90, 180, 365)


def _panels_for(role: str, latest: bool = False) -> list[list]:
    on = list(ROLE_PANELS.get(role, OTHER_PANELS))
    if latest and "latest" not in on:
        on.insert(on.index("pinned") + 1 if "pinned" in on else 0, "latest")
    return [[k, True] for k in on] + [[k, False] for k in PANELS if k not in on]


def new_view(role: str, name: str = "My dashboard", preset: str = "role") -> dict:
    p = PRESETS.get(preset, PRESETS["role"])
    return {"name": name or p["label"], "modalities": list(p.get("modalities", [])), "scanners": [],
            "panels": _panels_for(p.get("role", role), p.get("latest", False)), "pinned": [], "tiles": [],
            "days": 90, "machines": "cards"}


def _clean_view(v: dict, role: str) -> dict:
    base = new_view(role)
    out = {**base, **{k: v[k] for k in base if k in v}}
    seen, panels = set(), []
    for item in out.get("panels") or []:
        if isinstance(item, (list, tuple)) and len(item) == 2 and item[0] in PANELS and item[0] not in seen:
            panels.append([item[0], bool(item[1])])
            seen.add(item[0])
    panels += [[k, False] for k in PANELS if k not in seen]     # panels added in later versions start hidden
    out["panels"] = panels
    out["days"] = int(out["days"]) if str(out.get("days")).isdigit() and int(out["days"]) in DAYS else 90
    out["machines"] = out["machines"] if out.get("machines") in ("cards", "compact", "hidden") else "cards"
    out["pinned"] = [p for p in out.get("pinned") or [] if isinstance(p, dict) and p.get("kind") in ("trend", "compare")]
    out["tiles"] = [t for t in out.get("tiles") or [] if isinstance(t, dict) and t.get("kind") in tiles.KINDS][:MAX_TILES]
    return out


def load(user) -> dict:
    """The user's views, always valid (a default view is made on first use)."""
    raw = copy.deepcopy(user.prefs) if isinstance(getattr(user, "prefs", None), dict) else {}
    views = [_clean_view(v, user.role) for v in raw.get("views") or [] if isinstance(v, dict)][:MAX_VIEWS]
    if not views:
        views = [new_view(user.role)]
    active = raw.get("active", 0)
    active = active if isinstance(active, int) and 0 <= active < len(views) else 0
    return {"views": views, "active": active}


def visible(view: dict) -> list[str]:
    return [k for k, on in view["panels"] if on]


def in_view(view: dict, scanner) -> bool:
    if view["scanners"]:
        return scanner.id in view["scanners"]
    if view["modalities"]:
        return scanner.modality in view["modalities"]
    return True


def describe(view: dict, cfg) -> str:
    if view["scanners"]:
        names = [cfg.scanners[s].name for s in view["scanners"] if s in cfg.scanners]
        return ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")
    if view["modalities"]:
        return ", ".join(MODALITIES.get(m, m) for m in view["modalities"])
    return ""


def _passfail(p) -> set:
    return {i.get("key") for i in (getattr(p, "items", None) or []) if isinstance(i, dict) and i.get("type") == "passfail"}


def register(app, h) -> None:
    cfg, Session, render, require = h.cfg, h.Session, h.render, h.require

    def save(u, prefs: dict) -> None:
        with Session() as db:
            row = db.get(User, u.id)
            merged = {**(row.prefs if isinstance(row.prefs, dict) else {}), **prefs}  # keep alerts / searches
            row.prefs = merged
            db.commit()
        u.prefs = merged

    def _index(prefs, view) -> int:
        try:
            i = int(view)
        except (TypeError, ValueError):
            return prefs["active"]
        if not 0 <= i < len(prefs["views"]):
            raise HTTPException(404, "No such dashboard view")
        return i

    def options():
        scanners = [s for s in cfg.scanners.values() if s.active]
        mods = sorted({s.modality for s in scanners}, key=lambda m: list(MODALITIES).index(m) if m in MODALITIES else 99)
        trends = []
        for s in scanners:
            for pid in s.protocols:
                p = cfg.protocols[pid]
                for k, m in p.metrics.items():
                    if k not in _passfail(p):
                        trends.append({"scanner": s, "protocol": p, "key": k, "metric": m})
        return scanners, mods, trends

    def _comparable(view=None):
        groups = {}
        for s in cfg.scanners.values():
            if not s.active or (view and not in_view(view, s)):
                continue
            for pid in s.protocols:
                p = cfg.protocols[pid]
                fam = p.analysis if p.kind == "image" else p.id
                for k, m in p.metrics.items():
                    if k in _passfail(p):
                        continue
                    g = groups.setdefault(f"{fam}:{k}", {"label": f"{m.label} ({m.units})" if m.units else m.label,
                                                          "scanners": set()})
                    g["scanners"].add(s.id)
        return {k: v for k, v in groups.items() if len(v["scanners"]) > 1}

    def page(request, u, prefs, i, msg=None):
        scanners, mods, trends = options()
        v = prefs["views"][i]
        return render(request, "dashboard_customize.html", user=u, prefs=prefs, i=i, view=v, panels=PANELS,
                      stat_kinds=tiles.STAT_KINDS, chart_kinds=tiles.CHART_KINDS, needs_metric=tiles.NEEDS_METRIC,
                      metric_choices=tiles.metric_choices(cfg, [s for s in scanners if in_view(v, s)] or scanners),
                      tile_title=lambda t: tiles.default_title(t, cfg), MAX_TILES=MAX_TILES,
                      scanners=scanners, mods=mods, trends=[t for t in trends if in_view(v, t["scanner"])],
                      comparable=_comparable(v), presets=PRESETS, days_options=DAYS, msg=msg,
                      MAX_VIEWS=MAX_VIEWS, MAX_PINS=MAX_PINS)

    @app.get("/dashboard/customize", response_class=HTMLResponse)
    def customize_page(request: Request, view: int | None = None, msg: str = ""):
        u = require(request)
        prefs = load(u)
        return page(request, u, prefs, _index(prefs, view), msg or None)

    @app.post("/dashboard/customize")
    async def customize_save(request: Request):
        u = require(request)
        form = await request.form()
        prefs = load(u)
        i = _index(prefs, form.get("view"))
        v = prefs["views"][i]
        v["name"] = (form.get("name") or "").strip()[:40] or v["name"]
        v["modalities"] = [m for m in form.getlist("modalities") if m in MODALITIES]
        v["scanners"] = [s for s in form.getlist("scanners") if s in cfg.scanners]
        order = []
        for n, (k, _) in enumerate(v["panels"]):
            try:
                pos = float(form.get(f"order_{k}") or n + 1)
            except ValueError:
                pos = n + 1
            order.append((pos, n, k, form.get(f"show_{k}") == "1"))
        v["panels"] = [[k, on] for _, _, k, on in sorted(order)]
        d = form.get("days")
        v["days"] = int(d) if d and d.isdigit() and int(d) in DAYS else v["days"]
        v["machines"] = form.get("machines") if form.get("machines") in ("cards", "compact", "hidden") else "cards"
        prefs["active"] = i
        save(u, prefs)
        return RedirectResponse(f"/dashboard/customize?view={i}&msg=Saved", status_code=303)

    @app.post("/dashboard/views/new")
    def view_new(request: Request, name: str = Form(""), preset: str = Form("role")):
        u = require(request)
        prefs = load(u)
        if len(prefs["views"]) >= MAX_VIEWS:
            raise HTTPException(400, f"At most {MAX_VIEWS} views")
        prefs["views"].append(new_view(u.role, name.strip()[:40], preset))
        prefs["active"] = len(prefs["views"]) - 1
        _auto_pins(prefs["views"][-1], preset)
        save(u, prefs)
        return RedirectResponse(f"/dashboard/customize?view={prefs['active']}&msg=View+added", status_code=303)

    def _auto_pins(v, preset):
        """A modality preset starts with the first two measured values of each machine's first image test."""
        if preset in ("role", "tech") or not v["modalities"]:
            return
        _, _, trends = options()
        per = {}
        for t in trends:
            if in_view(v, t["scanner"]) and t["protocol"].kind == "image":
                first = per.setdefault(t["scanner"].id, {"pid": t["protocol"].id, "n": 0})
                if first["pid"] == t["protocol"].id and first["n"] < 2 and len(v["pinned"]) < 8:
                    v["pinned"].append({"kind": "trend", "scanner": t["scanner"].id, "protocol": t["protocol"].id,
                                        "metric": t["key"]})
                    first["n"] += 1

    @app.post("/dashboard/views/{i}/preset")
    def view_preset(request: Request, i: int, preset: str = Form(...)):
        u = require(request)
        prefs = load(u)
        i = _index(prefs, i)
        old = prefs["views"][i]
        v = new_view(u.role, old["name"], preset)
        v["pinned"] = old["pinned"]
        if not v["pinned"]:
            _auto_pins(v, preset)
        prefs["views"][i] = v
        save(u, prefs)
        return RedirectResponse(f"/dashboard/customize?view={i}&msg=Preset+applied", status_code=303)

    @app.post("/dashboard/views/{i}/delete")
    def view_delete(request: Request, i: int):
        u = require(request)
        prefs = load(u)
        i = _index(prefs, i)
        prefs["views"].pop(i)
        prefs["active"] = 0
        save(u, prefs)
        return RedirectResponse("/dashboard/customize?msg=View+removed", status_code=303)

    @app.post("/dashboard/pin")
    def pin(request: Request, kind: str = Form("trend"), scanner: str = Form(""), protocol: str = Form(""),
            metric: str = Form(""), view: str = Form(""), back: str = Form(""), pick: str = Form("")):
        u = require(request)
        if pick.count("|") == 2:                       # "scanner|protocol|metric" from the Customize page
            scanner, protocol, metric = pick.split("|")
        prefs = load(u)
        i = _index(prefs, view if view != "" else None)
        v = prefs["views"][i]
        if kind == "trend":
            p = cfg.protocols.get(protocol)
            if scanner not in cfg.scanners or not p or metric not in p.metrics:
                raise HTTPException(404, "Unknown measurement")
            item = {"kind": "trend", "scanner": scanner, "protocol": protocol, "metric": metric}
        elif kind == "compare":
            if metric not in _comparable():
                raise HTTPException(404, "Nothing to compare for that measurement")
            item = {"kind": "compare", "metric": metric}
        else:
            raise HTTPException(400, "Unknown chart type")
        if item not in v["pinned"]:
            if len(v["pinned"]) >= MAX_PINS:
                raise HTTPException(400, f"At most {MAX_PINS} pinned charts per view")
            v["pinned"].append(item)
            if "pinned" not in visible(v):
                v["panels"] = [[k, True if k == "pinned" else on] for k, on in v["panels"]]
        save(u, prefs)
        dest = back if back.startswith("/") and not back.startswith("//") else f"/dashboard/customize?view={i}"
        sep = "&" if "?" in dest else "?"
        return RedirectResponse(f"{dest}{sep}msg=Pinned+to+{v['name'].replace(' ', '+')}", status_code=303)

    @app.post("/dashboard/pins/{i}/{n}")
    def pin_edit(request: Request, i: int, n: int, action: str = Form(...)):
        u = require(request)
        prefs = load(u)
        i = _index(prefs, i)
        pins = prefs["views"][i]["pinned"]
        if not 0 <= n < len(pins):
            raise HTTPException(404)
        if action == "remove":
            pins.pop(n)
        elif action == "up" and n > 0:
            pins[n - 1], pins[n] = pins[n], pins[n - 1]
        elif action == "down" and n < len(pins) - 1:
            pins[n + 1], pins[n] = pins[n], pins[n + 1]
        save(u, prefs)
        return RedirectResponse(f"/dashboard/customize?view={i}#pins", status_code=303)

    @app.post("/dashboard/tiles/new")
    async def tile_new(request: Request):
        u = require(request)
        form = await request.form()
        prefs = load(u)
        i = _index(prefs, form.get("view"))
        v = prefs["views"][i]
        spec = tiles.clean({"kind": form.get("kind"), "title": form.get("title"), "days": form.get("days"),
                            "modalities": form.getlist("t_modalities"), "scanners": form.getlist("t_scanners"),
                            "metric": form.get("metric"), "status": form.get("status"), "size": form.get("size")}, cfg)
        if spec is None:
            raise HTTPException(400, "Choose a tile type, and a measurement for measurement tiles")
        if len(v["tiles"]) >= MAX_TILES:
            raise HTTPException(400, f"At most {MAX_TILES} tiles per view")
        v["tiles"].append(spec)
        if "custom" not in visible(v):
            v["panels"] = [["custom", True]] + [[k, on] for k, on in v["panels"] if k != "custom"]
        save(u, prefs)
        return RedirectResponse(f"/dashboard/customize?view={i}&msg=Tile+added#tiles", status_code=303)

    @app.post("/dashboard/tiles/{i}/{n}")
    def tile_edit(request: Request, i: int, n: int, action: str = Form(...)):
        u = require(request)
        prefs = load(u)
        i = _index(prefs, i)
        ts = prefs["views"][i]["tiles"]
        if not 0 <= n < len(ts):
            raise HTTPException(404)
        if action == "remove":
            ts.pop(n)
        elif action == "up" and n > 0:
            ts[n - 1], ts[n] = ts[n], ts[n - 1]
        elif action == "down" and n < len(ts) - 1:
            ts[n + 1], ts[n] = ts[n], ts[n + 1]
        elif action == "size":
            ts[n]["size"] = "normal" if ts[n].get("size") == "wide" else "wide"
        save(u, prefs)
        return RedirectResponse(f"/dashboard/customize?view={i}#tiles", status_code=303)

    h.dash_comparable = _comparable
