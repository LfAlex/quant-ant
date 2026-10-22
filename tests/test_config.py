from pathlib import Path

import pytest
from pydantic import ValidationError

from quant.core.config import Settings


def test_settings_loads_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("QUANT_DATABASE_URL", "postgresql://quant:pw@localhost:5432/quant")
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))

    settings = Settings(_env_file=None)

    assert settings.database_url == "postgresql://quant:pw@localhost:5432/quant"
    assert settings.data_dir == tmp_path


def test_settings_defaults(monkeypatch):
    monkeypatch.setenv("QUANT_DATABASE_URL", "postgresql://quant:pw@localhost:5432/quant")
    monkeypatch.delenv("QUANT_DINGTALK_WEBHOOK_URL", raising=False)

    settings = Settings(_env_file=None)

    assert settings.log_level == "INFO"
    assert settings.timezone == "Asia/Shanghai"
    assert settings.data_dir == Path("data")
    assert settings.dingtalk_webhook_url is None


def test_settings_requires_database_url(monkeypatch):
    monkeypatch.delenv("QUANT_DATABASE_URL", raising=False)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)
