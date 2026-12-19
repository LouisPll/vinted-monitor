import asyncio
import inspect
from collections.abc import Sequence
from dataclasses import replace
from typing import get_type_hints

import pytest

from vinted_monitor.config import Settings
from vinted_monitor.models import PER_PAGE, Channel, Item, SearchQuery
from vinted_monitor.monitor import MAX_RATE_LIMIT_PAUSE, STOP_LABELS, Monitor, StopReason
from vinted_monitor.notifiers import BatchNotifier, DiscordNotifier, Notifier, SessionSummary
from vinted_monitor.notifiers.log import LogNotifier
from vinted_monitor.storage import SeenStore
from vinted_monitor.vinted import (
    AntiBotBlockError,
    ApiFormatError,
    CatalogClient,
    RateLimitError,
    VintedClient,
    VintedError,
)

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
    """Renvoie, pour chaque canal, une liste d'annonces ou lève l'exception prévue.

    Un dictionnaire {numéro de page: résultat} décrit plusieurs pages ; une page absente est vide.
    """

    def __init__(self, results: dict):
        self.results = results
        self.requests: list[tuple[str, int]] = []

    async def fetch(self, channel: Channel, page: int = 1) -> list[Item]:
        self.requests.append((channel.name, page))
        result = self.results[channel.name]
        if isinstance(result, dict):
            result = result.get(page, [])
        elif page > 1:
            result = []
        if isinstance(result, Exception):
            raise result
        return result


class FakeNotifier:
    """Enregistre les annonces envoyées au lieu de les publier.

    Les annonces dont l'ID est dans failing_ids simulent un échec temporaire de l'envoi.
    """

    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        self.failing_ids: set[str] = set()
        self.stopped = False
        self.summary: SessionSummary | None = None

    async def send_item(self, item: Item, channel: Channel) -> bool:
        if item.id in self.failing_ids:
            return False
        self.sent.append((channel.name, item.id))
        return True

    async def send_status_start(self, minutes: int) -> None:
        pass

    async def send_status_stop(self, summary: SessionSummary) -> None:
        self.stopped = True
        self.summary = summary


class FakeBatchNotifier(FakeNotifier):
    """Groupe les annonces par messages de batch_size, comme Discord par 10.

    Un message qui contient une annonce de failing_ids échoue en entier.
    """

    def __init__(self, batch_size: int = 2):
        super().__init__()
        self.batch_size = batch_size
        self.messages: list[list[str]] = []

    async def send_items(self, items: Sequence[Item], channel: Channel) -> int:
        batch = list(items[: self.batch_size])
        if any(item.id in self.failing_ids for item in batch):
            return 0
        self.messages.append([item.id for item in batch])
        self.sent.extend((channel.name, item.id) for item in batch)
        return len(batch)


def make_monitor(
    tmp_path,
    already_seen: tuple[str, ...] = (),
    known_channels: tuple[Channel, ...] | None = None,
):
    """Monitor sur un faux réseau. Par défaut, une installation qui a déjà vu des annonces
    a aussi initialisé tous ses canaux (known_channels permet de choisir lesquels)."""
    store = SeenStore(str(tmp_path / "seen.json"))
    for item_id in already_seen:
        store.add(item_id)
    if known_channels is None:
        known_channels = CHANNELS if already_seen else ()
    for channel in known_channels:
        store.add_channel(channel.key)
    notifier = FakeNotifier()
    monitor = Monitor(SETTINGS, CHANNELS, FakeVinted({}), notifier, store)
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
    assert all(monitor.store.seen(item_id, "A") for item_id in "12345")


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


def test_nouveau_canal_sur_une_installation_existante_applique_le_cold_start(tmp_path):
    # Le canal A tourne déjà ; le canal B vient d'être ajouté à la config
    monitor, notifier = make_monitor(tmp_path, already_seen=("a1",), known_channels=(CHANNELS[0],))

    run_cycles(monitor, {"A": items("a3", "a2", "a1"), "B": items("5", "4", "3", "2", "1")})

    # A envoie toutes ses nouveautés, B seulement les 2 plus récentes (les canaux envoient en parallèle)
    assert [item_id for name, item_id in notifier.sent if name == "A"] == ["a2", "a3"]
    assert [item_id for name, item_id in notifier.sent if name == "B"] == ["4", "5"]
    assert all(monitor.store.seen(item_id, "B") for item_id in "123")


