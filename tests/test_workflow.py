"""v1.10 workflow: first-fail steps, reasons, pre-filled checklists, wall, bulk sign-off, annual summary, comments
and @mentions, personal alert rules, saved searches and shortcuts, help, protocol cards."""
from datetime import datetime, timedelta

from qcapp import guidance, personal, records
from qcapp.db import (AuditLog, Notification, PeriodReview, ProtocolCard, QCSession, SessionComment, User,
                      now_local)
from tests.helpers import PW, client, login, make_user


def _sess(Session, scanner="ct1", protocol="ct_daily_water", status="pass", when=None, **kw):
    with Session() as db:
        s = QCSession(scanner_id=scanner, protocol_id=protocol, group_key=f"t|{scanner}|{status}|{when}|{kw}",
                      acquired_at=when or now_local(), status=status, source="upload", **kw)
        db.add(s)
        db.commit()
        return s.id


def _user(Session, name):
    with Session() as db:
        return db.query(User).filter_by(username=name).one()


def test_first_fail_steps_and_reason_chips(env):
    cfg, Session, pipe = env
    ok = _sess(Session, when=now_local() - timedelta(days=1))
    bad = _sess(Session, status="fail", when=now_local())
    with client(env, "tech", "tech") as c:
        page = c.get(f"/sessions/{bad}").text
        assert "First failure: what to do now" in page
        assert "centred in the gantry" in page              # CT water specific step
        assert "Phantom mis-positioned" in page and 'data-for="repeat-text"' in page
        assert f'href="/sessions/{ok}" data-key="p"' in page and "/static/ui.js" in page
        assert "First failure" not in c.get(f"/sessions/{ok}").text
        r = c.post(f"/sessions/{bad}/comment", data={"text": "Phantom mis-positioned", "kind": "repeat"},
                   follow_redirects=False)
        assert r.status_code == 303 and "#c" in r.headers["location"]
    again = _sess(Session, status="fail", when=now_local() + timedelta(minutes=1))
    with client(env) as c:
        page = c.get(f"/sessions/{again}").text
        assert "Failed again" in page and "Wrong phantom imaged" in page   # void reasons for physicists
    with Session() as db:
        assert db.query(AuditLog).filter_by(action="repeat_requested", session_id=bad).count() == 1


def test_reasons_and_steps_from_config(env):
    cfg = env[0]
    cfg.raw["reasons"] = {"void": ["Ours only"]}
    cfg.raw["first_fail_steps"] = {"CT": ["Call Dana"]}
    assert guidance.reasons(cfg, "void") == ["Ours only"]
    assert guidance.reasons(cfg, "fault")[0] == guidance.DEFAULT_REASONS["fault"][0]
    assert guidance.first_fail_steps(cfg, cfg.protocols["ct_daily_water"], cfg.scanners["ct1"]) == ["Call Dana"]
    assert "head coil" in " ".join(guidance.first_fail_steps(cfg, cfg.protocols["mr_weekly_acr"], cfg.scanners["mr1"]))


def test_comments_mentions_notify_and_are_escaped(env):
    cfg, Session, pipe = env
    sid = _sess(Session, status="warn")
    make_user(Session, "physicist", "physicist", full_name="Pat Physicist")
    with client(env, "tech", "tech") as c:
        c.post(f"/sessions/{sid}/comment", data={"text": "Looks odd, @physicist please check <script>x</script>"})
        page = c.get(f"/sessions/{sid}").text
        assert '<b class="at">@physicist</b>' in page and "&lt;script&gt;" in page and "<script>x" not in page
    with Session() as db:
        p = db.query(User).filter_by(username="physicist").one()
        n = db.query(Notification).filter_by(user_id=p.id, kind="mention").one()
        assert "mentioned you" in n.text and n.url.startswith(f"/sessions/{sid}#c")
        assert db.query(SessionComment).count() == 1
    with client(env, "physicist", "physicist") as c:
        assert '<span class="badge">1</span>' in c.get("/").text.split("Notifications")[1][:80]
        r = c.get(f"/notifications/{n.id}/open", follow_redirects=False)
        assert r.headers["location"].startswith(f"/sessions/{sid}")
        assert c.get("/notifications").status_code == 200
    with client(env, "viewer", "viewer") as c:
        assert c.post(f"/sessions/{sid}/comment", data={"text": "hi"}).status_code == 403


