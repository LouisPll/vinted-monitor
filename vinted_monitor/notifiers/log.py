import logging

from vinted_monitor.models import Channel, Item
from vinted_monitor.notifiers.base import SessionSummary

log = logging.getLogger(__name__)


class LogNotifier:
    """Notifier de l'essai à blanc (--dry-run) : écrit les annonces dans les logs au lieu de les publier.

    Il ne contacte aucun service, même pour les canaux qui ont un webhook : on peut tester une recherche
    avant de lui créer un salon Discord.
    """

    async def __aenter__(self) -> "LogNotifier":
        return self

    async def __aexit__(self, *exc) -> None:
        pass

    async def send_item(self, item: Item, channel: Channel) -> bool:
        log.info("[%s] %s | %s %s | %s | %s | %s | %s", channel.name, item.title, item.price, item.currency,
                 item.brand, item.size, item.status, item.url)
        return True

    async def send_status_start(self, minutes: int) -> None:
        log.info("Essai à blanc : annonces affichées ici, rien n'est envoyé sur Discord ni enregistré "
                 "dans l'historique")

    async def send_status_stop(self, summary: SessionSummary) -> None:
        pass  # Le Monitor journalise déjà le bilan