def test_annonce_commune_a_deux_recherches_envoyee_aux_deux_canaux(tmp_path):
    monitor, notifier = make_monitor(tmp_path, already_seen=("x",))
    results = {"A": items("1"), "B": items("1")}

    run_cycles(monitor, results, results)

    # Chaque salon reçoit l'annonce une fois, quel que soit le canal traité en premier
    assert sorted(notifier.sent) == [("A", "1"), ("B", "1")]


def test_annonce_toujours_en_ligne_n_est_pas_renvoyee_apres_la_purge(tmp_path):
    monitor, notifier = make_monitor(tmp_path, already_seen=("x",))
    monitor.store.max_size = 3
    # Le canal A est calme : la même annonce reste en tête. Le canal B reçoit une nouveauté par cycle.
    cycles = [{"A": items("calme"), "B": items(f"b{n}")} for n in range(1, 5)]

    run_cycles(monitor, *cycles)

    assert [item_id for name, item_id in notifier.sent if name == "A"] == ["calme"]


def test_criteres_modifies_relancent_le_cold_start(tmp_path):
    monitor, notifier = make_monitor(tmp_path, already_seen=("x",))
    # Même nom, mais search_text modifié dans la config
    monitor.channels = (Channel("A", SearchQuery("a modifié"), None), CHANNELS[1])

    run_cycles(monitor, {"A": items("5", "4", "3", "2", "1"), "B": []})

    assert notifier.sent == [("A", "4"), ("A", "5")]


def test_canal_retire_puis_remis_dans_la_config_repasse_par_le_cold_start(tmp_path, caplog):
    caplog.set_level("INFO")
    monitor, notifier = make_monitor(tmp_path, already_seen=("x",))
    monitor.store.save()

    # Une session sans le canal B, retiré de la config, puis une session où il est remis
    monitor.channels = (CHANNELS[0],)
    monitor._load_store()
    monitor.store.save()
    monitor.channels = CHANNELS
    monitor._load_store()
    run_cycles(monitor, {"A": [], "B": items("5", "4", "3", "2", "1")})

    # Sans l'oubli, B enverrait d'un coup les 5 annonces accumulées pendant son absence
    assert notifier.sent == [("B", "4"), ("B", "5")]
    assert f"oubliés, cold start s'ils reviennent : {CHANNELS[1].key}" in caplog.text


def test_historique_d_une_version_anterieure_vaut_pour_les_canaux_actuels(tmp_path):
    (tmp_path / "seen.json").write_text('["1"]', encoding="utf-8")
    store = SeenStore(str(tmp_path / "seen.json"))
    monitor = Monitor(SETTINGS, CHANNELS, FakeVinted({}), FakeNotifier(), store)

    monitor._load_store()

    # Pas de cold start général à la mise à jour : les canaux de la config sont déjà initialisés
    assert all(store.has_channel(channel.key) for channel in CHANNELS)


def page_pleine(premier: int) -> list[Item]:
    """Une page complète d'annonces, numérotées de premier à premier - PER_PAGE + 1."""
    return items(*(str(n) for n in range(premier, premier - PER_PAGE, -1)))


def test_page_suivante_chargee_quand_toute_la_page_est_nouvelle(tmp_path):
    monitor, notifier = make_monitor(tmp_path, already_seen=("x",))
    # 22 nouveautés depuis le dernier passage : la page 1 n'en montre que 20 (de 40 à 21)
    page_2 = items("21", "20", "19", "x")  # 21 est répétée, décalée par une annonce publiée entre-temps

    run_cycles(monitor, {"A": {1: page_pleine(40), 2: page_2}, "B": []})

    assert notifier.sent == [("A", str(n)) for n in range(19, 41)]
    assert ("A", 2) in monitor.vinted.requests


def test_page_suivante_non_chargee_si_la_page_contient_une_annonce_deja_vue(tmp_path):
    monitor, _ = make_monitor(tmp_path, already_seen=("21",))

    run_cycles(monitor, {"A": {1: page_pleine(40)}, "B": []})

    assert ("A", 2) not in monitor.vinted.requests


