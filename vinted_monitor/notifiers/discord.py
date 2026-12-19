import asyncio
import logging
import math
import time
from collections.abc import Callable, Sequence
from enum import Enum

import httpx

from vinted_monitor.models import Channel, Item
from vinted_monitor.notifiers.base import SessionSummary

log = logging.getLogger(__name__)

BOT_NAME = "Vinted Monitor"

MAX_INLINE_WAIT = 5.0  # Délai 429 maximal (s) attendu sur place avant un nouvel essai immédiat
BASE_PAUSE = 5.0       # Pause (s) d'un webhook après un premier échec temporaire, doublée à chaque échec suivant
MAX_PAUSE = 300.0      # Pause maximale (s), hors délai plus long demandé par Discord

# Limites de Discord : un embed qui en dépasse une est refusé (Code 400) et l'annonce n'est jamais publiée
TITLE_LIMIT = 256
FIELD_VALUE_LIMIT = 1024
FOOTER_LIMIT = 2048
MAX_EMBEDS = 10            # embeds par message
INVALID_WEBHOOK_CODES = (401, 403, 404)  # webhook supprimé, ou URL mal recopiée dans .env
EMBEDS_TOTAL_LIMIT = 6000  # caractères de texte, tous les embeds d'un message confondus


class Delivery(Enum):
    """Issue d'un envoi vers un webhook."""

    SENT = "envoyé"
    REFUSED = "refusé définitivement"  # message invalide (400...) : réessayer donnerait le même refus
    RETRY = "échec temporaire"        # réseau, 5xx, 429, webhook invalide : le webhook est mis en pause


def _utf16_len(text: str) -> int:
    """Longueur en unités UTF-16, la mesure la plus stricte : un emoji y compte souvent pour deux."""
    return len(text.encode("utf-16-le")) // 2


def _embed_size(embed: dict) -> int:
    """Texte d'un embed compté dans la limite commune à tous les embeds d'un message."""
    texts = [embed.get("title", ""), embed.get("description", ""), embed.get("footer", {}).get("text", "")]
    texts += [field["name"] + field["value"] for field in embed.get("fields", [])]
    return sum(_utf16_len(text) for text in texts)


def _plural(count: int) -> str:
    """Marque du pluriel en français : « 0 annonce », « 1 annonce », « 2 annonces »."""
    return "s" if count > 1 else ""


def _fit(text: object, limit: int) -> str:
    """Tronque un texte à une limite de Discord, avec des points de suspension.

    Un texte vide devient « N/A », car Discord refuse aussi un champ vide.
    """
    text = str(text).strip() or "N/A"
    if _utf16_len(text) <= limit:
        return text
    text = text[: limit - 1]
    while _utf16_len(text) > limit - 1:
        text = text[:-1]
    return text.rstrip() + "…"