def test_results_notify_watchers_by_rules(env):
    cfg, Session, pipe = env
    make_user(Session, "phys", "physicist")
    make_user(Session, "mgtech", "tech")
    with Session() as db:
        u = db.query(User).filter_by(username="mgtech").one()
        u.prefs = {"alerts": {"modalities": ["MG"]}}
        db.commit()
    sid = _sess(Session, status="fail")
    pipe._maybe_alert(sid)
    pipe._maybe_alert(sid)          # once only
    with Session() as db:
        rows = db.query(Notification).filter_by(kind="fail").all()
        who = {db.get(User, n.user_id).username: n for n in rows}
        assert "phys" in who and "mgtech" not in who and len(rows) == len(who)
        assert who["phys"].delivery == "immediate"


def test_alert_settings_quiet_hours_and_delivery(env, monkeypatch):
    cfg, Session, pipe = env
    sent = []
    monkeypatch.setattr(personal.mailer, "send", lambda cfg, to, subj, body: sent.append((to, subj, body)) or True)
    with client(env, "phys", "physicist") as c:
        r = c.post("/account/alerts", data={"fail": "immediate", "warn": "digest", "mention": "off", "missed": "off",
                                            "signoff": "off", "quiet": "1", "quiet_from": "20", "quiet_to": "7",
                                            "digest_hour": "9", "modalities": ["CT", "XX"]}, follow_redirects=False)
        assert r.status_code == 303
        assert "Quiet hours" in c.get("/account/alerts").text
        c.post("/dashboard/views/new", data={"name": "CT", "preset": "ct"})   # dashboard save keeps alerts
    with Session() as db:
        u = db.query(User).filter_by(username="phys").one()
        u.email = "phys@example.org"
        r = personal.rules(u)
        assert r["modalities"] == ["CT"] and r["warn"] == "digest" and len(u.prefs["views"]) == 2
        personal.notify(db, u, "fail", "fail|1", "CT 1 failed", "/sessions/1")
        personal.notify(db, u, "warn", "warn|2", "CT 1 warning", "/sessions/2")
        db.commit()
        night = now_local().replace(hour=23, minute=0)
        assert personal.deliver(cfg, db, night) == 0                 # quiet hours
        assert personal.deliver(cfg, db, now_local().replace(hour=6, minute=30)) == 0   # still quiet until 07:00
        morning = now_local().replace(hour=7, minute=30)
        assert personal.deliver(cfg, db, morning) == 1 and "CT 1 failed" in sent[-1][1]
        assert "CT 1 warning" not in sent[-1][2]
        assert personal.deliver(cfg, db, morning.replace(hour=9, minute=5)) == 1   # digest
        assert "CT 1 warning" in sent[-1][2]
        assert personal.deliver(cfg, db, morning.replace(hour=10)) == 0
    assert personal.in_quiet({"quiet": True, "quiet_from": 20, "quiet_to": 7}, datetime(2026, 1, 1, 3))
    assert not personal.in_quiet({"quiet": True, "quiet_from": 20, "quiet_to": 7}, datetime(2026, 1, 1, 12))


def test_daily_events_missed_qc_and_signoff(env):
    cfg, Session, pipe = env
    make_user(Session, "tech", "tech")
    make_user(Session, "phys", "physicist")
    with Session() as db:
        now = now_local().replace(hour=11)
        if not records._operating(now.date(), cfg.scanners["ct1"].operating_days):
            now = now + timedelta(days=(7 - now.weekday()))
        n = personal.daily_events(cfg, db, now)
        db.commit()
        kinds = {(db.get(User, x.user_id).username, x.kind) for x in db.query(Notification).all()}
        assert ("tech", "missed") in kinds and ("phys", "signoff") in kinds and n >= 2
        assert personal.daily_events(cfg, db, now) == 0      # de-duplicated


def test_results_search_saved_searches_and_bulk_signoff(env):
    cfg, Session, pipe = env
    p1 = _sess(Session, when=now_local() - timedelta(days=2))
    p2 = _sess(Session, when=now_local() - timedelta(days=1))
    f1 = _sess(Session, status="fail")
    _sess(Session, scanner="mg1", protocol="mg_weekly_acr")
    with client(env, "phys", "physicist") as c:
        page = c.get("/results?scanner=ct1").text
        assert page.count('data-href="/sessions/') == 3 and "Sign off all 2 passing results shown" in page
        assert c.get("/results?status=fail").text.count('data-href="/sessions/') == 1
        c.post("/results/save", data={"name": "CT passing", "scanner": "ct1", "status": "pass"})
        page = c.get("/results").text
        assert "CT passing" in page and "scanner=ct1&amp;status=pass" in page
        assert c.post("/results/signoff", data={"scanner": "ct1", "ids": [p1, p2, f1]}).status_code == 400   # attest
        r = c.post("/results/signoff", data={"scanner": "ct1", "ids": [p1, p2, f1], "attest": "1"},
                   follow_redirects=True)
        assert "Signed off 2 passing result(s)" in r.text
        c.post("/results/saved/0/delete")
        assert "CT passing" not in c.get("/results").text
    with Session() as db:
        assert db.get(QCSession, p1).reviewed_at and db.get(QCSession, p1).locked
        assert db.get(QCSession, f1).reviewed_at is None
    with client(env, "tech", "tech") as c:
        assert c.post("/results/signoff", data={"ids": [p1], "attest": "1"}).status_code == 403
        assert "Sign off all" not in c.get("/results").text


