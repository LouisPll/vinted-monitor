import asyncio
import logging
import random
from collections.abc import Sequence
from enum import Enum

from vinted_monitor.config import Settings
from vinted_monitor.models import PER_PAGE, Channel, Item
from vinted_monitor.notifiers import BatchNotifier, Notifier, SessionSummary
from vinted_monitor.storage import SeenStore
from vinted_monitor.vinted import AntiBotBlockError, ApiFormatError, CatalogClient, RateLimitError, VintedError

log = logging.getLogger(__name__)

MAX_RATE_LIMIT_PAUSE = 600  # Pause maximale (s) quand Vinted demande de ralentir


class StopReason(Enum):
    """Motif de fin d'une session. Sa valeur est le code de sortie du programme.

    Les codes 1 (configuration ou initialisation en échec), 2 (arguments invalides) et 6 (autre instance
    en cours, voir __main__) sont réservés.
    """

    TIME_ELAPSED = 0       # fin normale : durée d'activation écoulée, ou cycle unique terminé (--once)
    BLOCKED = 3            # blocage anti-bot
    TOO_MANY_ERRORS = 4    # trop de cycles en échec d'affilée
    RATE_LIMITED = 5       # trop de cycles en échec, Vinted demandant de ralentir
    UNEXPECTED_FORMAT = 7  # trop de cycles en échec, aucune annonce au format attendu : l'API a sans doute changé


# Motif de l'arrêt en clair, pour le message de fin
STOP_LABELS = {
    StopReason.TIME_ELAPSED: "durée écoulée",
    StopReason.BLOCKED: "blocage anti-bot",
    StopReason.TOO_MANY_ERRORS: "trop de cycles en échec",
    StopReason.RATE_LIMITED: "Vinted demande de ralentir",
    StopReason.UNEXPECTED_FORMAT: "format de l'API inattendu",
}


