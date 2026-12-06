from typing import Protocol

from vinted_monitor.models import Channel, Item


class Notifier(Protocol):
    """Interface d'un service de notification (Discord, Telegram, e-mail...).

    Le Monitor ne dépend que de cette interface : ajouter une nouvelle plateforme
    revient à écrire une classe qui implémente ces trois méthodes.
    """

    async def send_item(self, item: Item, channel: Channel) -> None:
        """Publie une nouvelle annonce trouvée pour un canal."""
        ...

    async def send_status_start(self, minutes: int) -> None:
        """Signale le démarrage d'une session de surveillance."""
        ...

    async def send_status_stop(self) -> None:
        """Signale la fin de la session."""
        ...
