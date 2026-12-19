import asyncio
import logging
import os
import re
import signal
import sys

import pytest

from vinted_monitor import __main__ as entry
from vinted_monitor.config import AppConfig, Settings
from vinted_monitor.models import Channel, Item, SearchQuery
from vinted_monitor.monitor import StopReason
from vinted_monitor.notifiers import SessionSummary
from vinted_monitor.storage import SeenStore, StoreLockedError
from vinted_monitor.vinted import AntiBotBlockError, RateLimitError, VintedError


@pytest.fixture(autouse=True)
def journalisation_isolee():
    """main() configure la journalisation de tout le programme : son état est rendu après chaque test."""
    names = (None, "vinted_monitor", "httpx")
    levels = {name: logging.getLogger(name).level for name in names}
    yield
    root = logging.getLogger()
    # Seuls les handlers installés par le bot sont retirés : ceux de pytest restent en place
    for handler in [h for h in root.handlers if getattr(h, "vinted_monitor", False)]:
        root.removeHandler(handler)
        handler.close()
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """Configuration minimale valide. Le fichier .env du dossier courant n'est pas chargé."""
    monkeypatch.setattr(entry, "load_dotenv", lambda *args, **kwargs: None)
    path = tmp_path / "config.toml"
    path.write_text('[[channels]]\nname = "A"\nsearch_text = "a"\n', encoding="utf-8")
    return path


def fake_run(outcome, options: dict | None = None):
    """Remplace la session : renvoie le motif d'arrêt prévu ou lève l'erreur prévue.

    Les options reçues (once, dry_run) sont copiées dans le dictionnaire options, s'il est fourni.
    """

    async def run(config, **received):
        if options is not None:
            options.update(received)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return run


@pytest.mark.parametrize("reason", list(StopReason))
def test_code_de_sortie_selon_le_motif_d_arret(config_file, monkeypatch, reason):
    monkeypatch.setattr(entry, "run", fake_run(reason))

    assert entry.main(["--config", str(config_file)]) == reason.value


def test_codes_de_sortie_distincts_et_reserves():
    codes = [reason.value for reason in StopReason]

    assert len(set(codes)) == len(codes)
    assert StopReason.TIME_ELAPSED.value == 0
    # 1 : configuration ou initialisation en échec ; 2 : arguments invalides (argparse) ;
    # 6 : autre instance en cours ; 143 : arrêt par SIGTERM
    assert not {1, 2, entry.EXIT_ALREADY_RUNNING, entry.EXIT_SIGTERM} & set(codes)


@pytest.mark.parametrize(
    "error, code",
    [
        (VintedError("réseau"), 1),
        (AntiBotBlockError("403"), StopReason.BLOCKED.value),
        (RateLimitError("429"), StopReason.RATE_LIMITED.value),
    ],
)
def test_code_de_sortie_si_l_initialisation_echoue(config_file, monkeypatch, error, code):
    monkeypatch.setattr(entry, "run", fake_run(error))

    assert entry.main(["--config", str(config_file)]) == code


def test_configuration_invalide_donne_le_code_1(tmp_path, monkeypatch):
    monkeypatch.setattr(entry, "load_dotenv", lambda *args, **kwargs: None)

    assert entry.main(["--config", str(tmp_path / "absent.toml")]) == 1


def test_code_de_sortie_apres_sigterm(config_file, monkeypatch):
    # SIGTERM annule la tâche principale : asyncio.run lève alors CancelledError
    monkeypatch.setattr(entry, "run", fake_run(asyncio.CancelledError()))

    assert entry.main(["--config", str(config_file)]) == 143


@pytest.mark.skipif(sys.platform == "win32", reason="pas de gestionnaire de signaux asyncio sous Windows")
def test_sigterm_annule_la_tache_principale():
    async def scenario():
        entry._cancel_on_sigterm()
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(1)  # interrompue par l'annulation si le signal est intercepté

    # Filet de sécurité : sans gestionnaire, le signal est ignoré au lieu de tuer pytest
    previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(scenario())
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_code_de_sortie_si_une_autre_instance_tourne(config_file, monkeypatch):
    monkeypatch.setattr(entry, "run", fake_run(StoreLockedError("historique déjà utilisé")))

    assert entry.main(["--config", str(config_file)]) == entry.EXIT_ALREADY_RUNNING
    assert entry.EXIT_ALREADY_RUNNING not in {1, 2, *(reason.value for reason in StopReason)}