def test_bulk_period_signoff_skips_exceptions(env):
    cfg, Session, pipe = env
    start, end = records.last_completed("month", now_local().date())
    _sess(Session, status="fail", when=start + timedelta(days=3))
    with client(env, "phys", "physicist") as c:
        assert "Sign all machines with no exceptions" in c.get("/reviews?period=month").text
        r = c.post("/reviews/bulk-sign", data={"period": "month", "d": start.date().isoformat(), "attest": "1"},
                   follow_redirects=True)
        assert "Review individually" in r.text and "CT" in r.text.split("Review individually")[1][:400]
        with Session() as db:
            signed = {x.scanner_id for x in db.query(PeriodReview).all()}
        assert "ct1" not in signed       # missed tests and an unreviewed failure
        bad = c.post("/reviews/bulk-sign", data={"period": "month", "d": now_local().date().isoformat(), "attest": "1"})
        assert bad.status_code == 400    # current period is not complete


def test_wall_display(env):
    cfg, Session, pipe = env
    _sess(Session, status="fail")
    with client(env, "tech", "tech") as c:
        page = c.get("/wall").text
        assert 'http-equiv="refresh" content="60"' in page and "<nav" not in page
        assert page.index(cfg.scanners["ct1"].name) < page.index(cfg.scanners["mg1"].name)   # failures first
        assert cfg.scanners["mr2"].name not in c.get("/wall?site=Main+Hospital").text


def test_annual_survey_summary(env):
    cfg, Session, pipe = env
    year = now_local().year - 1
    with Session() as db:
        from qcapp.db import Measurement
        for i, v in enumerate([0.5, 1.0, 1.5, 2.5]):
            s = QCSession(scanner_id="ct1", protocol_id="ct_daily_water", group_key=f"a{i}",
                          acquired_at=datetime(year, 3 + i, 2, 8), status="pass" if v < 2 else "warn", source="upload")
            s.measurements.append(Measurement(metric_key="water_hu", value=v, status="pass" if v < 2 else "warn"))
            db.add(s)
        db.commit()
    with client(env, "phys", "physicist") as c:
        page = c.get(f"/reports/ct1/annual?year={year}").text
        assert f"{year}" in page and "Routine QC performance" in page and "Drift / year" in page
        assert "Physicist&#39;s evaluation" in page or "Physicist's evaluation" in page
        assert "/reports/ct1/annual" in c.get("/scanners/ct1").text
        assert c.get("/reports/nope/annual").status_code == 404


def test_prefill_checklist_from_last_entry(env):
    cfg, Session, pipe = env
    with client(env, "tech", "tech") as c:
        c.post("/forms/mg1/mg_repeat_reject", data={"total": "1000", "repeats": "30", "rejects": "40",
                                                    "top_reason": "Motion", "comment": "Retrained staff"})
        page = c.get("/forms/mg1/mg_repeat_reject").text
        assert "pre-filled from the last entry" in page
        assert "<option selected>Motion</option>" in page            # choice carried
        assert 'name="total" value=""' in page and "last: 1e+03" in page or "last: 1000" in page
        c.post("/forms/mg1/mg_compression", data={"force_auto": "150", "thickness_indicated": "4.6", "hold": "pass"})
        page = c.get("/forms/mg1/mg_compression").text
        assert "last: pass" in page and 'value="pass" checked' not in page   # pass/fail never pre-filled


