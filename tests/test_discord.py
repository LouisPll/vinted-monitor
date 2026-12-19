import asyncio
import json
import time

import httpx
import pytest

from vinted_monitor.models import Channel, Item, SearchQuery
from vinted_monitor.notifiers import SessionSummary
from vinted_monitor.notifiers.discord import EMBEDS_TOTAL_LIMIT, MAX_EMBEDS, DiscordNotifier, _embed_size

WEBHOOK = "https://discord.test/api/webhooks/1/abc"
CHANNEL = Channel("Test", SearchQuery("pull"), WEBHOOK)
# Webhook dont le token est facile à repérer dans les logs
SECRET_TOKEN = "jeton-ultra-secret"
SECRET_WEBHOOK = f"https://discord.test/api/webhooks/1/{SECRET_TOKEN}"
SECRET_CHANNEL = Channel("Canal secret", SearchQuery("pull"), SECRET_WEBHOOK)
BILAN = SessionSummary("durée écoulée", normal=True, items_sent=2, cycles=3)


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


def run_notifier(
    responses: list[httpx.Response | Exception],
    action,
    status_webhook: str | None = None,
    clock=time.monotonic,
    now=time.time,
):
    """Exécute action(notifier) sur un faux Discord et renvoie les requêtes reçues.

    Une exception placée dans responses est levée à la place d'une réponse (erreur réseau).
    """
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def scenario():
        transport = httpx.MockTransport(handle)
        async with DiscordNotifier(status_webhook, transport=transport, clock=clock, now=now) as notifier:
            await action(notifier)

    asyncio.run(scenario())
    return requests


def send_result(responses: list[httpx.Response | Exception], channel: Channel = CHANNEL) -> bool:
    """Envoie une annonce sur un faux Discord et renvoie la valeur de send_item."""
    results: list[bool] = []

    async def action(notifier):
        results.append(await notifier.send_item(make_item(), channel))

    run_notifier(responses, action)
    return results[0]


class FakeClock:
    """Horloge réglée à la main, pour tester les pauses sans attendre."""

    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def send_sequence(responses: list[httpx.Response | Exception], steps: list[float]) -> tuple[list[bool], int]:
    """Envoie une annonce à chaque instant de steps, en secondes, avec le même notifier.

    Renvoie les valeurs de send_item et le nombre de requêtes reçues par Discord.
    """
    clock = FakeClock()
    results: list[bool] = []

    async def action(notifier):
        for instant in steps:
            clock.now = instant
            results.append(await notifier.send_item(make_item(), CHANNEL))

    return results, len(run_notifier(responses, action, clock=clock))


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

    assert "image" not in embed  # une clé image vide est inutile
    assert field(embed, "Publié") == "Inconnue"


def utf16_len(text: str) -> int:
    """Longueur en unités UTF-16, la mesure la plus stricte : un emoji y compte souvent pour deux."""
    return len(text.encode("utf-16-le")) // 2


def assert_dans_les_limites_de_discord(embed: dict) -> None:
    """Vérifie les limites au-delà desquelles Discord refuse l'embed (Code 400)."""
    assert utf16_len(embed["title"]) <= 256
    for f in embed["fields"]:
        assert utf16_len(f["name"]) <= 256
        assert f["value"].strip() and utf16_len(f["value"]) <= 1024
    assert utf16_len(embed["footer"]["text"]) <= 2048
    textes = [embed["title"], embed["footer"]["text"], *(f["name"] + f["value"] for f in embed["fields"])]
    assert sum(utf16_len(texte) for texte in textes) <= 6000


def test_textes_trop_longs_tronques_aux_limites_de_discord():
    item = make_item(title="Pull " * 100, brand="B" * 2000, size="S" * 1500, status="É" * 1100, price="9" * 1100)

    embed = DiscordNotifier._build_embed(item)

    assert_dans_les_limites_de_discord(embed)
    assert embed["title"].startswith("Pull Pull") and embed["title"].endswith("…")
    assert field(embed, "Marque").endswith("…")


