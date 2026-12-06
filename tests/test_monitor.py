import asyncio

import pytest

from vinted_monitor.config import Settings
from vinted_monitor.models import Channel, Item, SearchQuery
from vinted_monitor.monitor import Monitor
from vinted_monitor.storage import SeenStore
from vinted_monitor.vinted import AntiBotBlockError, VintedError

SETTINGS = Settings(delay_between_discord_msgs=0, cold_start_limit=2)
CHANNELS = (
    Channel("A", SearchQuery("a"), None),
    Channel("B", SearchQuery("b"), None),
)


def items(*ids: str) -> list[Item]:
    """Annonces fictives, de la plus récente à la plus ancienne (ordre de l'API)."""
    return [
        Item(
            id=item_id,
            title=f"Annonce {item_id}",
            price="10",
            currency="EUR",
            size="M",
            brand="Marque",
            status="Bon état",
            url=f"https://www.vinted.fr/items/{item_id}",
            photo_url=None,
            created_at_ts=None,
        )
        for item_id in ids
    ]


class FakeVinted:
    """Renvoie, pour chaque canal, une liste d'annonces ou lève l'exception prévue."""

    def __init__(self, results: dict):
        self.results = results

    async def fetch(self, channel: Channel) -> list[Item]:
        result = self.results[channel.name]
        if isinstance(result, Exception):
            raise result
        return result


class FakeNotifier:
    """Enregistre les annonces envoyées au lieu de les publier."""

    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    async def send_item(self, item: Item, channel: Channel) -> None:
        self.sent.append((channel.name, item.id))

    async def send_status_start(self, minutes: int) -> None:
        pass

    async def send_status_stop(self) -> None:
        pass


def make_monitor(tmp_path, already_seen: tuple[str, ...] = ()):
    store = SeenStore(str(tmp_path / "seen.json"))
    for item_id in already_seen:
        store.add(item_id)
    notifier = FakeNotifier()
    monitor = Monitor(SETTINGS, CHANNELS, FakeVinted({}), notifier, store)
    monitor.is_cold_start = store.is_empty
    return monitor, notifier


def run_cycles(monitor: Monitor, *results_per_cycle: dict) -> list[bool]:
    """Exécute un cycle par dictionnaire de résultats, dans une même boucle asyncio."""

    async def scenario():
        outcomes = []
        for results in results_per_cycle:
            monitor.vinted.results = results
            outcomes.append(await monitor._run_cycle())
        return outcomes

    return asyncio.run(scenario())


def test_cold_start_limite_le_nombre_d_envois(tmp_path):
    monitor, notifier = make_monitor(tmp_path)

    run_cycles(monitor, {"A": items("5", "4", "3", "2", "1"), "B": []})

    # Seules les 2 plus récentes sont envoyées, de la plus ancienne à la plus récente
    assert notifier.sent == [("A", "4"), ("A", "5")]
    # Mais toutes sont marquées comme vues
    assert all(item_id in monitor.store for item_id in "12345")


def test_seules_les_nouvelles_annonces_sont_envoyees(tmp_path):
    monitor, notifier = make_monitor(tmp_path, already_seen=("1", "2"))

    run_cycles(monitor, {"A": items("4", "3", "2", "1"), "B": []})

    assert notifier.sent == [("A", "3"), ("A", "4")]


def test_une_annonce_n_est_jamais_envoyee_deux_fois(tmp_path):
    monitor, notifier = make_monitor(tmp_path, already_seen=("1",))
    results = {"A": items("2"), "B": items("3")}

    run_cycles(monitor, results, results)

    assert sorted(notifier.sent) == [("A", "2"), ("B", "3")]


def test_cold_start_conserve_pour_un_canal_en_erreur(tmp_path):
    monitor, notifier = make_monitor(tmp_path)

    run_cycles(
        monitor,
        {"A": VintedError("réseau"), "B": []},  # A échoue au premier cycle...
        {"A": items("5", "4", "3"), "B": []},   # ... donc le cold start s'applique encore au second
    )

    assert notifier.sent == [("A", "4"), ("A", "5")]


def test_etat_sauvegarde_apres_chaque_cycle(tmp_path):
    monitor, _ = make_monitor(tmp_path)

    run_cycles(monitor, {"A": items("1"), "B": []})

    assert (tmp_path / "seen.json").exists()


def test_cycle_reussi_si_au_moins_un_canal_repond(tmp_path):
    monitor, _ = make_monitor(tmp_path)

    assert run_cycles(monitor, {"A": VintedError("réseau"), "B": items("1")}) == [True]


def test_cycle_en_echec_si_tous_les_canaux_echouent(tmp_path):
    monitor, _ = make_monitor(tmp_path)

    assert run_cycles(monitor, {"A": VintedError("réseau"), "B": VintedError("réseau")}) == [False]


def test_blocage_anti_bot_interrompt_le_cycle(tmp_path):
    monitor, _ = make_monitor(tmp_path)

    with pytest.raises(AntiBotBlockError):
        run_cycles(monitor, {"A": AntiBotBlockError("403"), "B": []})
