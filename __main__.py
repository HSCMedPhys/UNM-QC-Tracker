"""Command line entry point.

  python -m qcapp serve              run the DICOM receiver + web dashboard
  python -m qcapp process <folder>   analyse a folder of DICOM files once
  python -m qcapp hash-password      create a password hash for the config
  python -m qcapp demo               load ~60 days of synthetic QC data
  python -m qcapp check-config       validate the configuration file
  python -m qcapp digest             list expired / expiring credentials, contracts, documents
"""
from __future__ import annotations

import argparse
import getpass
import logging
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from .config import load_config
from .db import make_engine, make_sessionmaker
from .pipeline import Pipeline


def build(config_path=None):
    cfg = load_config(config_path)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    engine = make_engine(cfg.db_url)
    Session = make_sessionmaker(engine)
    return cfg, Session, Pipeline(cfg, Session)


def cmd_serve(args):
    import uvicorn
    from .receiver import Receiver
    from .web.app import create_app

    cfg, Session, pipeline = build(args.config)
    from . import support
    support.setup_logging(cfg)
    receiver = None
    if cfg.receiver.get("enabled", True) and not args.no_receiver:
        receiver = Receiver(cfg, pipeline)
        receiver.start()
    app = create_app(cfg, Session, pipeline)
    from . import notices
    notices.start(cfg, Session)   # reminders, manager summaries, monthly report, escalation, digest
    try:
        tls = cfg.web.get("tls") or {}
        uvicorn.run(app, host=args.host or cfg.web["host"], port=args.port or int(cfg.web["port"]),
                    ssl_certfile=tls.get("cert") if tls.get("enabled") else None,
                    ssl_keyfile=tls.get("key") if tls.get("enabled") else None,
                    server_header=False, proxy_headers=False)
    finally:
        if receiver:
            receiver.stop()


def cmd_process(args):
    cfg, Session, pipeline = build(args.config)
    ids = pipeline.process_folder(Path(args.folder), source="upload", move=False)
    print(f"Created/updated sessions: {ids}")


def cmd_hash(args):
    from .security import hash_password
    pw = getpass.getpass("Password: ")
    if pw != getpass.getpass("Again: "):
        sys.exit("Passwords do not match")
    print(hash_password(pw))


def cmd_check(args):
    cfg = load_config(args.config)
    print(f"OK: {cfg.path}")
    print(f"  data dir : {cfg.data_dir}")
    print(f"  receiver : AE {cfg.receiver['ae_title']} port {cfg.receiver['port']}")
    for s in cfg.scanners.values():
        print(f"  scanner  : {s.id:8} {s.name}  -> {', '.join(s.protocols)}")


def cmd_digest(args):
    from . import expiry
    cfg, Session, _ = build(args.config)
    with Session() as db:
        items = expiry.upcoming(db, cfg, int(cfg.alerts.get("expiry_warn_days", 60)))
    print(expiry.digest_text(cfg, items)[1])
    if expiry.send_digest(cfg, Session):
        print("(e-mailed)")


