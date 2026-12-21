import shutil
from pathlib import Path

import pytest
import yaml

from qcapp.config import load_config
from qcapp.db import make_engine, make_sessionmaker
from qcapp.pipeline import Pipeline

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated config + database + pipeline in a temp directory."""
    raw = yaml.safe_load((ROOT / "config" / "qc_config.example.yaml").read_text())
    raw["data_dir"] = str(tmp_path / "data")
    raw["receiver"]["series_settle_seconds"] = 1
    raw["receiver"]["port"] = 0
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    cfg_file = cfg_dir / "qc_config.yaml"
    cfg_file.write_text(yaml.safe_dump(raw))
    monkeypatch.delenv("QC_DB_URL", raising=False)
    monkeypatch.delenv("QC_DATA_DIR", raising=False)
    cfg = load_config(cfg_file)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    engine = make_engine(cfg.db_url)
    Session = make_sessionmaker(engine)
    pipe = Pipeline(cfg, Session)
    yield cfg, Session, pipe
    engine.dispose()
    shutil.rmtree(tmp_path, ignore_errors=True)
