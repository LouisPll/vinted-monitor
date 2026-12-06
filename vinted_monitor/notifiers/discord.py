import asyncio
import logging

import httpx

from vinted_monitor.models import Channel, Item

log = logging.getLogger(__name__)

BOT_NAME = "Vinted Monitor"


class DiscordNotifier:
    """Implémentation Discord du Notifier : un webhook par canal + un webhook de statut."""

    def __init__(
        self,
        status_webhook: str | None,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,  # permet d'injecter un faux réseau en test
    ):
        self.status_webhook = status_webhook
        # Un seul client réutilisé pour tous les envois (connexion conservée)
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport)

    async def __aenter__(self) -> "DiscordNotifier":
        return self

    async def __aexit__(self, *exc) -> None:
        await self._client.aclose()

    async def send_item(self, item: Item, channel: Channel) -> None:
        if channel.webhook_url:
            await self._post(channel.webhook_url, {"embeds": [self._build_embed(item)]})

    async def send_status_start(self, minutes: int) -> None:
        await self._send_status(f"🟢 **Bot lancé pour une session de {minutes} minutes.**", 0x2ECC71)

    async def send_status_stop(self) -> None:
        await self._send_status("🔴 **Bot arrêté.**", 0xE74C3C)

    async def _send_status(self, description: str, color: int) -> None:
        if self.status_webhook:
            payload = {"username": BOT_NAME, "embeds": [{"description": description, "color": color}]}
            await self._post(self.status_webhook, payload)

    @staticmethod
    def _build_embed(item: Item) -> dict:
        if item.created_at_ts:
            published = f"<t:{item.created_at_ts}:t> (<t:{item.created_at_ts}:R>)"
        else:
            published = "Inconnue"

        return {
            "title": item.title,
            "url": item.url,
            "color": 0x09B1BA,
            "fields": [
                {"name": "🏷️ Marque", "value": item.brand, "inline": True},
                {"name": "💰 Prix", "value": f"{item.price} {item.currency}", "inline": True},
                {"name": "📏 Taille", "value": item.size, "inline": True},
                {"name": "✨ État", "value": item.status, "inline": True},
                {"name": "🕒 Publié à", "value": published, "inline": True},
            ],
            "image": {"url": item.photo_url} if item.photo_url else {},
            "footer": {"text": f"ID: {item.id}"},
        }

    async def _post(self, webhook_url: str, payload: dict) -> None:
        """POST vers un webhook ; en cas de 429, attend le délai demandé puis réessaie une fois."""
        try:
            res = await self._client.post(webhook_url, json=payload)
            if res.status_code == 429:
                retry_after = float(res.json().get("retry_after", 1))
                log.warning("Limite Discord atteinte, nouvel essai dans %.1fs", retry_after)
                await asyncio.sleep(retry_after)
                res = await self._client.post(webhook_url, json=payload)
            res.raise_for_status()
        except (httpx.HTTPError, ValueError) as e:
            log.error("Erreur d'envoi Discord : %s", e)