def cmd_demo(args):
    """Generate synthetic history so the dashboard can be explored."""
    import numpy as np
    from . import synthetic as syn
    from .db import QCSession

    cfg, Session, pipeline = build(args.config)
    rng = np.random.default_rng(1)
    today = datetime.now().replace(hour=7, minute=30, second=0, microsecond=0)
    days = args.days
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for d in range(days, -1, -1):
            when = today - timedelta(days=d)
            if "ct1" in cfg.scanners:
                drift = 0.0 if d > 12 else (12 - d) * 0.7   # slow water drift -> warn then fail
                ds = syn.ct_water(when, water_hu=rng.normal(0.5, 0.8) + drift, noise=rng.normal(4.2, 0.04),
                                  edge_offset=rng.normal(1.0, 0.6), seed=d)
                pipeline.process_folder(_w(ds, tmp / f"ct{d}"), source="dicom")
            if "mr1" in cfg.scanners and d % 7 == 0:
                ds = syn.mr_acr(when, nonuniformity=0.03 + (0.15 if d == 14 else 0), noise=rng.normal(10, 0.12),
                                freq_mhz=63.8765 + rng.normal(0, 0.000012) + (0.00013 if d <= 21 else 0), seed=d,
                                transmit_gain=int(rng.normal(120, 1.5)), psf_mm=0.0,
                                centre_offset_mm=(0.5, 0.5, 0))
                ds += syn.mr_localizer(when, study_uid=ds[0].StudyInstanceUID, seed=d,
                                       si_offset_mm=6.5 if d == 7 else rng.normal(0, 1.0),
                                       ap_offset_mm=rng.normal(-2, 1.0))
                pipeline.process_folder(_w(ds, tmp / f"mr{d}"), source="dicom")
            if "mr2" in cfg.scanners and d % 7 == 3:
                ds = syn.mr_acr(when, station="MR2", phantom="small", fov_mm=120, psf_mm=0.0, seed=d,
                                centre_offset_mm=(0.5, 0.5, 0), noise=rng.normal(10, 0.12),
                                transmit_gain=int(rng.normal(95, 1)))
                ds += syn.mr_localizer(when, station="MR2", study_uid=ds[0].StudyInstanceUID, seed=d,
                                       length_mm=100, diameter_mm=100, si_offset_mm=rng.normal(0, 1))
                pipeline.process_folder(_w(ds, tmp / f"mr2_{d}"), source="dicom")
            if "mg1" in cfg.scanners and d % 7 == 0:
                ds = syn.mammo_acr(when, mas=rng.normal(80, 2), disk_contrast=0.04 if d == 28 else 0.05, noise=rng.normal(25, 0.6), seed=d)
                ds += syn.mammo_flat(when.replace(minute=40), seed=d, dust=(d == 21))
                pipeline.process_folder(_w(ds, tmp / f"mg{d}"), source="dicom")
            if "ct2" in cfg.scanners and d % 30 == 4:
                ds = syn.ct_acr(when, station="CT2", noise=rng.normal(5.5, 0.1), seed=d,
                                bone_hu=955 + rng.normal(0, 4), ctdivol=round(rng.normal(14, 0.3), 1))
                pipeline.process_folder(_w(ds, tmp / f"ct2a{d}"), source="dicom")
            if "ct2" in cfg.scanners and d % 30 == 9:
                ds = syn.catphan(when.replace(hour=8), station="CT2", series_desc="Catphan 600", seed=d,
                                 noise=rng.normal(4.0, 0.08))
                pipeline.process_folder(_w(ds, tmp / f"ct2c{d}"), source="dicom")
            if "nm1" in cfg.scanners and when.weekday() < 5:
                ds = syn.nm_flood(when.replace(hour=7, minute=10), station="NM1", counts_per_pixel=1500, seed=d,
                                  hot_spot=0.12 if d == 17 else 0.0)
                pipeline.process_folder(_w(ds, tmp / f"nm{d}"), source="dicom")
            if "dr1" in cfg.scanners and d % 7 == 1:
                ds = syn.dx_flat(when.replace(hour=7, minute=5), station="DR1", seed=d, dust=(d == 8),
                                 noise=rng.normal(30, 0.5))
                pipeline.process_folder(_w(ds, tmp / f"dr{d}"), source="dicom")
            if "pet1" in cfg.scanners and when.weekday() < 5:
                ds = syn.pet_uniform(when.replace(hour=6, minute=40), station="PET1", seed=d,
                                     suv_error=(0.12 if d == 25 else (0.0035 * (14 - d) + rng.normal(0, 0.006)) if d < 14 else rng.normal(0, 0.012)))
                pipeline.process_folder(_w(ds, tmp / f"pet{d}"), source="dicom")
            if "nm1" in cfg.scanners and when.weekday() == 0:
                ds = syn.nm_bars(when.replace(hour=7, minute=20), station="NM1", seed=d,
                                 fwhm_mm=rng.normal(3.8, 0.1))
                pipeline.process_folder(_w(ds, tmp / f"bars{d}"), source="dicom")
            if d >= days - 7:
                # the first session of each protocol becomes its baseline
                _baseline_first(cfg, Session, pipeline)
        with Session() as db:
            from .db import ServiceEvent
            bad = db.query(QCSession).filter_by(scanner_id="mr1", status="fail").first()
            if bad:
                db.add(ServiceEvent(scanner_id="mr1", kind="fault", session_id=bad.id, opened_by="demo",
                                    opened_at=bad.when + timedelta(hours=1),
                                    description="PIU below limit on weekly ACR. Vendor called.",
                                    resolved_at=bad.when + timedelta(days=1), resolved_by="demo",
                                    resolution="RF coil element replaced; repeat QC passed."))
                bad.reviewed_by, bad.reviewed_at = "Pat Physicist, MS, DABR", bad.when + timedelta(days=1)
                bad.locked = True
                bad.review_comment = "Coil repaired, see service log."
                db.commit()
        _demo_program(cfg, Session, pipeline, today, days, rng)
        _demo_phantom(cfg, Session, pipeline, today, days, rng, tmp)
        _demo_feature_phantom(cfg, Session, pipeline, today, days, rng, tmp)
        # one series that will not match anything, to show the inbox
        ds = syn.ct_water(today, station="CT9-NEW", seed=99)
        pipeline.process_folder(_w(ds, tmp / "unmatched"), source="dicom")
    from .db import User
    from .security import hash_password
    demo_pw = "Demo-pass-2026"
    with Session() as db:
        for uname, full, cred, role in (("admin", "Demo Admin", None, "admin"),
                                         ("tech", "Taylor Tech", "RT(R)(CT)", "tech"),
                                         ("doctor", "Dana Doctor", "MD", "physician"),
                                         ("physicist", "Pat Physicist", "MS, DABR", "physicist")):
            if not db.query(User).filter_by(username=uname).first():
                db.add(User(username=uname, full_name=full, credentials=cred, role=role,
                            password_hash=hash_password(demo_pw)))
        db.commit()
        # sign the month before last for every scanner (tech + physicist); last month stays pending
        from . import records
        mstart, mend = records.period_bounds("month", (today.replace(day=1) - timedelta(days=40)).date())
        tech, phys = db.query(User).filter_by(username="tech").one(), db.query(User).filter_by(username="physicist").one()
        for sid in cfg.scanners:
            if not records.active_reviews(db, sid, "month", mstart):
                records.sign_period(db, cfg, tech, sid, "month", mstart, mend, "tech", "Weekly QC reviewed")
                records.sign_period(db, cfg, phys, sid, "month", mstart, mend, "physicist", "Reviewed, no concerns")
        if "mg1" in cfg.scanners:
            doc_ = db.query(User).filter_by(username="doctor").one()
            for st, en in records.previous_periods("quarter", 3, today.date())[1:]:
                if not [r for r in records.active_reviews(db, "mg1", "quarter", st) if r.signer_role == "physician"]:
                    records.sign_period(db, cfg, doc_, "mg1", "quarter", st, en, "physician",
                                        "Quarterly MQSA/EQUIP review of QC and clinical image quality")
        # validation examples: CT daily water signed off after 3 comparisons; MRI ACR in progress
        from .db import ValidationRecord
        from .web.validation import agreement_limit as _agree
        if db.query(ValidationRecord).count() == 0:
            for sid_, pid_, n_, sign in (("ct1", "ct_daily_water", 3, True), ("mr1", "mr_weekly_acr", 1, False)):
                ss = (db.query(QCSession).filter_by(scanner_id=sid_, protocol_id=pid_, voided=False)
                      .order_by(QCSession.id).limit(n_).all())
                for x in ss:
                    for m in x.measurements:
                        if m.value is not None and not cfg.protocols[pid_].metrics[m.metric_key].manual \
                                and cfg.protocols[pid_].metrics[m.metric_key].scored and "header" not in cfg.protocols[pid_].metrics[m.metric_key].label \
                                and m.metric_key != "center_frequency_hz":
                            db.add(ValidationRecord(scanner_id=sid_, protocol_id=pid_, session_id=x.id, kind="value",
                                                    metric_key=m.metric_key, auto_value=m.value,
                                                    manual_value=m.value + float(rng.normal(0, 0.3)) * _agree(cfg.protocols[pid_].metrics[m.metric_key], m.value),
                                                    note="ImageJ ROIs", by="Pat Physicist, MS, DABR", at=x.when + timedelta(days=1)))
                    db.add(ValidationRecord(scanner_id=sid_, protocol_id=pid_, session_id=x.id, kind="overlay",
                                            by="Pat Physicist, MS, DABR", at=x.when + timedelta(days=1)))
                if sign:
                    db.add(ValidationRecord(scanner_id=sid_, protocol_id=pid_, kind="signoff", by="Pat Physicist, MS, DABR",
                                            note="Compared 3 sessions with manual ImageJ ROIs; all within agreement limits; "
                                                 "overlays correct. Accepted for clinical use.", at=ss[-1].when + timedelta(days=2)))
        # example personal dashboards: the physicist has an "All machines" view plus CT and mammography views
        from .web import dashprefs
        if not phys.prefs:
            views = [dashprefs.new_view("physicist", "All machines")]
            views[0]["pinned"] = [{"kind": "compare", "metric": "mri_acr:piu_percent"}]
            ct = dashprefs.new_view("physicist", "CT", "ct")
            ct["pinned"] = [{"kind": "trend", "scanner": "ct1", "protocol": "ct_daily_water", "metric": "water_hu"},
                            {"kind": "trend", "scanner": "ct1", "protocol": "ct_daily_water", "metric": "noise_sd"},
                            {"kind": "trend", "scanner": "ct2", "protocol": "ct_acr_phantom", "metric": "water_hu"}]
            mg = dashprefs.new_view("physicist", "Mammography", "mg")
            mg["pinned"] = [{"kind": "trend", "scanner": "mg1", "protocol": "mg_weekly_acr", "metric": k}
                            for k in list(cfg.protocols["mg_weekly_acr"].metrics)[:3]] if "mg_weekly_acr" in cfg.protocols else []
            mg["machines"] = "compact"
            T = lambda kind, **kw: {"kind": kind, "title": kw.pop("title", ""), "modalities": kw.pop("modalities", []),
                                    "scanners": kw.pop("scanners", []), "days": kw.pop("days", 90),
                                    "metric": kw.pop("metric", ""), "status": kw.pop("status", "fail"),
                                    "size": kw.pop("size", "normal")}
            views[0]["tiles"] = [T("results", title="Failures, last 30 days", days=30), T("pass_rate", days=30),
                                 T("overdue"), T("open_faults"),
                                 T("status_bar", title="Results per machine, last 90 days", size="wide"),
                                 T("status_mix"), T("compliance", title="Scheduled QC performed, last 90 days", size="wide"),
                                 T("fix_time", days=365)]
            ct["tiles"] = [T("results", title="CT failures, last 90 days"), T("pass_rate"),
                           T("latest", metric="ct_water:water_hu", title="Water CT number now"),
                           T("pass_rate_trend", title="Weekly pass rate", size="wide"),
                           T("histogram", metric="ct_water:water_hu", title="Water CT number spread")]
            mg["tiles"] = [T("latest", metric="mammo_acr:snr"), T("latest", metric="mammo_acr:cnr"),
                           T("histogram", metric="mammo_acr:cnr", days=365)]
            views += [v for v in (ct, mg)]
            phys.prefs = {"views": views, "active": 0}
            tv = dashprefs.new_view("tech", "My dashboard")
            tv["tiles"] = [T("overdue", title="Due or overdue now"), T("results", status="all", days=7, title="Results this week"),
                           T("results", status="fail", days=7, title="Failures this week")]
            tech.prefs = {"views": [tv], "active": 0}
        _demo_workflow(cfg, db, phys, tech, today)
        db.commit()
        print(f"Demo data loaded: {db.query(QCSession).count()} sessions in {cfg.data_dir}")
        print(f"Demo logins (password {demo_pw}): admin, tech, doctor, physicist. DEMO ONLY - delete data/ before real use.")