@pytest.mark.skipif(sys.platform == "win32", reason="pas de verrou de fichier sous Windows")
def test_historique_verrouille_avant_tout_contact_avec_vinted(tmp_path, monkeypatch):
    seen_file = str(tmp_path / "seen.json")
    config = AppConfig(Settings(seen_file=seen_file), (Channel("A", SearchQuery("a"), None),))
    monkeypatch.setattr(entry, "VintedClient", lambda *args, **kwargs: pytest.fail("Vinted contacté malgré le verrou"))

    with SeenStore(seen_file).lock():
        with pytest.raises(StoreLockedError):
            asyncio.run(entry.run(config))


def test_logs_par_defaut_au_niveau_info(capsys):
    entry._setup_logging(verbose=False, quiet=False, log_file=None)
    logging.getLogger("vinted_monitor.monitor").info("cycle terminé")
    logging.getLogger("vinted_monitor.monitor").debug("détail")

    console = capsys.readouterr().err
    assert "[INFO] cycle terminé" in console
    assert "détail" not in console


def test_mode_verbeux_sans_les_logs_des_bibliotheques_reseau(capsys):
    entry._setup_logging(verbose=True, quiet=False, log_file=None)
    logging.getLogger("vinted_monitor.monitor").debug("[A] 20 annonce(s) reçue(s), 2 nouvelle(s)")
    # Ces bibliothèques journalisent l'URL des requêtes, donc le token des webhooks Discord
    logging.getLogger("httpx").info("POST https://discord.com/api/webhooks/1/jeton-secret")
    logging.getLogger("httpcore.http11").debug("send_request_headers /api/webhooks/1/jeton-secret")
    logging.getLogger("hpack.hpack").debug("Encoding :path /api/webhooks/1/jeton-secret")

    console = capsys.readouterr().err
    assert "[DEBUG] [A] 20 annonce(s) reçue(s), 2 nouvelle(s)" in console
    assert "jeton-secret" not in console


def test_mode_silencieux_garde_tout_dans_le_fichier_de_log(tmp_path, capsys):
    log_file = tmp_path / "bot.log"
    entry._setup_logging(verbose=False, quiet=True, log_file=str(log_file))
    logging.getLogger("vinted_monitor.monitor").info("cycle terminé")
    logging.getLogger("vinted_monitor.monitor").warning("envoi interrompu")

    console = capsys.readouterr().err
    assert "envoi interrompu" in console
    assert "cycle terminé" not in console
    contenu = log_file.read_text(encoding="utf-8")
    assert "[INFO] cycle terminé" in contenu and "[WARNING] envoi interrompu" in contenu
    # Date complète dans le fichier, qui couvre plusieurs jours de sessions
    assert re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[INFO\]", contenu)


def test_configuration_repetee_sans_doublon_dans_les_logs(capsys):
    entry._setup_logging(verbose=False, quiet=False, log_file=None)
    entry._setup_logging(verbose=False, quiet=False, log_file=None)
    logging.getLogger("vinted_monitor").info("une seule fois")

    assert capsys.readouterr().err.count("une seule fois") == 1


def test_options_de_journalisation_lues_sur_la_ligne_de_commande(config_file, monkeypatch, tmp_path):
    options = []
    monkeypatch.setattr(entry, "_setup_logging", lambda *args: options.append(args))
    monkeypatch.setattr(entry, "run", fake_run(StopReason.TIME_ELAPSED))

    entry.main(["--config", str(config_file), "--quiet", "--log-file", str(tmp_path / "bot.log")])

    assert options == [(False, True, str(tmp_path / "bot.log"))]


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param(["--verbose", "--quiet"], id="verbeux-et-silencieux"),
        pytest.param(["--log-file", "dossier-absent/bot.log"], id="fichier-de-log-inaccessible"),
    ],
)
def test_options_de_journalisation_invalides_donnent_le_code_2(config_file, monkeypatch, tmp_path, arguments):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(entry, "run", fake_run(StopReason.TIME_ELAPSED))

    with pytest.raises(SystemExit) as exit_info:
        entry.main(["--config", str(config_file), *arguments])
    assert exit_info.value.code == 2


