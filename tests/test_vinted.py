import asyncio

import httpx
import pytest

from vinted_monitor.models import Channel, SearchQuery
from vinted_monitor.vinted import AntiBotBlockError, ApiFormatError, RateLimitError, VintedClient, VintedError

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


def fetch(server: FakeVintedServer, page: int = 1):
    async def scenario():
        async with VintedClient(transport=httpx.MockTransport(server.handle)) as client:
            return await client.fetch(CHANNEL, page)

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


def test_page_demandee_envoyee_a_l_api():
    server = FakeVintedServer([httpx.Response(403), httpx.Response(200, json=API_PAYLOAD)])

    fetch(server, page=2)

    # La page est conservée lors du nouvel essai qui suit le renouvellement de session
    assert [request.url.params["page"] for request in server.api_requests] == ["2", "2"]


def test_403_renouvelle_la_session_puis_reussit():
    server = FakeVintedServer([httpx.Response(403), httpx.Response(200, json=API_PAYLOAD)])

    items = fetch(server)

    assert len(items) == 1
    assert server.home_visits == 2  # session initiale + renouvellement
    assert len(server.api_requests) == 2


class ExpiredSessionServer:
    """Refuse l'API tant que la session n'a pas été renouvelée une fois après la visite initiale.

    Le statut est décidé à l'arrivée de la requête, puis la réponse attend un tour de boucle :
    les requêtes de plusieurs canaux partent donc avec les mêmes cookies expirés.
    refresh_status est le code renvoyé par la page d'accueil lors des renouvellements.
    """

    def __init__(self, refresh_status: int = 200):
        self.refresh_status = refresh_status
        self.home_visits = 0
        self.renewed = False

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.vinted.fr":
            self.home_visits += 1
            if self.home_visits == 1:
                return httpx.Response(200)
            self.renewed = self.refresh_status == 200
            return httpx.Response(self.refresh_status)
        status = 200 if self.renewed else 403
        await asyncio.sleep(0)
        return httpx.Response(status, json=API_PAYLOAD)


def test_un_seul_renouvellement_quand_plusieurs_canaux_sont_refuses():
    server = ExpiredSessionServer()
    channels = [Channel(name, SearchQuery(name), None) for name in ("A", "B", "C")]

    async def scenario():
        async with VintedClient(transport=httpx.MockTransport(server.handle)) as client:
            return await asyncio.gather(*(client.fetch(channel) for channel in channels))

    results = asyncio.run(scenario())

    assert [[item.id for item in items] for items in results] == [["1"], ["1"], ["1"]]
    assert server.home_visits == 2  # visite initiale, puis un seul renouvellement pour les trois canaux


def test_renouvellement_en_echec_partage_par_les_canaux_en_attente():
    server = ExpiredSessionServer(refresh_status=503)
    channels = [Channel(name, SearchQuery(name), None) for name in ("A", "B", "C")]

    async def scenario():
        async with VintedClient(transport=httpx.MockTransport(server.handle)) as client:
            return await asyncio.gather(*(client.fetch(channel) for channel in channels), return_exceptions=True)

    results = asyncio.run(scenario())

    # Une maintenance n'est pas un blocage, et les canaux en attente ne retentent pas la page d'accueil
    assert all(isinstance(result, VintedError) for result in results)
    assert not any(isinstance(result, AntiBotBlockError) for result in results)
    assert server.home_visits == 2


def test_403_persistant_leve_un_blocage():
    server = FakeVintedServer([httpx.Response(403), httpx.Response(403)])

    with pytest.raises(AntiBotBlockError):
        fetch(server)


def test_page_d_accueil_inaccessible():
    server = FakeVintedServer([], home_status=403)

    with pytest.raises(AntiBotBlockError):
        fetch(server)


def test_page_d_accueil_en_maintenance_n_est_pas_un_blocage():
    server = FakeVintedServer([], home_status=503)

    with pytest.raises(VintedError) as excinfo:
        fetch(server)

    assert not isinstance(excinfo.value, AntiBotBlockError)


def test_page_d_accueil_limitee_leve_une_limitation_de_debit():
    server = FakeVintedServer([], home_status=429)

    with pytest.raises(RateLimitError):
        fetch(server)


def test_429_transmet_le_delai_demande():
    server = FakeVintedServer([httpx.Response(429, headers={"Retry-After": "30"})])

    with pytest.raises(RateLimitError) as excinfo:
        fetch(server)

    assert excinfo.value.retry_after == 30


@pytest.mark.parametrize("headers", [{}, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, {"Retry-After": "nan"}])
def test_429_sans_delai_lisible(headers):
    server = FakeVintedServer([httpx.Response(429, headers=headers)])

    with pytest.raises(RateLimitError) as excinfo:
        fetch(server)

    assert excinfo.value.retry_after is None


def test_erreur_serveur():
    server = FakeVintedServer([httpx.Response(503)])

    with pytest.raises(VintedError):
        fetch(server)


def test_reponse_non_json():
    server = FakeVintedServer([httpx.Response(200, content=b"<html>maintenance</html>")])

    with pytest.raises(VintedError):
        fetch(server)


def test_annonce_malformee_ignoree_sans_perdre_les_autres(caplog):
    payload = {"items": [{"id": 1}, {"id": 2, "photo": "pas un objet"}, {"id": 3}]}
    server = FakeVintedServer([httpx.Response(200, json=payload)])

    items = fetch(server)

    assert [item.id for item in items] == ["1", "3"]
    assert "Annonce ignorée" in caplog.text and "Test" in caplog.text


def test_annonce_sans_identifiant_ignoree():
    payload = {"items": [{"title": "Sans identifiant"}, {"id": 2}]}
    server = FakeVintedServer([httpx.Response(200, json=payload)])

    items = fetch(server)

    # Sans ce filtre, elle recevrait l'ID "None" et serait dédupliquée avec toutes les autres
    assert [item.id for item in items] == ["2"]


def test_reponse_json_qui_n_est_pas_un_objet():
    server = FakeVintedServer([httpx.Response(200, json=[{"id": 1}])])

    with pytest.raises(VintedError):
        fetch(server)


def test_toutes_les_annonces_rejetees_levent_une_erreur_de_format(caplog):
    # Format entièrement changé : plus aucune annonce n'a d'identifiant
    payload = {"items": [{"item_id": 1, "name": "Pull"}, {"item_id": 2, "name": "Veste"}]}
    server = FakeVintedServer([httpx.Response(200, json=payload)])

    with pytest.raises(ApiFormatError, match="les 2 annonces rejetées"):
        fetch(server)
    assert "Annonce ignorée" not in caplog.text  # une seule erreur pour le canal, pas un avertissement par annonce


def test_reponse_sans_liste_d_annonces_leve_une_erreur_de_format():
    server = FakeVintedServer([httpx.Response(200, json={"results": [{"id": 1}]})])

    with pytest.raises(ApiFormatError):
        fetch(server)


def test_recherche_sans_resultat_n_est_pas_une_erreur():
    # Forme renvoyée par l'API réelle pour une recherche sans résultat (vérifiée le 19/12/2026)
    server = FakeVintedServer([httpx.Response(200, json={"items": [], "pagination": {}})])

    assert fetch(server) == []


def test_liste_d_annonces_nulle_donne_une_liste_vide():
    server = FakeVintedServer([httpx.Response(200, json={"items": None})])

    assert fetch(server) == []