def _demo_phantom(cfg, Session, pipeline, today, days, rng, tmp):
    """Phantom-builder example: a made-up vendor CT phantom on CT2, scanned weekly."""
    from . import catalog
    from . import synthetic as syn
    from .db import Equipment, PhantomDesign
    from .web.phantoms import store_reference
    if "ct2" not in cfg.scanners:
        return
    with Session() as db:
        if db.get(PhantomDesign, "ph_vendor_ct_qc"):
            return
        rois = [{"key": "bone", "label": "Bone", "shape": "circle", "x": 0, "y": -60, "r": 6, "refine": True, "search": 3},
                {"key": "acrylic", "label": "Acrylic", "shape": "circle", "x": 60, "y": 0, "r": 6, "refine": True, "search": 3},
                {"key": "poly", "label": "Polyethylene", "shape": "circle", "x": 0, "y": 60, "r": 6, "refine": True, "search": 3},
                {"key": "air", "label": "Air", "shape": "circle", "x": -60, "y": 0, "r": 6, "refine": True, "search": 3},
                {"key": "bg", "label": "Background", "shape": "circle", "x": 0, "y": 0, "r": 15, "refine": False},
                {"key": "pin", "label": "Pin", "shape": "circle", "x": 40, "y": 0, "r": 1.5, "refine": True, "search": 3},
                {"key": "top", "label": "Top", "shape": "rect", "x": 0, "y": -85, "w": 10, "h": 10, "refine": False},
                {"key": "bottom", "label": "Bottom", "shape": "rect", "x": 0, "y": 85, "w": 10, "h": 10, "refine": False}]
        measures = [
            {"key": "bone_hu", "label": "Bone insert CT number", "type": "mean", "a": "bone", "units": "HU",
             "limits": {"nominal": 950, "warn": 20, "fail": 40}},
            {"key": "acrylic_hu", "label": "Acrylic insert CT number", "type": "mean", "a": "acrylic", "units": "HU",
             "limits": {"nominal": 120, "warn": 10, "fail": 20}},
            {"key": "air_hu", "label": "Air insert CT number", "type": "mean", "a": "air", "units": "HU",
             "limits": {"nominal": -1000, "warn": 10, "fail": 20}},
            {"key": "bg_hu", "label": "Background CT number", "type": "mean", "a": "bg", "units": "HU",
             "limits": {"nominal": 0, "warn": 4, "fail": 7}},
            {"key": "noise", "label": "Noise (SD of background)", "type": "sd", "a": "bg", "units": "HU",
             "limits": {"warn_high": 6.0, "fail_high": 7.5}},
            {"key": "acrylic_cnr", "label": "Acrylic CNR", "type": "cnr", "a": "acrylic", "b": "bg",
             "limits": {"warn_low": 18, "fail_low": 15}},
            {"key": "uniformity", "label": "Uniformity (largest edge - centre)", "type": "max_deviation",
             "rois": ["top", "bottom"], "b": "bg", "units": "HU", "limits": {"warn_high": 4, "fail_high": 5}},
            {"key": "span", "label": "Bone to polyethylene distance", "type": "distance", "a": "bone", "b": "poly",
             "units": "mm", "limits": {"nominal": 120, "warn": 1, "fail": 2}},
            {"key": "diameter", "label": "Phantom diameter", "type": "diameter", "units": "mm",
             "limits": {"nominal": 200, "warn": 2, "fail": 4}}]
        d = PhantomDesign(id="ph_vendor_ct_qc", name="Vendor CT QC phantom (example)", modality="CT", frequency="weekly",
                          description="Example of a vendor phantom set up in the browser (synthetic images)",
                          identify={"SeriesDescription": "vendor qc"}, slice="middle", anchor="phantom",
                          max_rotation=10.0, rois=rois, measures=measures, version=1, updated_by="physicist",
                          updated_at=today - timedelta(days=days + 1))
        store_reference(cfg, d, syn.vendor_phantom(today - timedelta(days=days + 1), station="CT2", seed=500))
        db.add(d)
        e = db.get(Equipment, "ct2")
        e.tests = (e.tests or []) + ["ph_vendor_ct_qc"]
        db.commit()
    catalog.reload(cfg, Session)
    for k, d in enumerate(range(days, -1, -7)):
        when = (today - timedelta(days=d)).replace(hour=8, minute=5)
        noise = 5.0 + (0.12 * (10 - d / 7) if d < 70 else 0)          # tube ageing: noise creeps up
        ds = syn.vendor_phantom(when, station="CT2", seed=700 + k, noise=float(noise),
                                rotation=float(rng.normal(0, 2.5)), shift_mm=(float(rng.normal(0, 4)), float(rng.normal(0, 4))))
        pipeline.process_folder(_w(ds, tmp / f"vend{d}"), source="dicom")


