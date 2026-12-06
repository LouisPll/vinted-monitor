import asyncio

import httpx
import pytest

from vinted_monitor.models import Channel, SearchQuery
from vinted_monitor.vinted import AntiBotBlockError, VintedClient, VintedError

CHANNEL = Channel("Test", SearchQuery("pull", size_ids=(207, 208)), None)
API_PAYLOAD = {"items": [{"id": 1, "title": "Pull", "price": {"amount": "10", "currency_code": "EUR"}}]}


class FakeVintedServer:
    """Simule le site (page d'accueil) et l'API (liste de réponses successives)."""

    def __init__(self, api_responses: list[httpx.Response], home_status: int = 200):
        self.api_responses = list(api_responses)
        self.home_status = home_status
        self.home_visits = 0
        self.api_requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.vinted.fr":
            self.home_visits += 1
            return httpx.Response(self.home_status)
        self.api_requests.append(request)
        return self.api_responses.pop(0)


def fetch(server: FakeVintedServer):
    async def scenario():
        async with VintedClient(transport=httpx.MockTransport(server.handle)) as client:
            return await client.fetch(CHANNEL)

    return asyncio.run(scenario())


def test_reponse_valide():
    server = FakeVintedServer([httpx.Response(200, json=API_PAYLOAD)])

    items = fetch(server)

    assert [item.id for item in items] == ["1"]
    assert server.home_visits == 1  # cookies de session invitée récupérés au démarrage


def test_criteres_envoyes_a_l_api():
    server = FakeVintedServer([httpx.Response(200, json=API_PAYLOAD)])

    fetch(server)

    params = server.api_requests[0].url.params
    assert params["search_text"] == "pull"
    assert params.get_list("size_ids[]") == ["207", "208"]


def test_403_renouvelle_la_session_puis_reussit():
    server = FakeVintedServer([httpx.Response(403), httpx.Response(200, json=API_PAYLOAD)])

    items = fetch(server)

    assert len(items) == 1
    assert server.home_visits == 2  # session initiale + renouvellement
    assert len(server.api_requests) == 2


def test_403_persistant_leve_un_blocage():
    server = FakeVintedServer([httpx.Response(403), httpx.Response(403)])

    with pytest.raises(AntiBotBlockError):
        fetch(server)


def test_page_d_accueil_inaccessible():
    server = FakeVintedServer([], home_status=403)

    with pytest.raises(AntiBotBlockError):
        fetch(server)


def test_erreur_serveur():
    server = FakeVintedServer([httpx.Response(503)])

    with pytest.raises(VintedError):
        fetch(server)


def test_reponse_non_json():
    server = FakeVintedServer([httpx.Response(200, content=b"<html>maintenance</html>")])

    with pytest.raises(VintedError):
        fetch(server)
