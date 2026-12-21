"""Configuration loading and validation."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_PATHS = ["config/qc_config.yaml", "config/qc_config.example.yaml"]


FREQ_DAYS = {"daily": 1, "weekly": 7, "monthly": 31, "quarterly": 92, "semiannual": 183, "annual": 366}
FREQUENCIES = ["daily", "weekly", "monthly", "quarterly", "semiannual", "annual", "on_demand"]
MODALITIES = {"CT": "CT", "MR": "MRI", "MG": "Mammography", "DX": "Radiography (DR/CR)", "RF": "Fluoroscopy / IR",
              "US": "Ultrasound", "USPROBE": "Ultrasound transducer", "NM": "Nuclear medicine / SPECT", "PT": "PET",
              "DISPLAY": "Reading monitor", "METER": "Survey meter / dose calibrator",
              "OTHER": "Other"}
TOLERANCE_FIELDS = ("nominal", "warn", "fail", "warn_low", "warn_high", "fail_low", "fail_high", "baseline", "previous")


@dataclass
class MetricDef:
    key: str
    label: str
    units: str = ""
    manual: bool = False
    nominal: float | None = None
    warn: float | None = None
    fail: float | None = None
    warn_low: float | None = None
    warn_high: float | None = None
    fail_low: float | None = None
    fail_high: float | None = None
    baseline: dict | None = None
    formula: str | None = None   # derived metric, e.g. "100 * (water_hu - air_hu) / 1000" (safe arithmetic only)
    required: bool | None = None  # automated metric must be measured (None: yes, unless it comes from the header)
    when: dict | None = None      # limits used instead in a context: {"3t": {...}, "low_field": {...}, "processed": {...}}
    previous: dict | None = None  # change since the previous result: {warn, fail, units: ppm | relative | abs}

    @property
    def scored(self) -> bool:
        return any(
            v is not None
            for v in (self.warn, self.fail, self.warn_low, self.warn_high,
                      self.fail_low, self.fail_high, self.baseline, self.previous)
        )

    @property
    def any_baseline(self) -> bool:
        """Uses a baseline in its main limits or in any context (3 T, processed image...)."""
        return bool(self.baseline) or any((alt or {}).get("baseline") for alt in (self.when or {}).values())

    def describe(self) -> str:
        """Human readable tolerance."""
        u = f" {self.units}" if self.units else ""
        if self.nominal is not None and (self.warn is not None or self.fail is not None):
            parts = [f"{self.nominal:g}"]
            if self.warn is not None:
                parts.append(f"warn ±{self.warn:g}")
            if self.fail is not None:
                parts.append(f"fail ±{self.fail:g}")
            return ", ".join(parts) + u
        bits = []
        if self.baseline:
            rel = self.baseline.get("relative", False)
            fmt = (lambda v: f"{v * 100:g}%") if rel else (lambda v: f"{v:g}{u}")
            sg = {"high": "+", "low": "−"}.get(self.baseline.get("side"), "±")
            s = "baseline"
            if self.baseline.get("warn") is not None:
                s += f", warn {sg}{fmt(self.baseline['warn'])}"
            if self.baseline.get("fail") is not None:
                s += f", fail {sg}{fmt(self.baseline['fail'])}"
            bits.append(s)
        if self.previous:
            pu = self.previous.get("units", "abs")
            fmtp = {"ppm": lambda v: f"{v:g} ppm", "relative": lambda v: f"{v * 100:g}%"}.get(pu, lambda v: f"{v:g}{u}")
            s = "change from previous result"
            if self.previous.get("warn") is not None:
                s += f", warn ±{fmtp(self.previous['warn'])}"
            if self.previous.get("fail") is not None:
                s += f", fail ±{fmtp(self.previous['fail'])}"
            bits.append(s)
        n_base = len(bits)
        if self.fail_low is not None:
            bits.append(f"fail < {self.fail_low:g}")
        if self.warn_low is not None:
            bits.append(f"warn < {self.warn_low:g}")
        if self.warn_high is not None:
            bits.append(f"warn > {self.warn_high:g}")
        if self.fail_high is not None:
            bits.append(f"fail > {self.fail_high:g}")
        if not bits:
            return "tracked only"
        return ", ".join(bits) + (u if len(bits) > n_base else "")


@dataclass
class ProtocolDef:
    id: str
    name: str
    modality: str
    analysis: str
    frequency: str = "daily"  # daily | weekly | monthly | quarterly | semiannual | annual | on_demand
    identify: dict[str, str] = field(default_factory=dict)
    # role name -> tag rules. Images of one study that match any role are analysed together
    # (e.g. MRI "axial" + "localizer", mammo "phantom" + "flat").
    images: dict[str, dict[str, str]] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, MetricDef] = field(default_factory=dict)
    # "study": one session per study.  "day": one session per scanner per day, so images sent
    # in separate studies (e.g. mammo phantom and acrylic flat-field) are combined.
    group_by: str = "study"
    kind: str = "image"               # image (analysed DICOM) | form (checklist built in the UI)
    items: list = field(default_factory=list)   # form items (test builder)
    description: str = ""

    @property
    def interval_days(self) -> int | None:
        return FREQ_DAYS.get(self.frequency)


@dataclass
class ScannerDef:
    id: str
    name: str
    modality: str
    location: str = ""
    match: dict[str, str] = field(default_factory=dict)
    protocols: list[str] = field(default_factory=list)
    # Days daily QC is required (scanner in clinical use), e.g. [mon, tue, wed, thu, fri].
    operating_days: list[str] = field(default_factory=list)
    site: str = "Main"
    active: bool = True
    checklists: list[str] = field(default_factory=list)  # built-in / builder tests assigned at first start
    survey_date: Any = None   # annual physics survey date; physicist sign-off years run from its anniversary


@dataclass
class AppConfig:
    path: Path
    site_name: str
    data_dir: Path
    receiver: dict
    web: dict
    alerts: dict
    scanners: dict[str, ScannerDef]
    protocols: dict[str, ProtocolDef]
    base_scanners: dict[str, ScannerDef] = field(default_factory=dict)
    base_protocols: dict[str, ProtocolDef] = field(default_factory=dict)
    plugins_dir: Path | None = None
    privacy: dict = field(default_factory=dict)
    support: dict = field(default_factory=dict)
    updates: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    @property
    def db_url(self) -> str:
        return os.environ.get("QC_DB_URL") or f"sqlite:///{self.data_dir / 'qc.sqlite3'}"

    @property
    def incoming_dir(self) -> Path:
        return self.data_dir / "incoming"

    @property
    def archive_dir(self) -> Path:
        return self.data_dir / "archive"

    @property
    def overlay_dir(self) -> Path:
        return self.data_dir / "overlays"


class ConfigError(ValueError):
    pass


def _metric(key: str, raw: dict) -> MetricDef:
    allowed = set(MetricDef.__dataclass_fields__) - {"key"}
    unknown = set(raw) - allowed
    if unknown:
        raise ConfigError(f"metric '{key}': unknown fields {sorted(unknown)}")
    return MetricDef(key=key, label=raw.get("label", key), **{k: v for k, v in raw.items() if k != "label"})


def load_config(path: str | os.PathLike | None = None) -> AppConfig:
    candidates = [path] if path else [os.environ.get("QC_CONFIG")] + DEFAULT_CONFIG_PATHS
    cfg_path = next((Path(p) for p in candidates if p and Path(p).exists()), None)
    if cfg_path is None:
        raise ConfigError("No configuration file found (looked for config/qc_config.yaml)")
    raw = yaml.safe_load(cfg_path.read_text()) or {}

    protocols: dict[str, ProtocolDef] = {}
    for pid, p in (raw.get("protocols") or {}).items():
        metrics = {k: _metric(k, v or {}) for k, v in (p.get("metrics") or {}).items()}
        protocols[pid] = ProtocolDef(
            id=pid,
            name=p.get("name", pid),
            modality=p["modality"],
            analysis=p["analysis"],
            frequency=p.get("frequency", "daily"),
            identify=p.get("identify") or {},
            images=p.get("images") or {"main": p.get("identify") or {}},
            params=p.get("params") or {},
            metrics=metrics,
            group_by=p.get("group_by", "study"),
        )

    scanners: dict[str, ScannerDef] = {}
    for s in raw.get("scanners") or []:
        sd = ScannerDef(
            id=s["id"], name=s.get("name", s["id"]), modality=s["modality"],
            location=s.get("location", ""), match=s.get("match") or {},
            protocols=s.get("protocols") or [],
            operating_days=[str(d) for d in (s.get("operating_days") or [])],
            site=s.get("site", "Main"),
            checklists=s.get("checklists") or [],
        )
        for pid in sd.protocols:
            if pid not in protocols:
                raise ConfigError(f"scanner '{sd.id}' references unknown protocol '{pid}'")
        if sd.id in scanners:
            raise ConfigError(f"duplicate scanner id '{sd.id}'")
        scanners[sd.id] = sd

    # derived metrics: formulas may only use the protocol's other metric keys
    from .catalog import eval_formula, formula_names
    for p in protocols.values():
        for m in p.metrics.values():
            if m.formula:
                try:
                    unknown = formula_names(m.formula) - set(p.metrics)
                    eval_formula(m.formula, {k: 1.0 for k in p.metrics})
                except (SyntaxError, ValueError) as exc:
                    raise ConfigError(f"{p.id}.{m.key}: bad formula ({exc})") from exc
                if unknown:
                    raise ConfigError(f"{p.id}.{m.key}: formula uses unknown metrics {sorted(unknown)}")
                m.manual = False

    # Validate regexes early so a typo does not surface at 3 am.
    for obj in list(scanners.values()) + list(protocols.values()):
        rule_sets = [obj.match] if isinstance(obj, ScannerDef) else [obj.identify, *obj.images.values()]
        for tag, pattern in ((t, p) for rules in rule_sets for t, p in rules.items()):
            try:
                re.compile(str(pattern))
            except re.error as exc:
                raise ConfigError(f"bad regex for {obj.id}.{tag}: {exc}") from exc

    data_dir = Path(os.environ.get("QC_DATA_DIR") or raw.get("data_dir", "data"))
    if not data_dir.is_absolute():
        data_dir = (cfg_path.parent.parent / data_dir).resolve()

    receiver = {"enabled": True, "ae_title": "QCTRACK", "port": 11112,
                "allowed_calling_aets": [], "series_settle_seconds": 20}
    receiver.update(raw.get("receiver") or {})
    web = {"host": "0.0.0.0", "port": 8000, "users": [], "session_hours": 8, "idle_minutes": 30,
           "secure_cookies": False, "max_failed_logins": 5, "lockout_minutes": 15}
    web.update(raw.get("web") or {})
    plugins_dir = raw.get("plugins_dir")
    for k, v in (web.get("status_colors") or {}).items():
        if k not in ("pass", "warn", "fail") or not re.fullmatch(r"#[0-9a-fA-F]{3,8}", str(v)):
            raise ConfigError(f"web.status_colors.{k}: use pass/warn/fail with a #hex colour")

    cfg = AppConfig(
        path=cfg_path,
        site_name=raw.get("site_name", "Radiology QC"),
        data_dir=data_dir,
        receiver=receiver,
        web=web,
        alerts=raw.get("alerts") or {},
        scanners=scanners,
        protocols=protocols,
        privacy=raw.get("privacy") or {},
        support=raw.get("support") or {},
        updates=raw.get("updates") or {},
        raw=raw,
    )
    # keep the file-defined versions so the catalog can rebuild after UI changes
    import copy
    cfg.plugins_dir = Path(plugins_dir) if plugins_dir else None
    cfg.base_scanners = copy.deepcopy(scanners)
    cfg.base_protocols = copy.deepcopy(protocols)
    return cfg
