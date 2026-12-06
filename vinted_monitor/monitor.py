import asyncio
import logging
import random
from collections.abc import Sequence

from vinted_monitor.config import Settings
from vinted_monitor.models import Channel
from vinted_monitor.notifiers import Notifier
from vinted_monitor.storage import SeenStore
from vinted_monitor.vinted import AntiBotBlockError, VintedClient

log = logging.getLogger(__name__)


class Monitor:
    """Orchestre la surveillance de tous les canaux en parallèle."""

    def __init__(
        self,
        settings: Settings,
        channels: Sequence[Channel],
        vinted: VintedClient,
        notifier: Notifier,
        store: SeenStore,
    ):
        self.settings = settings
        self.channels = channels
        self.vinted = vinted
        self.notifier = notifier
        self.store = store
        self.semaphore = asyncio.Semaphore(settings.max_concurrent_requests)
        self.consecutive_errors = 0
        self.is_cold_start = False
        # Canaux ayant réussi au moins une requête (le cold start s'applique aux autres)
        self._warm_channels: set[str] = set()

    async def run(self) -> None:
        """Lance la surveillance pendant la durée configurée."""
        self.store.load()
        self.is_cold_start = self.store.is_empty
        if self.is_cold_start:
            log.info("Cold start : envoi des %s derniers articles par canal", self.settings.cold_start_limit)

        await self.notifier.send_status_start(self.settings.run_time_minutes)
        try:
            async with asyncio.timeout(self.settings.run_time_minutes * 60):
                await self._loop()
        except TimeoutError:
            log.info("Durée d'activation écoulée (%s min)", self.settings.run_time_minutes)
        except AntiBotBlockError as e:
            log.error("Arrêt immédiat, blocage anti-bot : %s", e)
        except asyncio.CancelledError:
            log.info("Arrêt manuel détecté")
            raise
        finally:
            self.store.save()
            await self.notifier.send_status_stop()
            log.info("Bot hors ligne")

    async def _loop(self) -> None:
        while True:
            if await self._run_cycle():
                self.consecutive_errors = 0
                jitter = self.settings.cycle_jitter
                sleep_time = self.settings.delay_between_cycles + random.uniform(-jitter, jitter)
                log.info("Cycle terminé, attente de %.1fs", sleep_time)
                await asyncio.sleep(sleep_time)
                continue

            self.consecutive_errors += 1
            log.error("Cycle en échec (%s/%s)", self.consecutive_errors, self.settings.max_consecutive_errors)
            if self.consecutive_errors >= self.settings.max_consecutive_errors:
                log.error("Arrêt du bot : trop d'erreurs consécutives")
                return
            log.info("Nouvelle tentative dans %ss", self.settings.retry_delay)
            await asyncio.sleep(self.settings.retry_delay)

    async def _run_cycle(self) -> bool:
        """Traite tous les canaux. Renvoie False si tous ont échoué."""
        results = await asyncio.gather(
            *(self._process_channel(channel) for channel in self.channels),
            return_exceptions=True,
        )
        self.store.save()

        failures = 0
        for channel, result in zip(self.channels, results, strict=True):
            if isinstance(result, AntiBotBlockError):
                raise result
            if isinstance(result, Exception):
                failures += 1
                log.warning("[%s] %s", channel.name, result)

        return failures < len(self.channels)

    async def _process_channel(self, channel: Channel) -> None:
        # Au maximum N requêtes simultanées vers Vinted
        async with self.semaphore:
            items = await self.vinted.fetch(channel)

        cold_start = self.is_cold_start and channel.name not in self._warm_channels
        self._warm_channels.add(channel.name)

        new_items = [item for item in items if item.id not in self.store]
        for item in new_items:
            self.store.add(item.id)

        if not new_items:
            return

        if cold_start:
            to_send = new_items[: self.settings.cold_start_limit]
            log.info("[%s] Envoi des %s annonces récentes (cold start)", channel.name, len(to_send))
        else:
            to_send = new_items
            log.info("[%s] %s nouvelles annonces", channel.name, len(to_send))

        # Les plus anciennes d'abord, pour garder l'ordre chronologique dans Discord
        for item in reversed(to_send):
            await self.notifier.send_item(item, channel)
            await asyncio.sleep(self.settings.delay_between_discord_msgs)