def test_page_suivante_non_chargee_si_la_page_est_incomplete(tmp_path):
    monitor, _ = make_monitor(tmp_path, already_seen=("x",))

    run_cycles(monitor, {"A": {1: items("3", "2", "1")}, "B": []})

    assert ("A", 2) not in monitor.vinted.requests


def test_page_suivante_non_chargee_en_cold_start(tmp_path):
    monitor, notifier = make_monitor(tmp_path)

    run_cycles(monitor, {"A": {1: page_pleine(40)}, "B": []})

    assert ("A", 2) not in monitor.vinted.requests
    assert notifier.sent == [("A", "39"), ("A", "40")]


def test_avertissement_si_la_page_suivante_est_aussi_nouvelle(tmp_path, caplog):
    monitor, notifier = make_monitor(tmp_path, already_seen=("x",))

    run_cycles(monitor, {"A": {1: page_pleine(40), 2: page_pleine(20)}, "B": []})

    assert len(notifier.sent) == 2 * PER_PAGE
    assert "plus anciennes ne seront pas envoyées" in caplog.text


def test_page_suivante_en_erreur_n_empeche_pas_l_envoi_de_la_premiere(tmp_path, caplog):
    monitor, notifier = make_monitor(tmp_path, already_seen=("x",))

    outcomes = run_cycles(monitor, {"A": {1: page_pleine(40), 2: VintedError("réseau")}, "B": []})

    assert outcomes == [True]
    assert notifier.sent == [("A", str(n)) for n in range(21, 41)]
    assert "Page suivante inaccessible" in caplog.text


def test_envoi_en_echec_retente_au_cycle_suivant(tmp_path):
    monitor, notifier = make_monitor(tmp_path, already_seen=("1",))
    results = {"A": items("3", "2"), "B": []}

    notifier.failing_ids = {"2"}
    run_cycles(monitor, results)

    # L'envoi de 2 échoue : 2 n'est pas marquée vue et 3, plus récente, attend son tour
    assert notifier.sent == []
    assert not monitor.store.seen("2", "A") and not monitor.store.seen("3", "A")

    notifier.failing_ids = set()
    run_cycles(monitor, results)

    assert notifier.sent == [("A", "2"), ("A", "3")]
    assert monitor.store.seen("2", "A") and monitor.store.seen("3", "A")


def test_cold_start_marque_vues_les_annonces_ecartees_meme_si_l_envoi_echoue(tmp_path):
    monitor, notifier = make_monitor(tmp_path)
    results = {"A": items("5", "4", "3", "2", "1"), "B": []}

    notifier.failing_ids = {"4"}
    run_cycles(monitor, results)

    # 1, 2 et 3 sont écartées par le cold start, 4 et 5 restent à envoyer
    assert all(monitor.store.seen(item_id, "A") for item_id in "123")
    assert not monitor.store.seen("4", "A") and not monitor.store.seen("5", "A")

    notifier.failing_ids = set()
    run_cycles(monitor, results)

    assert notifier.sent == [("A", "4"), ("A", "5")]


def test_fin_de_session_pendant_un_envoi_ne_perd_pas_d_annonce(tmp_path):
    monitor, notifier = make_monitor(tmp_path, already_seen=("1",))
    monitor.vinted.results = {"A": items("3", "2"), "B": []}

    async def send_item_bloquant(item: Item, channel: Channel) -> bool:
        if item.id == "3":
            await asyncio.sleep(3600)  # la session se termine pendant cet envoi
        notifier.sent.append((channel.name, item.id))
        return True

    notifier.send_item = send_item_bloquant

    async def scenario():
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await monitor._run_cycle()

    asyncio.run(scenario())

    assert monitor.store.seen("2", "A")
    assert not monitor.store.seen("3", "A")  # sera envoyée à la prochaine session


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


def test_limitation_de_debit_allonge_la_pause_entre_cycles(tmp_path, monkeypatch):
    monitor, _ = make_monitor(tmp_path)
    monitor.vinted.results = {"A": RateLimitError("429"), "B": RateLimitError("429", retry_after=30)}
    pauses = []

    async def fake_sleep(delay: float) -> None:
        pauses.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    asyncio.run(monitor._loop())

    # Arrêt après 3 cycles en échec. Les pauses doublent, sans descendre sous le délai demandé par Vinted.
    assert pauses == [30, 40]


