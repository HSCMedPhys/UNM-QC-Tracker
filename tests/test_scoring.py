from qcapp.config import MetricDef
from qcapp.scoring import overall, score


def test_nominal_tolerance():
    m = MetricDef("w", "w", nominal=0, warn=4, fail=7)
    assert score(m, 3.9)[0] == "pass"
    assert score(m, -4.5)[0] == "warn"
    assert score(m, 7.1)[0] == "fail"


def test_bounds():
    m = MetricDef("piu", "piu", warn_low=89, fail_low=87.5)
    assert score(m, 92)[0] == "pass"
    assert score(m, 88)[0] == "warn"
    assert score(m, 87)[0] == "fail"


def test_relative_baseline():
    m = MetricDef("snr", "snr", baseline={"warn": 0.1, "fail": 0.2, "relative": True})
    assert score(m, 95, None)[0] == "info"  # no baseline yet
    assert score(m, 95, 100) == ("pass", 100)
    assert score(m, 85, 100)[0] == "warn"
    assert score(m, 125, 100)[0] == "fail"


def test_absolute_baseline():
    m = MetricDef("f", "f", baseline={"warn": 100, "fail": 200, "relative": False})
    assert score(m, 63876550, 63876500)[0] == "pass"
    assert score(m, 63876650, 63876500)[0] == "warn"
    assert score(m, 63876750, 63876500)[0] == "fail"


def test_missing_and_tracked():
    assert score(MetricDef("k", "k"), 120)[0] == "info"
    assert score(MetricDef("k", "k", fail_high=0), None)[0] == "missing"


def test_overall():
    assert overall(["pass", "info", "missing"]) == "pass"
    assert overall(["pass", "warn"]) == "warn"
    assert overall(["warn", "fail", "pass"]) == "fail"
