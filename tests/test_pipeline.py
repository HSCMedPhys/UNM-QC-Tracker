import socket
import time
from datetime import datetime

from pynetdicom import AE, StoragePresentationContexts
from pynetdicom.sop_class import Verification

from qcapp import synthetic as syn
from qcapp.db import Baseline, QCSession, UnmatchedSeries
from qcapp.receiver import Receiver

NOW = datetime(2026, 12, 1, 7, 30)


def test_routing_scoring_and_overlay(env, tmp_path):
    cfg, Session, pipe = env
    syn.write(syn.ct_water(NOW, water_hu=1.0), tmp_path / "ok")
    syn.write(syn.ct_water(NOW, water_hu=9.0, seed=2), tmp_path / "bad")
    [ok] = pipe.process_folder(tmp_path / "ok")
    [bad] = pipe.process_folder(tmp_path / "bad")
    with Session() as db:
        s_ok, s_bad = db.get(QCSession, ok), db.get(QCSession, bad)
        assert (s_ok.scanner_id, s_ok.protocol_id) == ("ct1", "ct_daily_water")
        assert s_ok.status == "pass"
        assert s_bad.status == "fail"
        water = next(m for m in s_bad.measurements if m.metric_key == "water_hu")
        assert water.status == "fail"
        assert (cfg.overlay_dir / s_ok.overlay_file).exists()
        assert s_ok.acquired_at == NOW


def test_unmatched_goes_to_inbox_and_can_be_assigned(env, tmp_path):
    cfg, Session, pipe = env
    syn.write(syn.ct_water(NOW, station="UNKNOWN"), tmp_path / "x")
    assert pipe.process_folder(tmp_path / "x") == []
    with Session() as db:
        item = db.query(UnmatchedSeries).one()
        assert "No scanner matched" in item.reason
        folder = item.files_dir
    from pathlib import Path
    ids = pipe.process_folder(Path(folder), force=("ct1", "ct_daily_water"))
    assert len(ids) == 1
    with Session() as db:
        assert db.query(UnmatchedSeries).one().resolved


def test_protocol_not_recognised(env, tmp_path):
    cfg, Session, pipe = env
    syn.write(syn.ct_water(NOW, series_desc="Head routine"), tmp_path / "x")
    assert pipe.process_folder(tmp_path / "x") == []
    with Session() as db:
        assert "no protocol recognised" in db.query(UnmatchedSeries).one().reason


def test_resend_updates_same_session(env, tmp_path):
    cfg, Session, pipe = env
    ds = syn.ct_water(NOW)
    syn.write(ds[:1], tmp_path / "a")
    syn.write(ds[1:], tmp_path / "b")
    [a] = pipe.process_folder(tmp_path / "a")
    [b] = pipe.process_folder(tmp_path / "b")
    assert a == b
    with Session() as db:
        assert db.get(QCSession, a).n_images == 3
        assert db.query(QCSession).count() == 1


def test_baseline_scoring(env, tmp_path):
    cfg, Session, pipe = env
    syn.write(syn.mr_acr(NOW, noise=10), tmp_path / "m1")
    [s1] = pipe.process_folder(tmp_path / "m1")
    with Session() as db:
        sess = db.get(QCSession, s1)
        snr = next(m for m in sess.measurements if m.metric_key == "snr")
        assert snr.status == "info"  # no baseline yet
        db.add(Baseline(scanner_id="mr1", protocol_id="mr_weekly_acr", metric_key="snr", value=snr.value))
        db.commit()
    syn.write(syn.mr_acr(NOW, noise=14, seed=3), tmp_path / "m2")  # ~30 % SNR drop
    [s2] = pipe.process_folder(tmp_path / "m2")
    with Session() as db:
        sess = db.get(QCSession, s2)
        snr = next(m for m in sess.measurements if m.metric_key == "snr")
        assert snr.status == "fail"
        assert sess.status == "fail"


def test_analysis_error_is_recorded(env, tmp_path):
    cfg, Session, pipe = env
    syn.write(syn.ct_water(NOW, diameter_mm=40, n_slices=1), tmp_path / "x")
    [sid] = pipe.process_folder(tmp_path / "x")
    with Session() as db:
        s = db.get(QCSession, sid)
        assert s.status == "error" and "too small" in s.error


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_dicom_receiver_end_to_end(env):
    """Send a series over the network exactly as a PACS would."""
    cfg, Session, pipe = env
    cfg.receiver["port"] = _free_port()
    rx = Receiver(cfg, pipe)
    rx.start()
    try:
        scu = AE(ae_title="PACS")
        scu.requested_contexts = StoragePresentationContexts
        assoc = scu.associate("127.0.0.1", cfg.receiver["port"], ae_title=cfg.receiver["ae_title"])
        assert assoc.is_established
        for ds in syn.mammo_acr(NOW):
            assert assoc.send_c_store(ds).Status == 0
        assoc.release()
        echo = AE(ae_title="PACS")
        echo.add_requested_context(Verification)
        a2 = echo.associate("127.0.0.1", cfg.receiver["port"], ae_title=cfg.receiver["ae_title"])
        assert a2.send_c_echo().Status == 0
        a2.release()
        for _ in range(100):
            with Session() as db:
                s = db.query(QCSession).first()
                if s:
                    break
            time.sleep(0.1)
        assert s is not None, "series was not processed"
        assert s.scanner_id == "mg1" and s.status in ("pass", "warn")
        assert not any(cfg.incoming_dir.iterdir())
    finally:
        rx.stop()