def _demo_feature_phantom(cfg, Session, pipeline, today, days, rng, tmp):
    """Phantom-builder tools example: a made-up multi-test MR phantom on MR2 (slice thickness from crossed
    ramps, edge MTF, bar groups, low-contrast objects and pin geometry), scanned weekly."""
    from . import catalog
    from . import synthetic as syn
    from .db import Equipment, PhantomDesign
    from .web.phantoms import store_reference
    if "mr2" not in cfg.scanners:
        return
    F = syn.FEATURE
    with Session() as db:
        if db.get(PhantomDesign, "ph_vendor_mr_tools"):
            return
        tools = [
            {"key": "thk", "label": "Slice thickness ramps", "type": "profile", "x1": -40, "y1": -55, "x2": 40, "y2": -55,
             "x3": -40, "y3": -45, "x4": 40, "y4": -45, "width": 2, "factor": 0.1},
            {"key": "mtf", "label": "Edge MTF", "type": "mtf", "mode": "edge", "x": 35, "y": 0, "w": 12, "h": 20},
            {"key": "res", "label": "Bar groups", "type": "bars", "threshold": 0.2,
             "groups": [{"x": x, "y": y, "w": 8, "h": 8, "value": f, "orient": "x"} for x, y, f in F["bars"]]},
            {"key": "lcd", "label": "Low-contrast discs", "type": "lcd", "method": "rose", "threshold": 5,
             "count": "consecutive", "objects": [{"x": x, "y": y, "r": 3} for x, y, _ in F["lcd"]]},
            {"key": "geo", "label": "Pins and diameters", "type": "geometry",
             "points": [{"key": k, "x": v[0], "y": v[1], "search": 4} for k, v in F["pins"].items()],
             "distances": ["a-b", "a-c"], "angles": ["b-a-c"], "diameters": [0, 90]}]
        measures = [
            {"key": "slice_thk", "label": "Slice thickness", "type": "tool", "tool": "thk", "output": "fwhm", "units": "mm",
             "limits": {"nominal": 5, "warn": 0.5, "fail": 0.7}},
            {"key": "mtf50", "label": "MTF50", "type": "tool", "tool": "mtf", "output": "mtf50", "units": "lp/mm",
             "limits": {"warn_low": 0.65, "fail_low": 0.55}},
            {"key": "mtf10", "label": "MTF10", "type": "tool", "tool": "mtf", "output": "mtf10", "units": "lp/mm"},
            {"key": "bars", "label": "Finest bar group resolved", "type": "tool", "tool": "res", "output": "resolved",
             "units": "lp/mm", "limits": {"fail_low": 1.0}},
            {"key": "lcd", "label": "Low-contrast discs seen", "type": "tool", "tool": "lcd", "output": "seen",
             "limits": {"warn_low": 4, "fail_low": 3}},
            {"key": "pins_ab", "label": "Pin a-b distance", "type": "tool", "tool": "geo", "output": "a_b", "units": "mm",
             "limits": {"nominal": 60, "warn": 1, "fail": 2}},
            {"key": "pin_angle", "label": "Pin angle b-a-c", "type": "tool", "tool": "geo", "output": "ang_b_a_c", "units": "deg",
             "limits": {"nominal": 90, "warn": 0.5, "fail": 1}},
            {"key": "diam_lr", "label": "Diameter left-right", "type": "tool", "tool": "geo", "output": "d0", "units": "mm",
             "limits": {"nominal": 180, "warn": 1, "fail": 2}},
            {"key": "diam_ap", "label": "Diameter top-bottom", "type": "tool", "tool": "geo", "output": "d90", "units": "mm",
             "limits": {"nominal": 180, "warn": 1, "fail": 2}}]
        d = PhantomDesign(id="ph_vendor_mr_tools", name="Vendor MR test phantom (example)", modality="MR", frequency="weekly",
                          description="Example using the builder's tools: ramps, MTF, bar groups, low contrast, geometry (synthetic images)",
                          identify={"SeriesDescription": "vendor acr-style"}, slice="middle", anchor="phantom",
                          max_rotation=10.0, rois=[], tools=tools, measures=measures, version=1, updated_by="physicist",
                          updated_at=today - timedelta(days=days + 1))
        store_reference(cfg, d, syn.feature_phantom(today - timedelta(days=days + 1), station="MR2", seed=800))
        db.add(d)
        e = db.get(Equipment, "mr2")
        e.tests = (e.tests or []) + ["ph_vendor_mr_tools"]
        db.commit()
    catalog.reload(cfg, Session)
    for k, d in enumerate(range(days, -1, -14)):
        when = (today - timedelta(days=d)).replace(hour=8, minute=40)
        blur = 0.25 + (0.006 * (8 - d / 14) if d < 112 else 0)       # gradual loss of sharpness
        ds = syn.feature_phantom(when, station="MR2", seed=900 + k, blur_mm=float(blur),
                                 slice_mm=float(rng.normal(5.0, 0.12)), slice2_mm=float(rng.normal(5.0, 0.12)),
                                 rotation=float(rng.normal(0, 2)), shift_mm=(float(rng.normal(0, 3)), float(rng.normal(0, 3))))
        pipeline.process_folder(_w(ds, tmp / f"feat{d}"), source="dicom")


def _demo_setup_photo(path):
    """A simple drawn set-up diagram for the demo protocol card (real sites add a photo taken at the scanner)."""
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (640, 420), (236, 233, 226))
    d = ImageDraw.Draw(im)
    d.rectangle([40, 300, 600, 340], fill=(120, 130, 128))                       # table
    d.arc([170, 60, 470, 360], 180, 360, fill=(30, 60, 58), width=26)            # head coil
    d.rectangle([170, 205, 470, 300], outline=(30, 60, 58), width=10)
    d.ellipse([215, 105, 425, 300], fill=(190, 214, 230), outline=(40, 70, 90), width=6)   # phantom (end view)
    d.text((290, 120), "NOSE", fill=(20, 40, 60))
    d.line([320, 60, 320, 380], fill=(200, 40, 40), width=2)                     # laser
    d.text((330, 362), "landmark: phantom centre", fill=(160, 30, 30))
    d.text((50, 20), "ACR MRI phantom in head coil: label NOSE up, pad both sides, wait 2-3 min", fill=(20, 30, 30))
    im.save(path, "PNG")


def _demo_workflow(cfg, db, phys, tech, today):
    """v1.10 examples: saved searches, comments with @mentions, notifications, protocol cards."""
    import hashlib

    from . import personal
    from .db import Notification, ProtocolCard, QCSession, SessionComment
    if db.query(SessionComment).count():
        return
    from . import records
    from .db import Equipment
    for sid, (m, d) in {"ct1": (3, 15), "ct2": (5, 6), "mr1": (6, 1), "mr2": (8, 20), "mg1": (9, 10),
                        "nm1": (2, 2), "pet1": (4, 22), "dr1": (11, 3)}.items():
        e = db.get(Equipment, sid)
        if e is not None and e.survey_date is None:
            e.survey_date = datetime(today.year - 1, m, d)
            if sid in ("ct1", "mr1", "nm1"):       # last completed survey year signed by the physicist
                st, en = records.last_completed("survey", today.date(), e.survey_date.date())
                records.sign_period(db, cfg, phys, sid, "survey", st, en, "physicist",
                                    "Annual survey and routine QC review complete")
    phys.prefs = {**(phys.prefs or {}), "searches": [
        {"name": "Unreviewed warnings and failures", "q": "status=problems&reviewed=no"},
        {"name": "Passing, not signed", "q": "status=pass&reviewed=no"},
        {"name": "MRI last 90 days", "q": f"modality=MR&since={(today - timedelta(days=90)):%Y-%m-%d}"}]}
    tech.prefs = {**(tech.prefs or {}), "searches": [
        {"name": "Failures this week", "q": f"status=fail&since={(today - timedelta(days=7)):%Y-%m-%d}"}]}
    fails = (db.query(QCSession).filter(QCSession.status.in_(("fail", "error")), QCSession.voided.is_(False))
             .order_by(QCSession.acquired_at.desc()).limit(3).all())
    for i, s in enumerate(fails):
        c1 = SessionComment(session_id=s.id, author="tech", author_display=tech.display, kind="repeat",
                            text="Phantom mis-positioned", at=s.when + timedelta(minutes=12))
        db.add(c1)
        db.flush()
        if i == 0:
            txt = "@physicist repeat done after re-centring, please take a look before the next patient list."
            c2 = SessionComment(session_id=s.id, author="tech", author_display=tech.display, text=txt,
                                at=s.when + timedelta(minutes=30))
            db.add(c2)
            db.flush()
            personal.on_comment(db, s, c2.id, tech, txt, cfg)
            db.add(SessionComment(session_id=s.id, author="physicist", author_display=phys.display,
                                  text="Thanks @tech. Repeat is within limits; set-up issue only. No service needed.",
                                  at=s.when + timedelta(hours=2)))
    recent = (db.query(QCSession).filter(QCSession.status.in_(("fail", "error", "warn")), QCSession.voided.is_(False),
                                         QCSession.acquired_at >= today - timedelta(days=14)).all())
    for s in recent:
        personal.on_result(cfg, db, s)
    personal.daily_events(cfg, db, today.replace(hour=11))
    db.flush()
    keep = {n.id for n in db.query(Notification).order_by(Notification.id.desc()).limit(4)}
    for n in db.query(Notification).all():           # older ones read, so the bell shows a realistic number
        if n.id not in keep and n.kind != "mention":
            n.read_at = n.created_at
    if "mr_weekly_acr" in cfg.protocols:
        cards = cfg.data_dir / "cards"
        cards.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha256(b"mr_weekly_acr").hexdigest()[:24] + ".png"
        _demo_setup_photo(cards / name)
        db.add(ProtocolCard(protocol_id="mr_weekly_acr", photo=name, updated_by=phys.display, updated_at=today,
                            setup="1. Head coil, phantom label NOSE up, CHIN toward the feet.\n2. Pad both sides so it "
                                  "cannot roll; check the bubble is at the top.\n3. Landmark on the phantom centre "
                                  "(laser through the middle of the cylinder).\n4. Wait 2 to 3 minutes before scanning.",
                            scan="Protocol tree: Physics > ACR > Weekly.\nSagittal localizer, then ACR T1 (TR 500, TE 20) "
                                 "and T2 (TR 2000, TE 80), 11 slices, 5 mm, gap 5 mm, 25 cm FOV, 256 x 256.\n"
                                 "Send all three series to PACS (series description starts with QC)."))
    if "ct_daily_water" in cfg.protocols:
        db.add(ProtocolCard(protocol_id="ct_daily_water", updated_by=phys.display, updated_at=today,
                            setup="Water phantom in the head holder, level, centred with the lasers. No air bubble.",
                            scan="Daily QC > Water: axial 120 kV, 300 mAs, 5 mm, head kernel. Send to PACS."))


