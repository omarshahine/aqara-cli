from pathlib import Path
from unittest.mock import Mock

import pytest

from aqara_cli import api, config


@pytest.fixture(autouse=True)
def isolated_credentials(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: cls(home)))
    monkeypatch.setenv("AQARA_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(config, "CREDENTIALS_FILE", tmp_path / "credentials.json")
    for key in api.ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key.lower(), raising=False)

    network = Mock(side_effect=AssertionError("Unexpected API request"))
    monkeypatch.setattr(api, "urlopen", network)
    monkeypatch.setattr("urllib.request.urlopen", network)
    yield
    network.assert_not_called()