def test_mri_axial_and_localizer_combined(env, tmp_path):
    cfg, Session, pipe = env
    study = "1.2.3.4.5.6"
    syn.write(syn.mr_acr(NOW, study_uid=study, transmit_gain=120), tmp_path / "ax")
    [s1] = pipe.process_folder(tmp_path / "ax")
    syn.write(syn.mr_localizer(NOW, study_uid=study, si_offset_mm=7), tmp_path / "loc")
    [s2] = pipe.process_folder(tmp_path / "loc")   # arrives later, same study
    assert s1 == s2
    with Session() as db:
        s = db.get(QCSession, s1)
        assert s.roles == {"axial": 11, "localizer": 1}
        vals = {m.metric_key: m for m in s.measurements}
        assert vals["table_si_offset_mm"].status == "fail"     # 7 mm > 5 mm
        assert vals["transmit_gain"].value == 120
        assert len(s.header["_overlays"]) == 4
        assert db.query(UnmatchedSeries).count() == 0


def test_mammo_phantom_and_flat_in_separate_studies_same_day(env, tmp_path):
    cfg, Session, pipe = env
    syn.write(syn.mammo_acr(NOW), tmp_path / "ph")
    syn.write(syn.mammo_flat(NOW.replace(hour=8), dust=True), tmp_path / "flat")
    [a] = pipe.process_folder(tmp_path / "ph")
    [b] = pipe.process_folder(tmp_path / "flat")
    assert a == b
    with Session() as db:
        s = db.get(QCSession, a)
        assert s.roles == {"flat": 1, "phantom": 1}
        m = {x.metric_key: x for x in s.measurements}
        assert m["flat_artifact_count"].value == 1 and m["flat_artifact_count"].status == "warn"
        assert m["cnr"].value is not None


def test_extra_series_in_tracked_study_are_ignored(env, tmp_path):
    cfg, Session, pipe = env
    ds = syn.ct_water(NOW)
    scout = syn.ct_water(NOW, series_desc="Scout", n_slices=1)
    for d in scout:
        d.StudyInstanceUID = ds[0].StudyInstanceUID
    syn.write(ds + scout, tmp_path / "x")
    assert len(pipe.process_folder(tmp_path / "x")) == 1
    with Session() as db:
        assert db.query(UnmatchedSeries).count() == 0


def test_small_phantom_scanner(env, tmp_path):
    cfg, Session, pipe = env
    syn.write(syn.mr_acr(NOW, station="MR2", phantom="small", fov_mm=120, psf_mm=0.0,
                         centre_offset_mm=(0.5, 0.5, 0)), tmp_path / "s")
    [sid] = pipe.process_folder(tmp_path / "s")
    with Session() as db:
        s = db.get(QCSession, sid)
        assert (s.scanner_id, s.protocol_id) == ("mr2", "mr_weekly_acr_small")
        m = {x.metric_key: x for x in s.measurements}
        assert m["diameter_h_mm"].status == "pass" and m["resolution_lr_mm"].status == "pass"
        assert s.roles == {"axial": 7}


def test_receiver_refuses_ips_not_allowed(env):
    cfg, Session, pipe = env
    cfg.receiver["port"] = _free_port()
    cfg.receiver["allowed_ips"] = ["10.99.0.0/16"]
    rx = Receiver(cfg, pipe)
    rx.start()
    try:
        scu = AE(ae_title="PACS")
        scu.requested_contexts = StoragePresentationContexts
        scu.acse_timeout = scu.network_timeout = 5
        assoc = scu.associate("127.0.0.1", cfg.receiver["port"], ae_title=cfg.receiver["ae_title"])
        if assoc.is_established:
            status = assoc.send_c_store(syn.mammo_acr(NOW)[0])
            assert not status or status.Status != 0
            assoc.release()
        time.sleep(1.5)
        assert not any(cfg.incoming_dir.iterdir())
        # wrong called AE title is rejected too
        cfg2_assoc = scu.associate("127.0.0.1", cfg.receiver["port"], ae_title="WRONGAE")
        assert not cfg2_assoc.is_established
    finally:
        rx.stop()