def _demo_program(cfg, Session, pipeline, today, days, rng):
    """Equipment details, reading monitors, checklist history, staff credentials/CE and documents."""
    import hashlib
    import uuid
    from . import catalog, forms
    from .db import (CEEntry, Credential, ExperienceEntry, Document, Equipment, QCSession, ServiceEvent, Staff, audit)

    with Session() as db:
        details = {
            "ct1": ("GE HealthCare", "Revolution EVO", "CT1-55821", "GE Service", 400),
            "ct2": ("Siemens Healthineers", "SOMATOM go.Top", "CT2-10477", "Siemens Service", 35),
            "mr1": ("Siemens Healthineers", "MAGNETOM Sola 1.5T", "MR1-77310", "Siemens Service", 220),
            "mr2": ("GE HealthCare", "Optima MR430s", "MR2-11902", "GE Service", 150),
            "mg1": ("Hologic", "3Dimensions", "MG1-30215", "Hologic Service", 300),
            "nm1": ("GE HealthCare", "NM/CT 870 DR", "NM1-60433", "GE Service", 500),
            "dr1": ("Carestream", "DRX-Evolution Plus", "DR1-22018", "Carestream Service", -5),
        }
        for eid, (mfr, model, sn, vendor, days_left) in details.items():
            e = db.get(Equipment, eid)
            if e:
                e.manufacturer, e.model, e.serial, e.service_vendor = mfr, model, sn, vendor
                e.service_phone = "800-555-0100"
                e.contract_expires = today + timedelta(days=days_left)
                e.install_date = today - timedelta(days=900)
        mg = db.get(Equipment, "mg1")
        if mg:
            mg.accreditation_expires = today + timedelta(days=95)
        for i, (name, site, loc) in enumerate((("Reading room 1 - left", "Main Hospital", "Reading room 1"),
                                               ("Reading room 1 - right", "Main Hospital", "Reading room 1"),
                                               ("Mammo reading station", "Main Hospital", "Breast center"))):
            eid = f"disp{i + 1}"
            if not db.get(Equipment, eid):
                db.add(Equipment(id=eid, name=name, modality="DISPLAY", site=site, location=loc,
                                 manufacturer="Barco", model="Nio Color 3MP" if i < 2 else "Coronis Uniti 12MP",
                                 serial=f"BN-{4410 + i}",
                                 tests=["display_daily", "display_weekly" if i < 2 else "display_weekly_mammo"],
                                 operating_days=["mon", "tue", "wed", "thu", "fri"]))
        db.commit()
    catalog.reload(cfg, Session)

    def enter(eid, pid, when, answers, who="tech"):
        p = cfg.protocols[pid]
        with Session() as db:
            sess = QCSession(scanner_id=eid, protocol_id=pid, group_key=f"form|{uuid.uuid4().hex}", acquired_at=when,
                             received_at=when, source="form", analysis_version="form",
                             header={"PerformedBy": "Taylor Tech, RT(R)(CT)"})
            db.add(sess)
            forms.fill(sess, p, answers, who)
            db.flush()
            audit(db, who, "form_entered", f"{p.name}: {sess.status}", scanner_id=eid, session_id=sess.id)
            db.commit()
            return sess.id

    def allpass(pid, **over):
        out = {}
        for it in cfg.protocols[pid].items:
            if it["type"] == "passfail":
                out[it["key"]] = "pass"
        out.update(over)
        return out

    fail_day = next(k for k in range(6, 20) if (today - timedelta(days=k)).weekday() < 5)
    for d in range(days, -1, -1):
        when = today - timedelta(days=d)
        wk = when.weekday() < 5
        if "ct1" in cfg.scanners:
            enter("ct1", "ct_daily_checklist", when.replace(minute=10), allpass("ct_daily_checklist"))
        if "ct2" in cfg.scanners and wk:
            enter("ct2", "ct_daily_checklist", when.replace(minute=12),
                  allpass("ct_daily_checklist", lasers="fail" if d == fail_day else "pass",
                          comment="Sagittal laser 3 mm off - service called" if d == fail_day else ""))
        if "nm1" in cfg.scanners and wk:
            enter("nm1", "nm_dose_cal_daily", when.replace(hour=7, minute=0),
                  allpass("nm_dose_cal_daily", expected=f"{180 * 0.5 ** ((days - d) / 11000):.1f}",
                          measured=f"{180 * 0.5 ** ((days - d) / 11000) * (1 + rng.normal(0, 0.012)):.1f}",
                          background="0.02"))
            enter("nm1", "nm_camera_daily", when.replace(hour=7, minute=5),
                  allpass("nm_camera_daily", peak=f"{140.5 + rng.normal(0, 0.4):.1f}", counts="5000",
                          flood_visual="fail" if d == 17 else "pass"))
            enter("nm1", "nm_survey_daily", when.replace(hour=16, minute=30),
                  allpass("nm_survey_daily", constancy=f"{2.1 + rng.normal(0, 0.05):.2f}",
                          hotlab=f"{abs(rng.normal(0.4, 0.15)):.2f}", injection=f"{abs(rng.normal(0.2, 0.1)):.2f}"))
        if "dr1" in cfg.scanners and wk:
            enter("dr1", "dx_daily_checklist", when.replace(minute=0), allpass("dx_daily_checklist"))
        for disp in ("disp1", "disp2", "disp3"):
            if wk and disp in cfg.scanners and not (disp == "disp2" and d in (2, 3)):
                enter(disp, "display_daily", when.replace(hour=7, minute=45),
                      allpass("display_daily", p5_95="fail" if (disp == "disp3" and d == 10) else "pass"))
            if disp in cfg.scanners and when.weekday() == 0:
                wk_test = "display_weekly_mammo" if disp == "disp3" else "display_weekly"
                enter(disp, wk_test, when.replace(hour=7, minute=50),
                      allpass(wk_test, luminance_steps="18", low_contrast_letters="12",
                              calibration_status="Pass", lmax=f"{(420 if disp == 'disp3' else 360) + rng.normal(0, 4):.0f}"))
        if "mg1" in cfg.scanners and when.weekday() == 0:
            enter("mg1", "mg_rws_weekly", when.replace(hour=8), allpass("mg_rws_weekly"))
        if "mg1" in cfg.scanners and when.day == 3:
            enter("mg1", "mg_visual_checklist", when.replace(hour=8, minute=20), allpass("mg_visual_checklist"))
    if "mg1" in cfg.scanners:
        enter("mg1", "mg_compression", today - timedelta(days=40),
              allpass("mg_compression", force_auto="152", thickness_indicated="4.7"))
        q_end = today.replace(day=1) - timedelta(days=1)
        enter("mg1", "mg_repeat_reject", q_end.replace(hour=15),
              {"total": "4120", "repeats": "61", "rejects": "118", "top_reason": "Positioning",
               "comment": "Positioning in-service scheduled"})
    if "dr1" in cfg.scanners:
        enter("dr1", "dx_repeat_reject", (today.replace(day=1) - timedelta(days=1)).replace(hour=15),
              {"total": "9800", "rejects": "760", "top_reason": "Positioning"})
    with Session() as db:
        # a failed checklist with a fault that was fixed
        bad = (db.query(QCSession).filter_by(scanner_id="ct2", protocol_id="ct_daily_checklist", status="fail").first())
        if bad:
            db.add(ServiceEvent(scanner_id="ct2", kind="fault", session_id=bad.id, opened_by="Taylor Tech",
                                opened_at=bad.when + timedelta(minutes=20), description="Sagittal laser misaligned",
                                resolved_at=bad.when + timedelta(hours=5), resolved_by="Siemens FE",
                                resolution="Laser realigned by Siemens engineer"))
        nmbad = db.query(QCSession).filter_by(scanner_id="nm1", protocol_id="nm_flood_daily", status="fail").first()
        if nmbad:
            db.add(ServiceEvent(scanner_id="nm1", kind="fault", session_id=nmbad.id, opened_by="Taylor Tech",
                                opened_at=nmbad.when + timedelta(minutes=30),
                                description="Flood non-uniformity head 1 - camera taken out of service",
                                resolved_at=nmbad.when + timedelta(hours=26), resolved_by="GE FE",
                                resolution="PMT retuned and new uniformity correction map acquired"))
        for s_ in db.query(QCSession).filter_by(protocol_id="ct_acr_phantom").all():
            for m in s_.measurements:
                if m.metric_key == "resolution_lp_cm":
                    m.value, m.entered_by = 7.0, "physicist"
                if m.metric_key == "low_contrast_groups":
                    m.value, m.entered_by = 4.0, "physicist"
            pipeline.rescore(db, s_)
        # staff, credentials, CE
        people = [("Taylor Tech", "Technologist", ["CT", "MR"], "Main Hospital", "tech",
                   [("ARRT registration", 300), ("State license", 25), ("BLS / CPR", 140)], [(12, "CT"), (8, "General")]),
                  ("Morgan Mammo", "Technologist", ["MG"], "Main Hospital", None,
                   [("ARRT registration", 410), ("MQSA qualification", 600), ("BLS / CPR", -12)],
                   [(9, "Mammography"), (6, "General")]),
                  ("Riley Rad", "Technologist", ["DX", "RF"], "Ortho Clinic", None,
                   [("ARRT registration", 190), ("State license", 365)], [(24, "General")]),
                  ("Dana Doctor", "Radiologist", ["MG", "CT", "MR"], None, "doctor",
                   [("State license", 700), ("Board certification", 2000), ("MQSA qualification", 900)],
                   [(16, "Mammography")]),
                  ("Pat Physicist", "Physicist", ["MG", "CT", "MR", "NM"], None, "physicist",
                   [("ABR certification", 1500), ("State license", 50)], [(18, "Mammography"), (10, "CT")])]
        doc_dir = cfg.data_dir / "documents"
        doc_dir.mkdir(parents=True, exist_ok=True)
        if db.query(Staff).count() == 0:
            for name, title, mods, site, uname, creds, ces in people:
                st = Staff(name=name, title=title, modalities=mods, site=site, username=uname)
                db.add(st)
                db.flush()
                for kind, left in creds:
                    db.add(Credential(staff_id=st.id, kind=kind, number=f"{abs(hash(name + kind)) % 10**7:07d}",
                                      issued=today - timedelta(days=700), expires=today + timedelta(days=left)))
                xp = {"Morgan Mammo": [("exams", "MG", 9, None)], "Dana Doctor": [("exams", "MG", 38, None)],
                      "Pat Physicist": [("survey", "MG", 0, None)]}.get(name, [])
                for kind, mod, per_month, _ in xp:
                    if kind == "exams":
                        for mth in range(1, 24):
                            db.add(ExperienceEntry(staff_id=st.id, kind="exams", modality=mod, source="import",
                                                   date=today - timedelta(days=30 * mth), entered_by="demo",
                                                   count=int(per_month * (1.0 + 0.15 * ((mth * 7) % 5 - 2) / 2))))
                    else:
                        for k2, (fac, unit, ago) in enumerate([
                                ("Main Hospital", "Mammo 1 (Selenia Dimensions)", 200), ("Main Hospital", "Mammo 2 (3Dimensions)", 205),
                                ("Valley Breast Center", "Room A", 330), ("Valley Breast Center", "Room B", 330),
                                ("Valley Breast Center", "Room C", 331), ("Main Hospital", "Mammo 3 (mobile)", 690)]):
                            db.add(ExperienceEntry(staff_id=st.id, kind="survey", modality="MG", facility=fac, unit=unit,
                                                   date=today - timedelta(days=ago), entered_by="demo", source="manual",
                                                   notes="Annual MQSA survey"))
                for k, (hrs, cat) in enumerate(ces):
                    db.add(CEEntry(staff_id=st.id, date=today - timedelta(days=60 + 120 * k), hours=hrs, category=cat,
                                   title=f"{cat} update {2025 + k % 2}", provider="ASRT" if title == "Technologist" else "RSNA",
                                   entered_by="demo"))

        def doc(eid, title, dtype, dated, expires=None, staff_id=None):
            body = (f"%PDF-1.4\n% DEMO placeholder for: {title}\n% Replace with the real report.\n").encode()
            stored = f"{uuid.uuid4().hex}.pdf"
            (doc_dir / stored).write_bytes(body)
            db.add(Document(title=title, doc_type=dtype, filename=f"{title.replace(' ', '_')}.pdf", stored_as=stored,
                            size=len(body), sha256=hashlib.sha256(body).hexdigest(), equipment_id=eid,
                            staff_id=staff_id, doc_date=dated, expires=expires, uploaded_by="physicist"))
        if db.query(Document).count() == 0:
            for eid in ("ct1", "ct2", "mr1", "mr2", "mg1", "nm1", "dr1"):
                if eid in cfg.scanners:
                    doc(eid, f"Annual physicist survey {today.year - 1}", "annual_survey",
                        today - timedelta(days=200 if eid != "mr2" else 410))
            if "mg1" in cfg.scanners:
                doc("mg1", "ACR mammography accreditation certificate", "accreditation_certificate",
                    today - timedelta(days=1000), today + timedelta(days=95))
                doc("mg1", "MQSA inspection report", "mqsa_inspection", today - timedelta(days=150))
            if "ct1" in cfg.scanners:
                doc("ct1", "ACR CT accreditation certificate", "accreditation_certificate",
                    today - timedelta(days=500), today + timedelta(days=600))
                doc("ct1", "Tube replacement service report", "service_report", today - timedelta(days=80))
        db.commit()
    _demo_extras(cfg, Session, today, days, rng, enter, allpass)


