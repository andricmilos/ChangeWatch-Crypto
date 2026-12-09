import logging
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as app_package
from app import __version__
from app.api.dependencies import get_market_service
from app.config import Settings
from app.main import app
from app.services.market_data_service import MarketDataService


@pytest.fixture
def client():
    # Never started, so there is no Binance connection.
    service = MarketDataService(Settings(_env_file=None))
    original_overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_market_service] = lambda: service
    # No `with` block: the lifespan (and the real Binance client) does not start.
    yield TestClient(app)
    app.dependency_overrides.clear()
    app.dependency_overrides.update(original_overrides)


def test_health_answers_200_without_exchange_connection(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "degraded",
        "version": __version__,
        "exchange_connection": "stopped",
        "seconds_since_last_message": None,
    }


def test_version_comes_from_pyproject():
    pyproject = tomllib.loads(Path("pyproject.toml").read_text())

    assert __version__ == pyproject["project"]["version"]


def test_health_reports_version(client):
    assert client.get("/health").json()["version"] == __version__


@pytest.mark.parametrize("content", [None, "not [valid toml", "[project]\nname = 'x'\n"])
def test_unreadable_pyproject_gives_unknown_version(tmp_path, monkeypatch, caplog, content):
    path = tmp_path / "pyproject.toml"
    if content is not None:
        path.write_text(content)
    monkeypatch.setattr(app_package, "PYPROJECT_PATH", path)

    with caplog.at_level(logging.WARNING, logger="app"):
        assert app_package.read_version() == "unknown"
    assert "Cannot read the version" in caplog.text