def test_help_quickstart_and_shortcuts(env):
    with client(env, "tech", "tech") as c:
        page = c.get("/").text
        assert "? Help" in page and 'id="keyhelp"' in page
        assert "Keyboard shortcuts" in c.get("/help").text
        q = c.get("/help/quickstart").text
        assert "technologist quick-start" in q and "First failure: what to do now" in q
    assert guidance.help_for("/reviews/ct1")[0] == "Reviews & sign-off"


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def test_protocol_cards(env):
    cfg, Session, pipe = env
    with client(env, "tech", "tech") as c:
        page = c.get("/protocols/mr_weekly_acr/card?scanner=mr1").text
        assert "default text" in page and "NOSE" in page and "Edit card" not in page
        assert c.post("/protocols/mr_weekly_acr/card", data={"setup": "x"}).status_code == 403
        assert "/protocols/ct_daily_water/card" in c.get("/scanners/ct1").text
    with client(env, "phys", "physicist") as c:
        bad = c.post("/protocols/mr_weekly_acr/card", data={"setup": "s"},
                     files={"photo": ("x.gif", b"GIF89a....", "image/gif")})
        assert bad.status_code == 400
        r = c.post("/protocols/mr_weekly_acr/card", data={"setup": "Our set-up", "scan": "Our scan"},
                   files={"photo": ("p.png", PNG, "image/png")}, follow_redirects=False)
        assert r.status_code == 303
        page = c.get("/protocols/mr_weekly_acr/card").text
        assert "Our set-up" in page and "default text" not in page and "/card/photo" in page
        img = c.get("/protocols/mr_weekly_acr/card/photo")
        assert img.status_code == 200 and img.content == PNG and img.headers["content-type"] == "image/png"
        c.post("/protocols/mr_weekly_acr/card", data={"setup": "Our set-up", "scan": "", "remove_photo": "1"})
        assert c.get("/protocols/mr_weekly_acr/card/photo").status_code == 404
        assert c.get("/protocols/nope/card").status_code == 404
    with Session() as db:
        assert db.get(ProtocolCard, "mr_weekly_acr").scan is None
        assert db.query(AuditLog).filter_by(action="protocol_card").count() == 2


def test_center_frequency_limit_is_editable(env):
    cfg, Session, pipe = env
    m = cfg.protocols["mr_weekly_acr"].metrics["center_frequency_hz"]
    assert m.previous == {"fail": 1.5, "units": "ppm"}
    with client(env, "phys", "physicist") as c:
        assert 'name="center_frequency_hz__p_fail" value="1.5"' in c.get("/tests/limits/mr_weekly_acr").text
        c.post("/tests/limits/mr_weekly_acr", data={"center_frequency_hz__p_warn": "1", "center_frequency_hz__p_fail": "2",
                                                    "reason": "physicist review"})
        m = cfg.protocols["mr_weekly_acr"].metrics["center_frequency_hz"]
        assert m.previous == {"warn": 1.0, "fail": 2.0, "units": "ppm"}
        assert "warn ±1 ppm, fail ±2 ppm" in m.describe()
        other = cfg.protocols["mr_weekly_acr"].metrics["snr"] if "snr" in cfg.protocols["mr_weekly_acr"].metrics else None
        c.post("/tests/limits/mr_weekly_acr", data={"center_frequency_hz__reset": "1", "reason": "back to file"})
        assert cfg.protocols["mr_weekly_acr"].metrics["center_frequency_hz"].previous == {"fail": 1.5, "units": "ppm"}


def test_physicist_signoff_follows_survey_date(env):
    from datetime import date
    from qcapp import catalog
    from qcapp.db import Equipment
    cfg, Session, pipe = env
    assert records.signoff_period(cfg, "physicist") == "survey"
    a = date(2025, 3, 15)
    assert records.period_bounds("survey", date(2026, 3, 14), a) == (datetime(2025, 3, 15), datetime(2026, 3, 15))
    assert records.period_bounds("survey", date(2026, 3, 15), a)[0] == datetime(2026, 3, 15)
    assert records.period_bounds("survey", date(2026, 7, 1))[0] == datetime(2026, 1, 1)       # no date: calendar
    assert records.period_bounds("survey", date(2026, 2, 27), date(2024, 2, 29))[0] == datetime(2025, 2, 28)
    with client(env, "phys", "physicist") as c:
        r = c.post("/equipment/ct1", data={"survey_date": "2024-03-15"}, follow_redirects=False)
        assert r.status_code in (200, 303)
        assert cfg.scanners["ct1"].survey_date == date(2024, 3, 15)
        page = c.get("/reviews").text
        assert "Current survey year" in page and "survey date Mar 15" in page and "no survey date" in page
        today = now_local().date()
        st, en = records.last_completed("survey", today, date(2024, 3, 15))
        assert "Survey year from Mar 15" in c.get("/reviews/ct1").text
        assert f"{st:%Y-%m-%d}" in c.get("/reviews/ct1").text
        c.post("/reviews/ct1/sign", data={"period": "survey", "d": st.date().isoformat(), "signer_role": "physicist",
                                          "attest": "1"})
        with Session() as db:
            rv = db.query(PeriodReview).filter_by(scanner_id="ct1", signer_role="physicist").one()
            assert rv.period_type == "survey" and rv.period_start == st and rv.period_end == en
        ann = c.get("/reports/ct1/annual").text
        assert "survey date Mar 15" in ann and f"{st:%Y-%m-%d}" in ann
        assert "calendar year: no survey date set" in c.get("/reports/mr1/annual").text