def test_modes_d_execution_lus_sur_la_ligne_de_commande(config_file, monkeypatch):
    options = {}
    monkeypatch.setattr(entry, "run", fake_run(StopReason.TIME_ELAPSED, options))

    assert entry.main(["--config", str(config_file), "--once", "--dry-run"]) == 0
    assert options == {"once": True, "dry_run": True}

    entry.main(["--config", str(config_file)])
    assert options == {"once": False, "dry_run": False}


class FakeVintedClient:
    """Client Vinted factice, sans réseau : la même annonce pour chaque canal."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def fetch(self, channel, page=1):
        return [Item(id="1", title="Pull marin", price="15.0", currency="EUR", size="M", brand="Armor Lux",
                     status="Très bon état", url="https://www.vinted.fr/items/1", photo_url=None, created_at_ts=None)]


def test_essai_a_blanc_affiche_les_annonces_sans_rien_envoyer_ni_enregistrer(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    seen_file = tmp_path / "seen.json"
    webhook = "https://discord.com/api/webhooks/1/jeton"
    # Durée courte : si le cycle unique ne mettait pas fin à la session, le test ne resterait pas bloqué.
    # La pause entre deux messages la dépasse : l'essai, qui n'envoie rien, doit s'en passer.
    settings = Settings(seen_file=str(seen_file), delay_between_discord_msgs=60, run_time_minutes=0.01)
    config = AppConfig(settings, (Channel("A", SearchQuery("pull"), webhook),))
    monkeypatch.setattr(entry, "VintedClient", FakeVintedClient)
    monkeypatch.setattr(entry, "DiscordNotifier", lambda *args, **kwargs: pytest.fail("Discord contacté"))

    # Une vraie session tient le verrou : l'essai, qui n'écrit rien, peut tourner à côté d'elle
    with SeenStore(str(seen_file)).lock():
        assert asyncio.run(entry.run(config, once=True, dry_run=True)) is StopReason.TIME_ELAPSED

    assert "[A] Pull marin | 15.0 EUR | Armor Lux | M | Très bon état | https://www.vinted.fr/items/1" in caplog.text
    assert "Bilan : cycle unique terminé, 1 annonce(s) envoyée(s) en 1 cycle(s)" in caplog.text
    assert not seen_file.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="pas de verrou de fichier sous Windows")
def test_dossier_d_historique_absent_donne_le_code_1_sans_contacter_vinted(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(entry, "load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setattr(entry, "VintedClient", lambda *args, **kwargs: pytest.fail("Vinted contacté"))
    seen_file = tmp_path / "absent" / "seen.json"
    path = tmp_path / "config.toml"
    path.write_text(
        f'[settings]\nseen_file = "{seen_file.as_posix()}"\n[[channels]]\nname = "A"\nsearch_text = "a"\n',
        encoding="utf-8",
    )

    assert entry.main(["--config", str(path)]) == 1
    assert "Fichier d'historique inaccessible" in caplog.text


class FakeStatusNotifier:
    """Notifier factice : retient le message de fin et sa fermeture."""

    summary: SessionSummary | None = None
    closed = False

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        type(self).closed = True

    async def send_status_stop(self, summary):
        type(self).summary = summary


class BlockedVintedClient(FakeVintedClient):
    async def __aenter__(self):
        raise AntiBotBlockError("Page d'accueil refusée (Code 403)")


def test_session_vinted_impossible_a_ouvrir_annoncee_dans_le_salon_de_statut(tmp_path, monkeypatch):
    config = AppConfig(Settings(seen_file=str(tmp_path / "seen.json")), (Channel("A", SearchQuery("a"), None),))
    monkeypatch.setattr(entry, "VintedClient", BlockedVintedClient)
    monkeypatch.setattr(entry, "DiscordNotifier", FakeStatusNotifier)

    with pytest.raises(AntiBotBlockError):
        asyncio.run(entry.run(config))

    assert FakeStatusNotifier.summary == SessionSummary("session Vinted impossible à ouvrir", False, 0, 0)
    assert FakeStatusNotifier.closed
