"""Merge file configuration with what admins changed in the UI.

The config file defines DICOM receiver settings, image-analysis protocols and the scanners PACS
sends to. Everything else lives in the database and is editable in the browser:
equipment inventory (any modality), checklist/form tests built with the test builder, and
limit overrides for image-analysis metrics. `reload()` rebuilds `cfg.scanners` / `cfg.protocols`
from both sources; it is called at start-up and after every UI change.
"""
from __future__ import annotations

import ast
import copy
import operator
import re
import threading
from pathlib import Path

import yaml

from .config import FREQUENCIES, TOLERANCE_FIELDS, AppConfig, MetricDef, ProtocolDef, ScannerDef
from .db import Equipment, ParamOverride, PhantomDesign, TestTemplate, ToleranceOverride, now_local

ITEM_TYPES = {"number": "Number", "passfail": "Pass / fail", "choice": "Choice (recorded, not scored)",
              "text": "Text / comment", "calc": "Calculated from other items"}
_lock = threading.Lock()


# ------------------------------------------------------------------ safe formula evaluation
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Pow: operator.pow, ast.USub: operator.neg, ast.UAdd: operator.pos}
_FUNCS = {"min": min, "max": max, "abs": abs, "round": round}


def eval_formula(expr: str, values: dict[str, float | None]) -> float | None:
    """Evaluate arithmetic like '100 * repeats / total' using item keys. No other Python allowed."""
    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.Name):
            v = values.get(node.id)
            if v is None:
                raise KeyError(node.id)
            return v
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.operand))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS:
            return _FUNCS[node.func.id](*[ev(a) for a in node.args])
        raise ValueError("formula may only use numbers, item keys, + - * / ** and min/max/abs/round")
    try:
        return float(ev(ast.parse(expr, mode="eval")))
    except (KeyError, ZeroDivisionError):
        return None


def formula_names(expr: str) -> set[str]:
    return {n.id for n in ast.walk(ast.parse(expr, mode="eval")) if isinstance(n, ast.Name)} - set(_FUNCS)


# ------------------------------------------------------------------ test builder items
def slug(text: str, prefix: str = "") -> str:
    s = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:50] or "item"
    return prefix + s


def validate_items(items: list[dict]) -> list[str]:
    errors, keys = [], set()
    if not items:
        errors.append("A test needs at least one item")
    for i, it in enumerate(items, start=1):
        k = it.get("key") or ""
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,49}", k):
            errors.append(f"Item {i}: key '{k}' must be lower-case letters, digits or _")
        if k in keys:
            errors.append(f"Item {i}: duplicate key '{k}'")
        keys.add(k)
        if it.get("type") not in ITEM_TYPES:
            errors.append(f"Item {i}: unknown type {it.get('type')!r}")
        if not it.get("label"):
            errors.append(f"Item {i}: label is required")
        for f in TOLERANCE_FIELDS:
            if f not in ("baseline", "previous") and it.get(f) not in (None, ""):
                try:
                    float(it[f])
                except (TypeError, ValueError):
                    errors.append(f"Item {i}: {f} must be a number")
    for i, it in enumerate(items, start=1):
        if it.get("type") == "calc":
            try:
                missing = formula_names(it.get("formula") or "") - keys
                eval_formula(it.get("formula") or "0", {k: 1.0 for k in keys})
                if missing:
                    errors.append(f"Item {i}: formula uses unknown keys {sorted(missing)}")
            except (SyntaxError, ValueError) as exc:
                errors.append(f"Item {i}: bad formula ({exc})")
    return errors


def item_metric(it: dict) -> MetricDef | None:
    if it["type"] in ("text", "choice"):
        return None
    tol = {f: float(it[f]) for f in TOLERANCE_FIELDS if f not in ("baseline", "previous") and it.get(f) not in (None, "")}
    if it["type"] == "passfail":
        tol = {"fail_low": 1.0}  # 1 = pass, 0 = fail
    m = MetricDef(key=it["key"], label=it["label"], units=it.get("units") or "",
                  manual=it["type"] != "calc", **tol)
    return m


def template_protocol(t: TestTemplate) -> ProtocolDef:
    metrics = {}
    for it in t.items:
        m = item_metric(it)
        if m:
            metrics[m.key] = m
    return ProtocolDef(id=t.id, name=t.name, modality=t.modality, analysis="form", frequency=t.frequency,
                       identify={}, images={}, params={}, metrics=metrics, kind="form",
                       items=copy.deepcopy(t.items), description=t.description or "")


MODALITY_TAGS = {"DX": "^(DX|CR)$", "RF": "^(RF|XA)$", "NM": "^(NM|ST)$", "PT": "^PT$"}
LIMIT_FIELDS = ("nominal", "warn", "fail", "warn_low", "warn_high", "fail_low", "fail_high")


def design_params(d: PhantomDesign) -> dict:
    return {"design": {"name": d.name, "rois": copy.deepcopy(d.rois or []), "tools": copy.deepcopy(d.tools or []), "measures": copy.deepcopy(d.measures or []),
                       "slice": d.slice or "middle", "instance": d.instance, "anchor": d.anchor or "phantom",
                       "bright": d.bright, "max_rotation": d.max_rotation if d.max_rotation is not None else 10.0,
                       "ref_means": list(d.ref_means or []), "version": d.version or 1}}