def _demo_extras(cfg, Session, today, days, rng, enter, allpass):
    """Shielding, ultrasound probes + HLD, EQUIP image-quality reports, survey meters, notice contacts."""
    from . import catalog
    from .db import Equipment, Garment, GarmentInspection, HLDLog, ImageQualityReport

    with Session() as db:
        for eid in ("disp1", "disp2", "disp3"):
            e = db.get(Equipment, eid)
            if e:
                e.contact_email = "reading-room-lead@hospital.local"
        for eid in ("ct1", "ct2", "mr1", "mr2", "mg1", "nm1", "dr1", "pet1"):
            e = db.get(Equipment, eid)
            if e:
                e.escalation_email = "biomed@hospital.local"
        new = [("us1", "US room 1", "US", "Main Hospital", "Ultrasound", "GE HealthCare", "LOGIQ E10", [], None),
               ("meter1", "Survey meter - Ludlum 3 (hot lab)", "METER", "Main Hospital", "Nuclear medicine",
                "Ludlum", "Model 3 + 44-9", ["survey_meter_annual"], None),
               ("meter2", "Survey meter - Fluke 451P (ion chamber)", "METER", "Main Hospital", "Physics",
                "Fluke Biomedical", "451P", ["survey_meter_annual"], None)]
        for eid, name, mod, site, loc, mfr, model, tests, parent in new:
            if not db.get(Equipment, eid):
                db.add(Equipment(id=eid, name=name, modality=mod, site=site, location=loc, manufacturer=mfr,
                                 model=model, serial=f"{eid.upper()}-{rng.integers(10000, 99999)}", tests=tests,
                                 install_date=today - timedelta(days=700)))
        probes = [("us1-c1-6", "C1-6 convex", False), ("us1-ml6-15", "ML6-15 linear", False),
                  ("us1-ic5-9", "IC5-9 endocavity", True), ("us1-6tc", "6Tc TEE", True)]
        for i, (pid, name, ic) in enumerate(probes):
            if not db.get(Equipment, pid):
                db.add(Equipment(id=pid, name=f"US1 {name}", modality="USPROBE", site="Main Hospital",
                                 location="Ultrasound", manufacturer="GE HealthCare", model=name.split()[0],
                                 serial=f"PRB-{5100 + i}", parent_id="us1", barcode=f"PRB-{5100 + i}",
                                 intracavitary=ic, tests=["us_probe_check"]))
        db.commit()
        if db.query(Garment).count() == 0:
            kinds = [("apron", 0.5, "M"), ("apron", 0.5, "L"), ("vest+skirt", 0.5, "M"), ("thyroid", 0.5, None),
                     ("apron", 0.35, "S"), ("gloves", 0.25, None), ("apron", 0.5, "XL"), ("thyroid", 0.5, None)]
            locs = ["IR suite", "IR suite", "Cath lab", "Cath lab", "OR 4", "Fluoro room", "Fluoro room", "ED"]
            for i, ((kind, mm, size), loc) in enumerate(zip(kinds, locs)):
                g = Garment(tag=f"PPE-{i + 1:04d}", kind=kind, lead_mm=mm, size=size, manufacturer="Infab",
                            serial=f"IF{70310 + i}", site="Main Hospital", location=loc,
                            purchased=today - timedelta(days=900 - 60 * i))
                db.add(g)
                db.flush()
                last = today - timedelta(days=430 if i == 6 else 200 + 15 * i)
                db.add(GarmentInspection(garment_id=g.id, at=last - timedelta(days=365), result="pass",
                                         method="visual+fluoro", inspector="Pat Physicist", action="none"))
                if i == 6:
                    continue  # overdue: last inspection over a year ago
                if i == 3:
                    db.add(GarmentInspection(garment_id=g.id, at=last, result="fail", method="visual+fluoro",
                                             defect_mm2=40, defect_location="thyroid", inspector="Pat Physicist",
                                             action="removed", notes="Crack 4 x 10 mm over the thyroid region"))
                    g.status = "removed"
                else:
                    db.add(GarmentInspection(garment_id=g.id, at=last, result="pass", method="visual+fluoro",
                                             inspector="Pat Physicist", action="none"))
        if db.query(HLDLog).count() == 0:
            for d in range(min(days, 30), -1, -1):
                when = today - timedelta(days=d)
                if when.weekday() >= 5:
                    continue
                for k in range(2):
                    db.add(HLDLog(probe_id="us1-ic5-9", at=when.replace(hour=9 + 3 * k), method="trophon2",
                                  cycle_id=f"T{4000 + 2 * d + k}", indicator_pass=not (d == 9 and k == 1),
                                  exposure_min=7, temperature_c=56, accession=f"A{880000 + 2 * d + k}",
                                  operator="Sam Sonographer",
                                  notes="Indicator failed - reprocessed, second cycle passed" if (d == 9 and k == 1) else None))
                if d % 7 == 2:
                    db.add(HLDLog(probe_id="us1-6tc", at=when.replace(hour=13), method="Cidex OPA",
                                  cycle_id=f"LOT-OPA-2611", indicator_pass=True, exposure_min=12, temperature_c=21,
                                  operator="Echo Lab RN"))
        if db.query(ImageQualityReport).count() == 0 and "mg1" in cfg.scanners:
            reps = [(50, "positioning", "Morgan Mammo", "Pectoralis not to nipple level on MLO", "Reviewed with tech", True),
                    (32, "compression", "Morgan Mammo", "Inadequate compression, motion blur on CC", "Retake; in-service", True),
                    (6, "artifact", "Morgan Mammo", "Linear artifact upper image, both views", None, False)]
            for d, defi, tech, desc, ca, closed in reps:
                db.add(ImageQualityReport(equipment_id="mg1", at=today - timedelta(days=d), reported_by="doctor",
                                          technologist=tech, accession=f"M{770000 + d}", deficiency=defi,
                                          description=desc, corrective_action=ca,
                                          closed_at=today - timedelta(days=d - 2) if closed else None,
                                          closed_by="physicist" if closed else None))
        db.commit()
    catalog.reload(cfg, Session)
    for d in range(days, -1, -1):
        when = today - timedelta(days=d)
        if "pet1" in cfg.scanners and when.weekday() < 5:
            enter("pet1", "pet_daily_checklist", when.replace(hour=6, minute=30),
                  allpass("pet_daily_checklist", timing=f"{214 + rng.normal(0, 2):.0f}", normalization="Current"))
    for i, pid in enumerate(("us1-c1-6", "us1-ml6-15", "us1-ic5-9", "us1-6tc")):
        bad = pid == "us1-ml6-15"
        enter(pid, "us_probe_check", today - timedelta(days=70 + 5 * i),
              allpass("us_probe_check", depth=f"{16 - 3 * i}", leakage="Pass",
                      dead_elements="fail" if bad else "pass",
                      comment="Dropout at element ~40 in air scan - vendor replacement requested" if bad else ""),
              who="physicist")
    enter("meter1", "survey_meter_annual", today - timedelta(days=120),
          allpass("survey_meter_annual", check_source="2.10", comment="Cert 25-1187, due next year"))
    enter("meter2", "survey_meter_annual", today - timedelta(days=380),
          allpass("survey_meter_annual", check_source="0.85", comment="Cert 24-0921 - overdue"))