def test_emojis_comptes_selon_la_mesure_de_discord():
    embed = DiscordNotifier._build_embed(make_item(title="👟" * 200))

    assert_dans_les_limites_de_discord(embed)
    assert embed["title"].endswith("…")


def test_texte_vide_remplace_pour_ne_pas_etre_refuse():
    embed = DiscordNotifier._build_embed(make_item(brand="   ", size=""))

    assert_dans_les_limites_de_discord(embed)
    assert (field(embed, "Marque"), field(embed, "Taille")) == ("N/A", "N/A")


def test_textes_courts_inchanges():
    embed = DiscordNotifier._build_embed(make_item())

    assert embed["title"] == "Pull en laine"
    assert field(embed, "Marque") == "Marque Test"


def test_embed_date_de_mise_a_jour_affichee_comme_telle():
    embed = DiscordNotifier._build_embed(make_item(created_at_ts=None, updated_at_ts=1700900000))

    assert "<t:1700900000:R>" in field(embed, "Mis à jour")
    assert not any("Publié" in f["name"] for f in embed["fields"])


def embed_envoye(item: Item, heure: float) -> dict:
    """Envoie une annonce à une heure donnée sur un faux Discord et renvoie l'embed reçu."""
    requests = run_notifier([httpx.Response(204)], lambda n: n.send_item(item, CHANNEL), now=lambda: heure)
    return json.loads(requests[0].content)["embeds"][0]


def test_annonce_sans_date_affiche_l_heure_de_reperage():
    # Cas actuel : Vinted ne fournit plus aucune date
    embed = embed_envoye(make_item(created_at_ts=None), heure=1700500000.7)

    assert field(embed, "Repérée") == "<t:1700500000:t> (<t:1700500000:R>)"
    assert not any("Publié" in f["name"] for f in embed["fields"])


def test_date_de_publication_prioritaire_sur_l_heure_de_reperage():
    embed = embed_envoye(make_item(created_at_ts=1700000000), heure=1700500000)

    assert "<t:1700000000:R>" in field(embed, "Publié")
    assert not any("Repérée" in f["name"] for f in embed["fields"])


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


def test_erreur_http_journalisee_sans_le_token_du_webhook(caplog):
    run_notifier([httpx.Response(404)], lambda n: n.send_item(make_item(), SECRET_CHANNEL))

    assert SECRET_TOKEN not in caplog.text
    assert "404" in caplog.text
    assert "Canal secret" in caplog.text


def test_erreur_reseau_journalisee_sans_le_token_du_webhook(caplog):
    # httpx peut inclure l'URL dans le message d'une erreur réseau
    erreur = httpx.ConnectError(f"Connexion impossible à {SECRET_WEBHOOK}")

    run_notifier([erreur], lambda n: n.send_item(make_item(), SECRET_CHANNEL))

    assert SECRET_TOKEN not in caplog.text
    assert "ConnectError" in caplog.text


def test_erreur_du_webhook_de_statut_journalisee_sans_le_token(caplog):
    run_notifier([httpx.Response(401)], lambda n: n.send_status_stop(BILAN), status_webhook=SECRET_WEBHOOK)

    assert SECRET_TOKEN not in caplog.text
    assert "401" in caplog.text


def test_envoi_reussi_renvoie_vrai():
    assert send_result([httpx.Response(204)]) is True


def test_canal_sans_webhook_renvoie_vrai():
    # Rien à envoyer : l'annonce est traitée, inutile de la retenter
    assert send_result([], Channel("Test", SearchQuery("pull"), None)) is True


def test_erreur_serveur_discord_renvoie_faux_pour_retenter():
    assert send_result([httpx.Response(503)]) is False


def test_erreur_reseau_renvoie_faux_pour_retenter():
    assert send_result([httpx.ConnectError("réseau coupé")]) is False


def test_double_429_renvoie_faux_pour_retenter():
    responses = [httpx.Response(429, json={"retry_after": 0.01}), httpx.Response(429, json={"retry_after": 0.01})]

    assert send_result(responses) is False