def design_protocol(d: PhantomDesign) -> ProtocolDef:
    """A phantom-builder design as an image-analysis protocol (analysis 'roi_phantom')."""
    metrics = {}
    for ms in d.measures or []:
        lim = ms.get("limits") or {}
        tol = {f: float(lim[f]) for f in LIMIT_FIELDS if lim.get(f) not in (None, "")}
        m = MetricDef(key=ms["key"], label=ms.get("label") or ms["key"], units=ms.get("units") or "", **tol)
        if lim.get("baseline"):
            m.baseline = dict(lim["baseline"])
        if lim.get("previous"):
            m.previous = dict(lim["previous"])
        metrics[m.key] = m
    identify = {k: v for k, v in (d.identify or {}).items() if v}
    return ProtocolDef(id=d.id, name=d.name, modality=d.modality, analysis="roi_phantom", frequency=d.frequency,
                       identify=identify, images={"main": {"Modality": MODALITY_TAGS.get(d.modality, f"^{re.escape(d.modality)}$")}},
                       params=design_params(d), metrics=metrics, kind="image", description=d.description or "")


def apply_override(m: MetricDef, tol: dict) -> None:
    for f in TOLERANCE_FIELDS:
        setattr(m, f, None)
    for f, v in tol.items():
        if f in TOLERANCE_FIELDS:
            setattr(m, f, v)


# ------------------------------------------------------------------ built-in tests
def seed_builtin_tests(db, path: Path) -> int:
    if not path.exists():
        return 0
    raw = yaml.safe_load(path.read_text()) or {}
    n = 0
    for tid, t in raw.items():
        if db.get(TestTemplate, tid):
            continue  # never overwrite what the site has edited
        errors = validate_items(t["items"])
        if errors:
            raise ValueError(f"built-in test {tid}: {errors}")
        db.add(TestTemplate(id=tid, name=t["name"], modality=t["modality"], frequency=t["frequency"],
                            description=t.get("description"), items=t["items"], builtin=True,
                            updated_by="built-in"))
        n += 1
    return n


# ------------------------------------------------------------------ reload
def reload(cfg: AppConfig, Session) -> None:
    with _lock, Session() as db:
        builtin = cfg.path.parent / "builtin_tests.yaml"
        if not builtin.exists():
            builtin = Path(__file__).resolve().parents[1] / "config" / "builtin_tests.yaml"
        seed_builtin_tests(db, builtin)
        from .expiry import seed_requirements
        seed_requirements(db)
        db.flush()
        # 1. sync config scanners into the inventory
        for s in cfg.base_scanners.values():
            e = db.get(Equipment, s.id)
            if e is None:
                db.add(Equipment(id=s.id, name=s.name, modality=s.modality, site=s.site or "Main",
                                 location=s.location, from_config=True, operating_days=s.operating_days or None,
                                 tests=[t for t in s.checklists if db.get(TestTemplate, t)] or None))
            else:
                e.from_config = True
                e.name, e.modality = s.name, s.modality
        db.commit()

        # 2. protocols: file-defined + overrides + test-builder templates
        protocols = copy.deepcopy(cfg.base_protocols)
        designs = db.query(PhantomDesign).all()
        for d in designs:
            if d.id not in protocols:
                protocols[d.id] = design_protocol(d)
        for po in db.query(ParamOverride).all():
            p = protocols.get(po.protocol_id)
            if p is not None:
                p.params = {**(p.params or {}), po.key: po.value}
        for o in db.query(ToleranceOverride).all():
            p = protocols.get(o.protocol_id)
            if p and o.metric_key in p.metrics:
                apply_override(p.metrics[o.metric_key], o.tolerance)
        templates = db.query(TestTemplate).all()
        for t in templates:
            protocols[t.id] = template_protocol(t)
        active_templates = {t.id for t in templates if t.active} | {d.id for d in designs if d.active}
        built = {x.id for x in templates} | {d.id for d in designs}

        # 3. equipment
        scanners: dict[str, ScannerDef] = {}
        for e in db.query(Equipment).all():
            base = cfg.base_scanners.get(e.id)
            tests = list(base.protocols) if base else []
            tests += [t for t in (e.tests or []) if t in protocols and t not in tests and
                      (t not in built or t in active_templates)]
            sd = ScannerDef(id=e.id, name=e.name, modality=e.modality, location=e.location or "",
                            match=(base.match if base else (e.match or {})), protocols=tests,
                            operating_days=e.operating_days or (base.operating_days if base else []),
                            site=e.site or "Main")
            sd.active = bool(e.active)
            sd.survey_date = e.survey_date.date() if e.survey_date else None
            scanners[e.id] = sd
        cfg.protocols.clear()
        cfg.protocols.update(protocols)
        cfg.scanners.clear()
        cfg.scanners.update(dict(sorted(scanners.items(), key=lambda kv: (kv[1].site, kv[1].modality, kv[1].name))))


def sites(cfg: AppConfig) -> list[str]:
    return sorted({s.site for s in cfg.scanners.values()})