def test_pause_de_limitation_plafonnee_puis_annulee(tmp_path):
    monitor, _ = make_monitor(tmp_path)

    run_cycles(monitor, {"A": RateLimitError("429", retry_after=86400), "B": []})
    assert monitor._rate_limit_pause() == MAX_RATE_LIMIT_PAUSE

    run_cycles(monitor, {"A": [], "B": []})
    assert monitor._rate_limit_pause() == 0


def test_limitation_sur_la_page_suivante_ralentit_sans_bloquer_la_premiere(tmp_path):
    monitor, notifier = make_monitor(tmp_path, already_seen=("x",))

    run_cycles(monitor, {"A": {1: page_pleine(40), 2: RateLimitError("429")}, "B": []})

    assert len(notifier.sent) == PER_PAGE
    assert monitor._rate_limit_pause() == 2 * SETTINGS.delay_between_cycles


async def no_sleep(delay: float) -> None:
    """Remplace asyncio.sleep pour enchaîner les cycles sans attendre."""


def test_motif_d_arret_duree_ecoulee(tmp_path, caplog):
    caplog.set_level("INFO")
    monitor, notifier = make_monitor(tmp_path, already_seen=("x",))
    monitor.settings = replace(SETTINGS, run_time_minutes=0.005)  # 300 ms, écoulées pendant la pause entre cycles
    monitor.vinted.results = {"A": items("2", "1"), "B": []}

    assert asyncio.run(monitor.run()) is StopReason.TIME_ELAPSED
    # Un seul cycle avant la pause, pendant laquelle la durée s'écoule
    assert notifier.summary == SessionSummary("durée écoulée", normal=True, items_sent=2, cycles=1)
    assert "Bilan : durée écoulée, 2 annonce(s) envoyée(s) en 1 cycle(s)" in caplog.text


def test_motif_d_arret_blocage(tmp_path):
    monitor, notifier = make_monitor(tmp_path)
    monitor.vinted.results = {"A": AntiBotBlockError("403"), "B": []}

    assert asyncio.run(monitor.run()) is StopReason.BLOCKED
    # Le blocage est constaté une fois le cycle terminé : il compte
    assert notifier.summary == SessionSummary("blocage anti-bot", normal=False, items_sent=0, cycles=1)


def test_chaque_motif_d_arret_a_un_libelle():
    assert set(STOP_LABELS) == set(StopReason)


def test_bilan_envoye_meme_apres_une_erreur_imprevue(tmp_path):
    monitor, notifier = make_monitor(tmp_path)

    async def loop_en_panne():
        raise RuntimeError("bug")

    monitor._loop = loop_en_panne

    with pytest.raises(RuntimeError):
        asyncio.run(monitor.run())
    assert notifier.summary == SessionSummary("erreur inattendue", normal=False, items_sent=0, cycles=0)


@pytest.mark.parametrize(
    "error, reason",
    [
        (VintedError("réseau"), StopReason.TOO_MANY_ERRORS),
        (RateLimitError("429"), StopReason.RATE_LIMITED),
        (ApiFormatError("format"), StopReason.UNEXPECTED_FORMAT),
    ],
)
def test_motif_d_arret_apres_des_cycles_en_echec(tmp_path, monkeypatch, error, reason):
    monitor, notifier = make_monitor(tmp_path)
    monitor.vinted.results = {"A": error, "B": error}
    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    assert asyncio.run(monitor.run()) is reason
    assert notifier.summary == SessionSummary(STOP_LABELS[reason], normal=False, items_sent=0, cycles=3)


def test_format_inattendu_et_erreur_reseau_melanges_donnent_trop_d_erreurs(tmp_path, monkeypatch):
    monitor, _ = make_monitor(tmp_path)
    monitor.vinted.results = {"A": ApiFormatError("format"), "B": VintedError("réseau")}
    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    # Rien ne prouve que l'API a changé : le canal B échoue pour une autre raison
    assert asyncio.run(monitor.run()) is StopReason.TOO_MANY_ERRORS


def test_format_inattendu_sur_un_seul_canal_n_arrete_pas_le_bot(tmp_path):
    monitor, notifier = make_monitor(tmp_path, already_seen=("x",))

    outcomes = run_cycles(monitor, *[{"A": ApiFormatError("format"), "B": items("1")}] * 3)

    assert outcomes == [True, True, True]
    assert monitor.format_error_cycles == 0
    assert notifier.sent == [("B", "1")]