def test_refus_definitif_renvoie_vrai_pour_ne_pas_bloquer_le_canal(caplog):
    # Un 400 se reproduirait à chaque essai : l'annonce est abandonnée
    assert send_result([httpx.Response(400)]) is True
    assert "abandonné" in caplog.text


def test_message_de_statut():
    requests = run_notifier([httpx.Response(204)], lambda n: n.send_status_start(3), status_webhook=WEBHOOK)

    assert "3 minutes" in json.loads(requests[0].content)["embeds"][0]["description"]


def test_message_de_statut_sans_limite_de_duree():
    requests = run_notifier([httpx.Response(204)], lambda n: n.send_status_start(0), status_webhook=WEBHOOK)

    description = json.loads(requests[0].content)["embeds"][0]["description"]
    assert "sans limite de durée" in description and "0 minutes" not in description


def test_pas_de_statut_sans_webhook():
    requests = run_notifier([], lambda n: n.send_status_start(3))

    assert requests == []


def message_de_fin(summary: SessionSummary) -> str:
    requests = run_notifier([httpx.Response(204)], lambda n: n.send_status_stop(summary), status_webhook=WEBHOOK)
    return json.loads(requests[0].content)["embeds"][0]["description"]


def test_message_de_fin_avec_le_motif_et_le_bilan():
    message = message_de_fin(SessionSummary("durée écoulée", normal=True, items_sent=12, cycles=18))

    assert message == "🔴 **Bot arrêté : durée écoulée.**\n12 annonces envoyées en 18 cycles."


def test_message_de_fin_apres_une_erreur_signale_l_interruption():
    message = message_de_fin(SessionSummary("blocage anti-bot", normal=False, items_sent=1, cycles=0))

    # Singulier pour 0 et 1, comme en français
    assert message == "⚠️ **Bot arrêté : blocage anti-bot.**\n1 annonce envoyée en 0 cycle."


def test_message_de_statut_perdu_garde_dans_les_logs(caplog):
    async def action(notifier):
        await notifier.send_status_stop(BILAN)  # 503 : le webhook de statut est mis en pause
        await notifier.send_status_stop(BILAN)  # webhook en pause : sauté sans requête

    requests = run_notifier([httpx.Response(503)], action, status_webhook=SECRET_WEBHOOK)

    assert len(requests) == 1
    assert caplog.text.count("Message de statut non envoyé : 🔴 **Bot arrêté : durée écoulée.**") == 2
    assert SECRET_TOKEN not in caplog.text


def test_delai_429_lu_dans_l_en_tete_retry_after():
    # Corps illisible : seul l'en-tête donne le délai
    responses = [httpx.Response(429, headers={"Retry-After": "0"}, text="trop de requêtes"), httpx.Response(204)]

    assert send_result(responses) is True


def test_webhook_en_panne_mis_en_pause_sans_nouvelle_requete():
    results, requests = send_sequence([httpx.Response(503), httpx.Response(204)], steps=[0, 1, 5])

    # Échec à 0 s, donc 5 s de pause : l'envoi à 1 s est différé sans requête, celui à 5 s réussit
    assert results == [False, False, True]
    assert requests == 2


def test_pause_doublee_a_chaque_echec_consecutif_puis_remise_a_zero():
    responses = [httpx.Response(503), httpx.Response(503), httpx.Response(204), httpx.Response(503)]

    results, requests = send_sequence(responses, steps=[0, 5, 14, 15, 15.1, 20])

    # Pauses de 5 s puis 10 s ; le succès à 15 s remet le compteur à zéro, d'où 5 s après l'échec suivant
    assert results == [False, False, False, True, False, False]
    assert requests == 4


def test_429_long_met_le_webhook_en_pause_sans_bloquer_le_cycle():
    responses = [httpx.Response(429, json={"retry_after": 60}), httpx.Response(204)]

    results, requests = send_sequence(responses, steps=[0, 30, 60])

    assert results == [False, False, True]
    assert requests == 2


def test_refus_definitif_ne_met_pas_le_webhook_en_pause():
    results, requests = send_sequence([httpx.Response(400), httpx.Response(204)], steps=[0, 0])

    assert results == [True, True]
    assert requests == 2


