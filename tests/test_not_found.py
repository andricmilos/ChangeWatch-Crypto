import pytest
from fastapi.testclient import TestClient

from app.api.dependencies import get_market_service
from app.config import Settings
from app.main import app
from app.services.market_data_service import MarketDataService


@pytest.fixture
def client():
    # Never started, so there is no Binance connection.
    service = MarketDataService(Settings(_env_file=None))
    app.dependency_overrides[get_market_service] = lambda: service
    # No `with` block: the lifespan (and the real Binance client) does not start.
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_unknown_api_path_is_json_404(client):
    response = client.get("/api/ne-postoji")

    assert response.status_code == 404
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"detail": "Nepostojeća API adresa"}


def test_wrong_method_on_api_path_is_json_405_with_allow(client):
    response = client.delete("/api/markets")

    assert response.status_code == 405
    assert response.json() == {"detail": "Metoda nije dozvoljena"}
    assert response.headers["allow"] == "GET"


def test_unknown_page_is_html_404_with_link_back(client):
    response = client.get("/ne-postoji")

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")
    assert "<title>Stranica ne postoji · ChangeWatch</title>" in response.text
    assert '<a class="back-link" href="/">← Nazad na dashboard</a>' in response.text
    assert 'id="connection-indicator"' not in response.text


def test_route_own_404_keeps_its_message(client):
    response = client.get("/api/markets/DOGEEUR")

    assert response.status_code == 404
    assert response.json() == {"detail": "Unknown symbol: DOGEEUR"}


def test_unknown_pair_page_keeps_its_message(client):
    response = client.get("/pair/XRPEUR")

    assert response.status_code == 404
    assert "Par „XRPEUR” nije među podržanim parovima." in response.text
