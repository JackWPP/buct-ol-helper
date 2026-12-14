"""测试夹具：每个用例使用独立的临时 SQLite 数据库（不碰 data/app.db）。"""
from __future__ import annotations

import pytest

from app import config as config_module
from app import db as db_module


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("YKT_CONFIG", str(cfg_file))
    monkeypatch.setenv("YKT_DATA_DIR", str(tmp_path))
    config_module._config = None
    config_module._config_path = None
    config_module.load_config(force=True)
    db_module._engine = None
    db_module._SessionLocal = None
    db_module.init_db()
    try:
        yield tmp_path
    finally:
        if db_module._engine is not None:
            db_module._engine.dispose()
        db_module._engine = None
        db_module._SessionLocal = None
        config_module._config = None
        config_module._config_path = None