def annonces(count: int, **overrides) -> list[Item]:
    return [make_item(id=str(i), url=f"https://www.vinted.fr/items/{i}", **overrides) for i in range(count)]


def batch_result(responses: list[httpx.Response | Exception], items: list[Item], channel: Channel = CHANNEL):
    """Envoie une liste d'annonces sur un faux Discord. Renvoie la valeur de send_items et les embeds de chaque
    requête reçue."""
    results: list[int] = []

    async def action(notifier):
        results.append(await notifier.send_items(items, channel))

    requests = run_notifier(responses, action)
    return results[0], [json.loads(request.content)["embeds"] for request in requests]


def test_taille_d_un_embed_comptee_comme_discord():
    embed = {"title": "ab", "fields": [{"name": "c", "value": "d👟"}], "footer": {"text": "e"}, "color": 1}

    # Un emoji compte pour deux, les nombres et les liens ne comptent pas
    assert _embed_size(embed) == 7


def test_annonces_groupees_par_dix_dans_un_meme_message():
    handled, messages = batch_result([httpx.Response(204)], annonces(12))

    assert handled == MAX_EMBEDS
    assert len(messages) == 1
    assert [embed["footer"]["text"] for embed in messages[0]] == [f"ID: {i}" for i in range(MAX_EMBEDS)]


def test_message_groupe_limite_au_total_de_caracteres_de_discord():
    longues = annonces(MAX_EMBEDS, title="T" * 256, brand="M" * 1024)
    taille = _embed_size(DiscordNotifier._build_embed(longues[0]))

    handled, messages = batch_result([httpx.Response(204)], longues)

    # Autant d'annonces que la limite le permet, au moins deux et moins de dix
    assert handled == len(messages[0]) == EMBEDS_TOTAL_LIMIT // taille
    assert 1 < handled < MAX_EMBEDS
    assert sum(_embed_size(embed) for embed in messages[0]) <= EMBEDS_TOTAL_LIMIT


def test_message_groupe_en_echec_temporaire_aucune_annonce_traitee():
    handled, messages = batch_result([httpx.Response(500)], annonces(3))

    assert handled == 0
    assert len(messages) == 1


def test_message_groupe_refuse_renvoye_annonce_par_annonce(caplog):
    # Une annonce invalide fait refuser tout le message : seule celle-ci doit être perdue
    responses = [httpx.Response(400), httpx.Response(204), httpx.Response(400), httpx.Response(204)]

    handled, messages = batch_result(responses, annonces(3))

    assert handled == 3
    assert [len(embeds) for embeds in messages] == [3, 1, 1, 1]
    assert "renvoyées une à une" in caplog.text


def test_renvoi_annonce_par_annonce_interrompu_par_un_echec_temporaire():
    responses = [httpx.Response(400), httpx.Response(204), httpx.Response(500)]

    handled, messages = batch_result(responses, annonces(3))

    # Seule la première est traitée : les deux suivantes attendent la fin de la pause du webhook
    assert handled == 1
    assert len(messages) == 3


def test_canal_sans_webhook_toutes_les_annonces_traitees_sans_envoi():
    handled, messages = batch_result([], annonces(12), Channel("Test", SearchQuery("pull"), None))

    assert handled == 12
    assert messages == []


@pytest.mark.parametrize("code", [401, 403, 404])
def test_webhook_supprime_ou_invalide_aucune_annonce_abandonnee(code, caplog):
    # C'est le webhook qui est refusé, pas les annonces : elles repartiront une fois son URL corrigée
    handled, messages = batch_result([httpx.Response(code)], annonces(3))

    assert handled == 0
    assert len(messages) == 1  # pas de renvoi annonce par annonce vers un webhook mort
    assert "webhook supprimé ou URL invalide" in caplog.text


def test_webhook_invalide_mis_en_pause():
    results, requests = send_sequence([httpx.Response(404)], steps=[0, 1])

    assert results == [False, False]
    assert requests == 1