class DiscordNotifier:
    """Implémentation Discord du Notifier : un webhook par canal + un webhook de statut."""

    def __init__(
        self,
        status_webhook: str | None,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,  # permet d'injecter un faux réseau en test
        clock: Callable[[], float] = time.monotonic,  # permet de simuler le temps qui passe en test
        now: Callable[[], float] = time.time,  # heure réelle, affichée dans les messages ; fixée en test
    ):
        self.status_webhook = status_webhook
        # Un seul client réutilisé pour tous les envois (connexion conservée)
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport)
        self._clock = clock
        self._now = now
        # Par webhook : échecs temporaires consécutifs, et instant avant lequel aucun envoi n'est tenté
        self._failures: dict[str, int] = {}
        self._paused_until: dict[str, float] = {}

    async def __aenter__(self) -> "DiscordNotifier":
        return self

    async def __aexit__(self, *exc) -> None:
        await self._client.aclose()

    async def send_item(self, item: Item, channel: Channel) -> bool:
        return await self.send_items([item], channel) == 1

    async def send_items(self, items: Sequence[Item], channel: Channel) -> int:
        """Publie jusqu'à 10 annonces par message, dans les limites de taille de Discord (voir BatchNotifier)."""
        if not channel.webhook_url:
            return len(items)
        # Une annonce est envoyée dans le cycle qui vient de la charger : l'heure d'envoi est celle de son repérage
        spotted_at = int(self._now())
        embeds: list[dict] = []
        size = 0
        for item in items[:MAX_EMBEDS]:
            embed = self._build_embed(item, spotted_at=spotted_at)
            if embeds and size + _embed_size(embed) > EMBEDS_TOTAL_LIMIT:
                break
            embeds.append(embed)
            size += _embed_size(embed)

        delivery = await self._post(channel.webhook_url, {"embeds": embeds}, channel.name)
        if delivery is Delivery.RETRY:
            return 0
        if delivery is Delivery.REFUSED and len(embeds) > 1:
            # Un seul embed invalide fait refuser tout le message : chacun repart seul, pour ne perdre que lui
            log.warning("[%s] Message groupé refusé, ses %s annonces renvoyées une à une", channel.name, len(embeds))
            for sent, embed in enumerate(embeds):
                if await self._post(channel.webhook_url, {"embeds": [embed]}, channel.name) is Delivery.RETRY:
                    return sent
        return len(embeds)

    async def send_status_start(self, minutes: int) -> None:
        duration = f"pour une session de {minutes} minutes" if minutes else "sans limite de durée"
        await self._send_status(f"🟢 **Bot lancé {duration}.**", 0x2ECC71)

    async def send_status_stop(self, summary: SessionSummary) -> None:
        # Une interruption sur erreur se distingue au premier coup d'œil d'une fin prévue
        icon = "🔴" if summary.normal else "⚠️"
        items = f"{summary.items_sent} annonce{_plural(summary.items_sent)} envoyée{_plural(summary.items_sent)}"
        cycles = f"{summary.cycles} cycle{_plural(summary.cycles)}"
        await self._send_status(f"{icon} **Bot arrêté : {summary.reason}.**\n{items} en {cycles}.", 0xE74C3C)

    async def _send_status(self, description: str, color: int) -> None:
        if self.status_webhook:
            payload = {"username": BOT_NAME, "embeds": [{"description": description, "color": color}]}
            # Webhook en pause ou en échec : le message est perdu, on le garde au moins dans les logs
            if await self._post(self.status_webhook, payload, "statut") is Delivery.RETRY:
                log.warning("Message de statut non envoyé : %s", description.replace("\n", " "))

    @staticmethod
    def _build_embed(item: Item, spotted_at: int | None = None) -> dict:
        # Chaque date sous son vrai nom : mise en ligne, sinon mise à jour, sinon heure de repérage par le bot.
        # Vinted ne fournit plus aucune des deux premières depuis décembre 2026 : c'est l'heure de repérage qui
        # s'affiche, quelques secondes après la mise en ligne tant que le bot tourne
        if item.created_at_ts:
            date_name, timestamp = "🕒 Publié à", item.created_at_ts
        elif item.updated_at_ts:
            date_name, timestamp = "🕒 Mis à jour à", item.updated_at_ts
        elif spotted_at:
            date_name, timestamp = "🕒 Repérée à", spotted_at
        else:
            date_name, timestamp = "🕒 Publié à", None
        date = f"<t:{timestamp}:t> (<t:{timestamp}:R>)" if timestamp else "Inconnue"

        values = {
            "🏷️ Marque": item.brand,
            "💰 Prix": f"{item.price} {item.currency}",
            "📏 Taille": item.size,
            "✨ État": item.status,
            date_name: date,
        }
        embed = {
            "title": _fit(item.title, TITLE_LIMIT),
            "url": item.url,
            "color": 0x09B1BA,
            "fields": [
                {"name": name, "value": _fit(value, FIELD_VALUE_LIMIT), "inline": True}
                for name, value in values.items()
            ],
            "footer": {"text": _fit(f"ID: {item.id}", FOOTER_LIMIT)},
        }
        if item.photo_url:
            embed["image"] = {"url": item.photo_url}
        return embed

    async def _post(self, webhook_url: str, payload: dict, label: str) -> Delivery:
        """POST vers un webhook ; en cas de 429 court, attend le délai demandé puis réessaie une fois.

        Renvoie RETRY après un échec temporaire (réseau, 5xx, 429 persistant), à retenter plus tard. Le webhook
        est alors mis en pause : ses envois sont différés sans requête, pour ne pas ralentir chaque cycle.
        Un webhook supprimé ou mal recopié (401, 403, 404) est traité de même : c'est lui qui est refusé, pas
        le message, et les annonces repartiront une fois son URL corrigée.
        Renvoie REFUSED après un refus définitif du message (autre 4xx) : réessayer donnerait le même refus.

        L'URL d'un webhook contient son token secret : elle ne doit jamais apparaître dans les logs.
        Les messages d'exception httpx l'incluent, d'où le code HTTP ou le type d'erreur seul.
        """
        if self._clock() < self._paused_until.get(webhook_url, 0):
            return Delivery.RETRY
        try:
            res = await self._client.post(webhook_url, json=payload)
            delay = self._retry_after(res) if res.status_code == 429 else None
            if delay is not None and delay <= MAX_INLINE_WAIT:
                log.warning("[%s] Limite Discord atteinte, nouvel essai dans %.1fs", label, delay)
                await asyncio.sleep(delay)
                res = await self._client.post(webhook_url, json=payload)
        except httpx.HTTPError as e:
            return self._pause(webhook_url, label, type(e).__name__)

        if res.status_code == 429:
            return self._pause(webhook_url, label, "Code 429", minimum=self._retry_after(res) or 0)
        if res.status_code >= 500:
            return self._pause(webhook_url, label, f"Code {res.status_code}")
        if res.status_code in INVALID_WEBHOOK_CODES:
            return self._pause(webhook_url, label, f"Code {res.status_code}, webhook supprimé ou URL invalide")
        self._failures.pop(webhook_url, None)
        self._paused_until.pop(webhook_url, None)
        if res.is_success:
            return Delivery.SENT
        log.error("[%s] Erreur d'envoi Discord (Code %s), message abandonné", label, res.status_code)
        return Delivery.REFUSED

    def _pause(self, webhook_url: str, label: str, reason: str, minimum: float = 0) -> Delivery:
        """Met le webhook en pause après un échec temporaire. Renvoie RETRY : l'envoi sera retenté après la pause.

        La pause double à chaque échec consécutif, jusqu'à MAX_PAUSE, sans descendre sous le délai demandé.
        """
        failures = self._failures.get(webhook_url, 0) + 1
        self._failures[webhook_url] = failures
        pause = max(minimum, min(BASE_PAUSE * 2 ** min(failures - 1, 10), MAX_PAUSE))
        self._paused_until[webhook_url] = self._clock() + pause
        log.error("[%s] Erreur d'envoi Discord (%s), nouvel essai dans %.0fs au plus tôt", label, reason, pause)
        return Delivery.RETRY

    @staticmethod
    def _retry_after(res: httpx.Response) -> float | None:
        """Délai demandé par un 429, en secondes : champ retry_after du corps JSON, sinon en-tête Retry-After."""
        try:
            delay = float(res.json()["retry_after"])
        except (ValueError, TypeError, KeyError):
            try:
                delay = float(res.headers.get("Retry-After", ""))
            except ValueError:
                return None
        return delay if math.isfinite(delay) and delay >= 0 else None