def test_annulation_sauvegarde_l_etat_et_annonce_l_arret(tmp_path):
    monitor, notifier = make_monitor(tmp_path, already_seen=("x",))
    monitor.vinted.results = {"A": items("2", "1"), "B": []}
    send_item = notifier.send_item

    async def send_item_bloquant(item: Item, channel: Channel) -> bool:
        if item.id == "2":
            await asyncio.sleep(3600)  # arrêt demandé (Ctrl+C ou SIGTERM) pendant cet envoi
        return await send_item(item, channel)

    notifier.send_item = send_item_bloquant

    async def scenario():
        task = asyncio.create_task(monitor.run())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    # L'annonce envoyée avant l'arrêt est sauvegardée, même si le cycle n'est pas allé au bout
    saved = SeenStore(str(tmp_path / "seen.json"))
    saved.load()
    assert saved.seen("1", "A") and not saved.seen("2", "A")
    assert notifier.stopped
    # Arrêt demandé : une fin prévue, avec l'annonce envoyée avant l'arrêt, dans un cycle inachevé
    assert notifier.summary == SessionSummary("arrêt demandé", normal=True, items_sent=1, cycles=0)


def test_annonces_ecartees_par_les_filtres_locaux_ni_envoyees_ni_reexaminees(tmp_path):
    monitor, notifier = make_monitor(tmp_path, already_seen=("x",))
    filtered = Channel("A", SearchQuery("a", exclude_words=("lot",)), None)
    monitor.channels = (filtered, CHANNELS[1])
    monitor.store.add_channel(filtered.key)
    annonces = items("3", "2", "1")
    annonces[1] = replace(annonces[1], title="Lot de 3 pulls")

    run_cycles(monitor, {"A": annonces, "B": []})

    assert notifier.sent == [("A", "1"), ("A", "3")]
    assert monitor.store.seen("2", "A")  # marquée vue : elle ne sera plus examinée


def test_mode_verbeux_detaille_chaque_canal_a_chaque_cycle(tmp_path, caplog):
    caplog.set_level("DEBUG", logger="vinted_monitor")
    monitor, _ = make_monitor(tmp_path, already_seen=("1", "2"))

    run_cycles(monitor, {"A": items("4", "3", "2", "1"), "B": items("2")})

    assert "[A] 4 annonce(s) reçue(s), 2 nouvelle(s)" in caplog.text
    # Aussi pour un canal sans nouveauté : c'est la preuve qu'il est bien interrogé
    assert "[B] 1 annonce(s) reçue(s), 0 nouvelle(s)" in caplog.text