class Monitor:
    """Orchestre la surveillance de tous les canaux en parallèle."""

    def __init__(
        self,
        settings: Settings,
        channels: Sequence[Channel],
        vinted: CatalogClient,
        notifier: Notifier,
        store: SeenStore,
        once: bool = False,
    ):
        self.settings = settings
        # Arrêt après le premier cycle réussi, pour tester une recherche ou lancer le bot depuis cron
        self.once = once
        self.channels = channels
        self.vinted = vinted
        self.notifier = notifier
        self.store = store
        self.semaphore = asyncio.Semaphore(settings.max_concurrent_requests)
        self.consecutive_errors = 0
        # Limitations de débit (429) : celles du cycle en cours, et le nombre de cycles limités d'affilée
        self._rate_limits: list[RateLimitError] = []
        self.rate_limited_cycles = 0
        self.retry_after = 0.0
        # Cycles d'affilée où tous les canaux ont échoué sur un format de réponse inattendu
        self.format_error_cycles = 0
        # Bilan de la session, publié avec le message de fin
        self.cycles = 0
        self.items_sent = 0

    async def run(self) -> StopReason:
        """Lance la surveillance pendant la durée configurée, sans limite si elle vaut 0, puis renvoie le motif
        de l'arrêt."""
        self._load_store()
        await self.notifier.send_status_start(self.settings.run_time_minutes)
        stop: StopReason | None = None
        # Motif en clair et fin prévue ou non : remplacés ci-dessous, sauf si une exception imprévue remonte
        reason, normal = "erreur inattendue", False
        once_done = False
        try:
            async with asyncio.timeout(self.settings.run_time_minutes * 60 or None):
                stop = await self._loop()
                # La boucle ne se termine sans erreur qu'avec --once, après le premier cycle réussi
                once_done = stop is StopReason.TIME_ELAPSED
        except TimeoutError:
            log.info("Durée d'activation écoulée (%s min)", self.settings.run_time_minutes)
            stop = StopReason.TIME_ELAPSED
        except AntiBotBlockError as e:
            log.error("Arrêt immédiat, blocage anti-bot : %s", e)
            stop = StopReason.BLOCKED
        except asyncio.CancelledError:
            log.info("Arrêt manuel détecté")
            reason, normal = "arrêt demandé", True  # Ctrl+C ou SIGTERM
            raise
        finally:
            if stop is not None:
                reason, normal = STOP_LABELS[stop], stop is StopReason.TIME_ELAPSED
                if once_done:
                    reason = "cycle unique terminé"
            try:
                self.store.save()
            except OSError as e:
                # Disque plein, dossier protégé : l'erreur ne doit pas empêcher le message de fin
                log.error("Historique non sauvegardé, des annonces pourront être renvoyées : %s", e)
                reason, normal = f"{reason}, historique non sauvegardé", False
            summary = SessionSummary(reason, normal, self.items_sent, self.cycles)
            log.info("Bilan : %s, %s annonce(s) envoyée(s) en %s cycle(s)", summary.reason, summary.items_sent,
                     summary.cycles)
            await self.notifier.send_status_stop(summary)
            log.info("Bot hors ligne")
        return stop

    def _load_store(self) -> None:
        """Charge l'historique des annonces vues et des canaux déjà initialisés."""
        self.store.load()
        if self.store.missing_channels:
            # Historique d'une version antérieure, qui ne mémorisait pas les canaux : on considère ceux
            # de la config comme initialisés, pour éviter un cold start général lors de la mise à jour
            log.info("Historique sans liste de canaux : les canaux actuels sont considérés comme initialisés")
            for channel in self.channels:
                self.store.add_channel(channel.key)
        # Canaux retirés de la config, ou dont les critères ont changé : oubliés, ils repasseront par le cold
        # start s'ils reviennent. La liste allégée est écrite à la prochaine sauvegarde.
        forgotten = self.store.retain_channels(channel.key for channel in self.channels)
        if forgotten:
            log.info("Canaux absents de la config oubliés, cold start s'ils reviennent : %s", ", ".join(forgotten))

    async def _loop(self) -> StopReason:
        while True:
            if await self._run_cycle():
                if self.once:
                    log.info("Cycle unique terminé")
                    return StopReason.TIME_ELAPSED
                self.consecutive_errors = 0
                jitter = self.settings.cycle_jitter
                sleep_time = self.settings.delay_between_cycles + random.uniform(-jitter, jitter)
                sleep_time = max(sleep_time, self._rate_limit_pause())
                log.info("Cycle terminé, attente de %.1fs", sleep_time)
                await asyncio.sleep(sleep_time)
                continue

            self.consecutive_errors += 1
            log.error("Cycle en échec (%s/%s)", self.consecutive_errors, self.settings.max_consecutive_errors)
            if self.consecutive_errors >= self.settings.max_consecutive_errors:
                if self.rate_limited_cycles:
                    log.error("Arrêt du bot : Vinted demande de ralentir depuis %s cycles", self.rate_limited_cycles)
                    return StopReason.RATE_LIMITED
                if self.format_error_cycles == self.consecutive_errors:
                    log.error("Arrêt du bot : aucune annonce au format attendu depuis %s cycles, l'API de Vinted "
                              "a sans doute changé", self.format_error_cycles)
                    return StopReason.UNEXPECTED_FORMAT
                log.error("Arrêt du bot : trop d'erreurs consécutives")
                return StopReason.TOO_MANY_ERRORS
            sleep_time = max(self.settings.retry_delay, self._rate_limit_pause())
            log.info("Nouvelle tentative dans %.1fs", sleep_time)
            await asyncio.sleep(sleep_time)

    def _rate_limit_pause(self) -> float:
        """Pause minimale après des 429 : le délai demandé par Vinted, et au moins une pause qui double à chaque
        cycle limité d'affilée. Les deux sont plafonnés à MAX_RATE_LIMIT_PAUSE. Zéro sans limitation."""
        if not self.rate_limited_cycles:
            return 0
        backoff = self.settings.delay_between_cycles * 2 ** min(self.rate_limited_cycles, 10)
        return min(max(backoff, self.retry_after), MAX_RATE_LIMIT_PAUSE)

    async def _run_cycle(self) -> bool:
        """Traite tous les canaux. Renvoie False si tous ont échoué."""
        self._rate_limits = []
        results = await asyncio.gather(
            *(self._process_channel(channel) for channel in self.channels),
            return_exceptions=True,
        )
        self.store.save()
        self.cycles += 1

        failures = []
        for channel, result in zip(self.channels, results, strict=True):
            if isinstance(result, AntiBotBlockError):
                raise result
            if isinstance(result, Exception):
                failures.append(result)
                log.warning("[%s] %s", channel.name, result)

        # Tous les canaux en échec sur le format : l'API a sans doute changé, le bot ne pourra rien envoyer
        all_failed = len(failures) == len(self.channels)
        if failures and all_failed and all(isinstance(error, ApiFormatError) for error in failures):
            self.format_error_cycles += 1
        else:
            self.format_error_cycles = 0

        if self._rate_limits:
            self.rate_limited_cycles += 1
            self.retry_after = max(error.retry_after or 0 for error in self._rate_limits)
            log.warning("Vinted demande de ralentir (%s cycle(s) d'affilée) : pause allongée à %.0fs",
                        self.rate_limited_cycles, self._rate_limit_pause())
        else:
            self.rate_limited_cycles = 0
        return not all_failed

    async def _fetch(self, channel: Channel, page: int = 1) -> list[Item]:
        # Au maximum N requêtes simultanées vers Vinted
        async with self.semaphore:
            try:
                return await self.vinted.fetch(channel, page)
            except RateLimitError as e:
                # Mémorisée pour allonger la pause, même si l'appelant poursuit sans cette page
                self._rate_limits.append(e)
                raise

    def _only_new(self, page: list[Item], channel: Channel) -> bool:
        """Vrai si la page est pleine et ne contient aucune annonce déjà vue par ce canal."""
        return len(page) >= PER_PAGE and not any(self.store.seen(item.id, channel.name) for item in page)

    async def _fetch_next_page(self, channel: Channel, first_page: list[Item]) -> list[Item]:
        """Charge la page 2, sans les annonces déjà présentes en page 1.

        Une seule page de plus, pour limiter le nombre de requêtes vers Vinted.
        """
        try:
            page = await self._fetch(channel, page=2)
        except VintedError as e:
            log.warning("[%s] Page suivante inaccessible, des annonces plus anciennes peuvent manquer : %s",
                        channel.name, e)
            return []
        if self._only_new(page, channel):
            log.warning("[%s] Les deux premières pages ne contiennent que des nouveautés : les annonces "
                        "plus anciennes ne seront pas envoyées", channel.name)
        # Une annonce publiée entre les deux requêtes décale les résultats : la page 2 reprend alors la
        # dernière annonce de la page 1
        known = {item.id for item in first_page}
        return [item for item in page if item.id not in known]

    async def _process_channel(self, channel: Channel) -> None:
        items = await self._fetch(channel)

        # Cold start pour tout canal jamais traité avec ces critères : premier lancement, canal ajouté
        # ou critères modifiés. Un canal dont la requête échoue reste en cold start au cycle suivant.
        cold_start = not self.store.has_channel(channel.key)
        self.store.add_channel(channel.key)

        # Page entière d'annonces inédites : d'autres nouveautés sont sans doute en page 2, après une
        # longue pause entre deux sessions ou pour une recherche très large. Inutile en cold start.
        if not cold_start and self._only_new(items, channel):
            items += await self._fetch_next_page(channel, items)

        # Déduplication par canal : une annonce déjà envoyée ailleurs reste nouvelle pour ce canal
        new_items = []
        for item in items:
            if self.store.seen(item.id, channel.name):
                # Toujours en ligne : rafraîchie pour ne pas être purgée puis renvoyée comme nouvelle
                self.store.touch(item.id, channel.name)
            elif channel.query.matches(item):
                new_items.append(item)
            else:
                # Écartée par un filtre local (mot exclu, prix) : marquée vue pour ne plus être examinée
                self.store.add(item.id, channel.name)
        log.debug("[%s] %s annonce(s) reçue(s), %s nouvelle(s)", channel.name, len(items), len(new_items))
        if not new_items:
            return

        if cold_start:
            to_send = new_items[: self.settings.cold_start_limit]
            # Les annonces écartées par le cold start ne seront jamais envoyées : vues dès maintenant
            for item in new_items[self.settings.cold_start_limit:]:
                self.store.add(item.id, channel.name)
            log.info("[%s] Envoi des %s annonces récentes (cold start)", channel.name, len(to_send))
        else:
            to_send = new_items
            log.info("[%s] %s nouvelles annonces", channel.name, len(to_send))

        # Les plus anciennes d'abord, pour garder l'ordre chronologique dans Discord.
        # Une annonce n'est marquée vue qu'une fois traitée par le notifier : si l'envoi échoue,
        # ou si la session se termine pendant la boucle, elle sera retentée à un prochain cycle.
        pending = list(reversed(to_send))
        while pending:
            handled = await self._send(pending, channel)
            if not handled:
                # On s'arrête là pour garder l'ordre chronologique et ne pas insister sur un webhook en panne
                log.warning("[%s] Envoi interrompu, %s annonces retentées à un prochain cycle",
                            channel.name, len(pending))
                return
            for item in pending[:handled]:
                self.store.add(item.id, channel.name)
            self.items_sent += handled
            pending = pending[handled:]
            await asyncio.sleep(self.settings.delay_between_discord_msgs)

    async def _send(self, items: list[Item], channel: Channel) -> int:
        """Publie un message : plusieurs annonces si le notifier sait les grouper, sinon la première seule.

        Renvoie le nombre d'annonces traitées depuis le début de la liste, 0 après un échec temporaire.
        """
        if isinstance(self.notifier, BatchNotifier):
            return await self.notifier.send_items(items, channel)
        return 1 if await self.notifier.send_item(items[0], channel) else 0