def _w(datasets, folder):
    from .synthetic import write
    write(datasets, folder)
    return folder


def _baseline_first(cfg, Session, pipeline):
    from .db import Baseline, QCSession
    with Session() as db:
        for s in db.query(QCSession).all():
            p = cfg.protocols[s.protocol_id]
            for m in s.measurements:
                if p.metrics[m.metric_key].any_baseline and m.value is not None:
                    if not db.query(Baseline).filter_by(scanner_id=s.scanner_id, protocol_id=s.protocol_id,
                                                        metric_key=m.metric_key).first():
                        db.add(Baseline(scanner_id=s.scanner_id, protocol_id=s.protocol_id,
                                        metric_key=m.metric_key, value=m.value, set_by="demo"))
            db.flush()
            pipeline.rescore(db, s)
        db.commit()


def cmd_selftest(args):
    from . import support
    cfg, Session, _ = build(args.config)
    worst = 0
    for t in support.self_test(cfg, Session):
        worst = max(worst, {"pass": 0, "info": 0, "warn": 1, "fail": 2}[t["status"]])
        print(f"[{t['status'].upper():4}] {t['name']}: {t['detail']}" + (f"\n       Fix: {t['fix']}" if t["fix"] else ""))
    raise SystemExit(worst)


def cmd_diagnostics(args):
    from . import support
    cfg, Session, _ = build(args.config)
    name, data = support.build_bundle(cfg, Session, days=args.days, mask_hosts=not args.show_hosts, by="command line")
    out = Path(args.out or name)
    out.write_bytes(data)
    print(f"Wrote {out} ({len(data) // 1024} KB). Review it before sending; it holds no images or patient data.")


