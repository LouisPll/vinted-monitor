import asyncio
import json

import httpx

from vinted_monitor.models import Channel, Item, SearchQuery
from vinted_monitor.notifiers.discord import DiscordNotifier

WEBHOOK = "https://discord.test/api/webhooks/1/abc"
CHANNEL = Channel("Test", SearchQuery("pull"), WEBHOOK)


def make_item(**overrides) -> Item:
    data = {
        "id": "42",
        "title": "Pull en laine",
        "price": "25.0",
        "currency": "EUR",
        "size": "M",
        "brand": "Marque Test",
        "status": "Bon état",
        "url": "https://www.vinted.fr/items/42",
        "photo_url": "https://images.example/42.jpg",
        "created_at_ts": 1700000000,
    }
    data.update(overrides)
    return Item(**data)


def field(embed: dict, label: str) -> str:
    return next(f["value"] for f in embed["fields"] if label in f["name"])


def run_notifier(responses: list[httpx.Response], action, status_webhook: str | None = None):
    """Exécute action(notifier) sur un faux Discord et renvoie les requêtes reçues."""
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return responses.pop(0)

    async def scenario():
        async with DiscordNotifier(status_webhook, transport=httpx.MockTransport(handle)) as notifier:
            await action(notifier)

    asyncio.run(scenario())
    return requests


def test_embed_complet():
    embed = DiscordNotifier._build_embed(make_item())

    assert embed["title"] == "Pull en laine"
    assert embed["url"] == "https://www.vinted.fr/items/42"
    assert embed["image"] == {"url": "https://images.example/42.jpg"}
    assert field(embed, "Prix") == "25.0 EUR"
    assert field(embed, "Taille") == "M"
    assert "<t:1700000000:R>" in field(embed, "Publié")


def test_embed_sans_photo_ni_date():
    embed = DiscordNotifier._build_embed(make_item(photo_url=None, created_at_ts=None))

    assert embed["image"] == {}
    assert field(embed, "Publié") == "Inconnue"


def test_annonce_envoyee_au_webhook_du_canal():
    requests = run_notifier([httpx.Response(204)], lambda n: n.send_item(make_item(), CHANNEL))

    assert len(requests) == 1
    assert str(requests[0].url) == WEBHOOK
    assert json.loads(requests[0].content)["embeds"][0]["title"] == "Pull en laine"


def test_canal_sans_webhook_rien_n_est_envoye():
    channel = Channel("Test", SearchQuery("pull"), None)

    requests = run_notifier([], lambda n: n.send_item(make_item(), channel))

    assert requests == []


def test_limite_429_attend_puis_reessaie():
    responses = [httpx.Response(429, json={"retry_after": 0.01}), httpx.Response(204)]

    requests = run_notifier(responses, lambda n: n.send_item(make_item(), CHANNEL))

    assert len(requests) == 2


def test_erreur_discord_journalisee_sans_crash(caplog):
    run_notifier([httpx.Response(500)], lambda n: n.send_item(make_item(), CHANNEL))

    assert "Erreur d'envoi Discord" in caplog.text


def test_message_de_statut():
    requests = run_notifier([httpx.Response(204)], lambda n: n.send_status_start(3), status_webhook=WEBHOOK)

    assert "3 minutes" in json.loads(requests[0].content)["embeds"][0]["description"]


def test_pas_de_statut_sans_webhook():
    requests = run_notifier([], lambda n: n.send_status_start(3))

    assert requests == []
