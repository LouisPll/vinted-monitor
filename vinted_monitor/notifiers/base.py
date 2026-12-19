from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from vinted_monitor.models import Channel, Item


@dataclass(frozen=True, slots=True)
class SessionSummary:
    """Bilan d'une session de surveillance, publié avec le message de fin."""

    reason: str      # motif de l'arrêt, en clair : « durée écoulée », « blocage anti-bot »...
    normal: bool     # fin prévue (durée écoulée, arrêt demandé) plutôt qu'interruption sur erreur
    items_sent: int  # annonces publiées pendant la session
    cycles: int      # tours complets de surveillance effectués


class Notifier(Protocol):
    """Interface d'un service de notification (Discord, Telegram, e-mail...).

    Le Monitor ne dépend que de cette interface : ajouter une nouvelle plateforme
    revient à écrire une classe qui implémente ces trois méthodes.
    """

    async def send_item(self, item: Item, channel: Channel) -> bool:
        """Publie une nouvelle annonce trouvée pour un canal.

        Renvoie True si l'annonce est traitée : envoyée, ou refusée définitivement par la plateforme.
        Renvoie False après un échec temporaire : le Monitor ne la marque pas comme vue et la retente
        au cycle suivant.
        """
        ...

    async def send_status_start(self, minutes: int) -> None:
        """Signale le démarrage d'une session de surveillance."""
        ...

    async def send_status_stop(self, summary: SessionSummary) -> None:
        """Signale la fin de la session, avec son motif et son bilan."""
        ...


@runtime_checkable
class BatchNotifier(Notifier, Protocol):
    """Notifier capable de publier plusieurs annonces en un seul message, comme Discord.

    Capacité facultative, qui ne change rien à l'interface Notifier : le Monitor groupe les annonces quand le
    notifier l'implémente, et les envoie une à une sinon.
    """

    async def send_items(self, items: Sequence[Item], channel: Channel) -> int:
        """Publie en un seul message les premières annonces de la liste, autant que la plateforme en accepte.

        Renvoie le nombre d'annonces traitées, comptées depuis le début de la liste : envoyées, ou refusées
        définitivement. Renvoie 0 après un échec temporaire : le Monitor les retente au cycle suivant.
        """
        ...