def test_cycle_unique_arrete_la_session_apres_le_premier_cycle_reussi(tmp_path, monkeypatch):
    monitor, notifier = make_monitor(tmp_path, already_seen=("x",))
    monitor.once = True
    monitor.settings = replace(SETTINGS, run_time_minutes=0.01)
    monitor.vinted.results = {"A": items("2", "1"), "B": []}
    # Pauses réduites à rien : sans arrêt après le premier cycle, d'autres suivraient avant la fin des 600 ms
    real_sleep = asyncio.sleep

    async def fast_sleep(delay: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    assert asyncio.run(monitor.run()) is StopReason.TIME_ELAPSED
    assert notifier.summary == SessionSummary("cycle unique terminé", normal=True, items_sent=2, cycles=1)


def test_cycle_unique_retente_un_cycle_en_echec(tmp_path, monkeypatch):
    monitor, notifier = make_monitor(tmp_path)
    monitor.once = True
    monitor.vinted.results = {"A": VintedError("réseau"), "B": VintedError("réseau")}
    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    assert asyncio.run(monitor.run()) is StopReason.TOO_MANY_ERRORS
    assert notifier.summary.cycles == SETTINGS.max_consecutive_errors


def test_duree_nulle_sans_limite_de_temps(tmp_path, monkeypatch):
    monitor, notifier = make_monitor(tmp_path)
    monitor.settings = replace(SETTINGS, run_time_minutes=0)
    monitor.vinted.results = {"A": VintedError("réseau"), "B": VintedError("réseau")}
    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    # Seules les erreurs arrêtent la session, pas une durée nulle prise au pied de la lettre
    assert asyncio.run(monitor.run()) is StopReason.TOO_MANY_ERRORS
    assert notifier.summary.cycles == SETTINGS.max_consecutive_errors


def test_cycle_unique_interrompu_par_la_duree_avant_sa_fin(tmp_path):
    monitor, notifier = make_monitor(tmp_path, already_seen=("x",))
    monitor.once = True
    # 600 ms, écoulées pendant la pause entre deux messages : le cycle ne se termine pas
    monitor.settings = replace(SETTINGS, run_time_minutes=0.01, delay_between_discord_msgs=60)
    monitor.vinted.results = {"A": items("2", "1"), "B": []}

    assert asyncio.run(monitor.run()) is StopReason.TIME_ELAPSED
    assert notifier.summary == SessionSummary("durée écoulée", normal=True, items_sent=1, cycles=0)


def test_le_monitor_ne_depend_que_des_contrats():
    hints = get_type_hints(Monitor.__init__)

    assert hints["vinted"] is CatalogClient
    assert hints["notifier"] is Notifier


@pytest.mark.parametrize(
    ("implementation", "contract"),
    [
        (VintedClient, CatalogClient),
        (FakeVinted, CatalogClient),
        (DiscordNotifier, Notifier),
        (LogNotifier, Notifier),
        (FakeNotifier, Notifier),
        (DiscordNotifier, BatchNotifier),
        (FakeBatchNotifier, BatchNotifier),
    ],
)
def test_implementations_conformes_a_leur_contrat(implementation, contract):
    """Même nom, mêmes paramètres et mêmes types pour chaque méthode du contrat : sans vérificateur de types
    dans la CI, c'est ce test qui signale un client ou un notifier qui s'en écarte."""
    methods = [name for name, value in vars(contract).items() if callable(value) and not name.startswith("_")]
    assert methods

    for name in methods:
        expected, actual = getattr(contract, name), getattr(implementation, name, None)
        assert actual is not None, f"{implementation.__name__}.{name} manquante"
        assert inspect.iscoroutinefunction(actual) == inspect.iscoroutinefunction(expected), name
        assert inspect.signature(actual) == inspect.signature(expected), name


def test_annonces_groupees_quand_le_notifier_le_permet(tmp_path):
    monitor, _ = make_monitor(tmp_path, already_seen=("x",))
    notifier = monitor.notifier = FakeBatchNotifier(batch_size=2)

    run_cycles(monitor, {"A": items("5", "4", "3", "2", "1"), "B": []})

    # Un message par groupe, les plus anciennes d'abord
    assert notifier.messages == [["1", "2"], ["3", "4"], ["5"]]
    assert all(monitor.store.seen(item_id, "A") for item_id in "12345")
    assert monitor.items_sent == 5


def test_groupe_en_echec_retente_sans_renvoyer_les_groupes_deja_envoyes(tmp_path):
    monitor, _ = make_monitor(tmp_path, already_seen=("x",))
    notifier = monitor.notifier = FakeBatchNotifier(batch_size=2)
    notifier.failing_ids = {"3"}
    results = {"A": items("4", "3", "2", "1"), "B": []}

    run_cycles(monitor, results)
    assert notifier.messages == [["1", "2"]]
    assert monitor.store.seen("2", "A") and not monitor.store.seen("3", "A")

    notifier.failing_ids = set()
    run_cycles(monitor, results)
    assert notifier.messages == [["1", "2"], ["3", "4"]]


def test_historique_impossible_a_ecrire_annonce_dans_le_message_de_fin(tmp_path, monkeypatch, caplog):
    monitor, notifier = make_monitor(tmp_path, already_seen=("x",))
    monitor.vinted.results = {"A": items("1"), "B": []}

    def disque_plein():
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(monitor.store, "save", disque_plein)

    with pytest.raises(OSError):
        asyncio.run(monitor.run())
    # L'erreur ne doit pas priver le salon de statut du message de fin
    assert notifier.summary == SessionSummary(
        "erreur inattendue, historique non sauvegardé", normal=False, items_sent=1, cycles=0
    )
    assert "Historique non sauvegardé" in caplog.text