def cmd_update(args):
    import getpass
    import os
    from . import updates
    if args.action == "keygen":
        pw = os.environ.get("QC_UPDATE_KEY_PASSPHRASE") or getpass.getpass("Passphrase for the private key: ")
        priv, pub = updates.keygen(Path(args.file or "update_keys"), pw.encode() if pw else None)
        print(f"Private key (keep offline, never on a hospital server): {priv}\nPublic key (copy to each site's "
              f"config/update_keys/): {pub}\nFingerprint: {updates.fingerprint(pub.read_bytes())}")
        return
    if args.action == "build":
        pw = os.environ.get("QC_UPDATE_KEY_PASSPHRASE")
        out = updates.build(Path(args.source or "."), Path(args.key).read_bytes(), Path(args.file),
                            version=args.version, notes=args.notes or "", min_version=args.min_version,
                            wheels=Path(args.wheels) if args.wheels else None, passphrase=pw.encode() if pw else None,
                            image=Path(args.image) if args.image else None)
        print(f"Signed update written: {out}")
        return
    cfg, Session, _ = build(args.config)
    from .db import audit
    try:
        if args.action == "verify":
            v = updates.verify(cfg, Path(args.file), allow_downgrade=args.allow_downgrade)
            print(f"VALID: Imaging QC {v.manifest['version']} (installed {updates.__version__}), "
                  f"{len(v.manifest['files'])} files, signed by {v.signer} [{v.fingerprint}]\n\n{v.manifest.get('notes', '')}")
        elif args.action == "apply":
            e = updates.apply(cfg, Path(args.file), allow_downgrade=args.allow_downgrade)
            with Session() as db:
                audit(db, "system", "update_applied", f"{e['from']} -> {e['to']}, signer {e['signer']} [{e['fingerprint']}]")
                db.commit()
            print(f"Installed {e['to']}. Backup: {e['backup']}. Restart the service.")
        elif args.action == "extract-image":
            files = updates.extract_image(cfg, Path(args.file), Path(args.out or cfg.data_dir / "update-image"),
                                          allow_downgrade=args.allow_downgrade)
            with Session() as db:
                audit(db, "system", "update_image_extracted", ", ".join(f.name for f in files))
                db.commit()
            print("Signature verified. Load and restart with:\n" + "\n".join(f"  docker load -i {f}" for f in files)
                  + "\n  docker compose up -d")
        elif args.action == "rollback":
            e = updates.rollback(cfg, restore_database=args.restore_database)
            with Session() as db:
                audit(db, "system", "update_rolled_back", f"code restored from {e['backup']}; "
                      f"database restored: {e['database_restored']}")
                db.commit()
            print(f"Rolled back from {e['backup']}. Restart the service.")
    except updates.UpdateError as exc:
        print(f"REFUSED: {exc}")
        raise SystemExit(2)


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("pynetdicom").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(prog="qcapp")
    ap.add_argument("--config", help="path to qc_config.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--host"); s.add_argument("--port", type=int)
    s.add_argument("--no-receiver", action="store_true"); s.set_defaults(fn=cmd_serve)
    s = sub.add_parser("process"); s.add_argument("folder"); s.set_defaults(fn=cmd_process)
    s = sub.add_parser("hash-password"); s.set_defaults(fn=cmd_hash)
    s = sub.add_parser("check-config"); s.set_defaults(fn=cmd_check)
    s = sub.add_parser("digest", help="print (and e-mail, if configured) the expiry digest")
    s.set_defaults(fn=cmd_digest)
    s = sub.add_parser("selftest", help="check DICOM port, PACS, database, disk, mail relay, certificates, clock")
    s.set_defaults(fn=cmd_selftest)
    s = sub.add_parser("diagnostics", help="write a diagnostic bundle (.zip) with no images or patient data")
    s.add_argument("--out"); s.add_argument("--days", type=int, default=7)
    s.add_argument("--show-hosts", action="store_true", help="do not mask host names, IPs and e-mails")
    s.set_defaults(fn=cmd_diagnostics)
    s = sub.add_parser("update", help="signed offline updates: keygen | build | verify | apply | rollback")
    s.add_argument("action", choices=["keygen", "build", "verify", "apply", "extract-image", "rollback"])
    s.add_argument("file", nargs="?", help="package (.qcu) to verify/apply/build, or key folder for keygen")
    s.add_argument("--key"); s.add_argument("--version"); s.add_argument("--notes"); s.add_argument("--source")
    s.add_argument("--min-version", default="1.0.0"); s.add_argument("--wheels"); s.add_argument("--image")
    s.add_argument("--out")
    s.add_argument("--allow-downgrade", action="store_true")
    s.add_argument("--restore-database", action="store_true",
                   help="rollback only: also restore the database (discards results recorded since the update)")
    s.set_defaults(fn=cmd_update)
    s = sub.add_parser("demo"); s.add_argument("--days", type=int, default=60); s.set_defaults(fn=cmd_demo)
    args = ap.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
