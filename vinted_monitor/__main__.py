"""Point d'entrée : python -m vinted_monitor [--config config.toml] [--once] [--dry-run] [--verbose | --quiet]
[--log-file bot.log]"""

import argparse
import asyncio
import logging
import signal
import sys
from contextlib import nullcontext
from dataclasses import replace
from logging.handlers import RotatingFileHandler

from dotenv import find_dotenv, load_dotenv

from vinted_monitor.config import AppConfig, ConfigError, load_config
from vinted_monitor.monitor import Monitor, StopReason
from vinted_monitor.notifiers import DiscordNotifier, SessionSummary
from vinted_monitor.notifiers.log import LogNotifier
from vinted_monitor.storage import SeenStore, StoreLockedError
from vinted_monitor.vinted import AntiBotBlockError, RateLimitError, VintedClient, VintedError

log = logging.getLogger("vinted_monitor")

EXIT_SIGTERM = 143  # 128 + numéro du signal, la convention des programmes arrêtés par SIGTERM
EXIT_ALREADY_RUNNING = 6  # une autre instance utilise déjà le même fichier d'historique

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
LOG_FILE_MAX_BYTES = 5_000_000  # au-delà, le fichier de log est renommé en .1 et un nouveau commence
LOG_FILE_BACKUPS = 3            # anciens fichiers gardés : bot.log.1 à bot.log.3


def _setup_logging(verbose: bool, quiet: bool, log_file: str | None) -> None:
    """Configure les logs : console, et fichier si demandé.

    --verbose ajoute le niveau DEBUG, pour les seuls logs du bot. Les bibliothèques réseau restent au niveau
    INFO ou plus : httpx journalise en INFO, et hpack en DEBUG, l'URL de chaque requête, donc le token des
    webhooks Discord. --quiet réduit la console aux avertissements et aux erreurs, mais le fichier de log
    garde tout : sous cron, la console sert aux alertes, le fichier à l'historique.
    Lève OSError si le fichier de log ne peut pas être ouvert.
    """
    detail = logging.DEBUG if verbose else logging.INFO
    handlers: list[logging.Handler] = []
    if log_file:
        # Ouvert en premier : en cas d'échec, la configuration existante reste intacte
        file_handler = RotatingFileHandler(
            log_file, maxBytes=LOG_FILE_MAX_BYTES, backupCount=LOG_FILE_BACKUPS, encoding="utf-8"
        )
        file_handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S"))
        file_handler.setLevel(detail)
        handlers.append(file_handler)
    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter(LOG_FORMAT, datefmt="%H:%M:%S"))
    console.setLevel(logging.WARNING if quiet else detail)
    handlers.append(console)

    root = logging.getLogger()
    # Handlers d'un appel précédent (tests) retirés, ceux des autres (pytest) conservés
    for handler in [h for h in root.handlers if getattr(h, "vinted_monitor", False)]:
        root.removeHandler(handler)
        handler.close()
    for handler in handlers:
        handler.vinted_monitor = True
        root.addHandler(handler)
    root.setLevel(logging.INFO)
    logging.getLogger("vinted_monitor").setLevel(detail)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _cancel_on_sigterm() -> None:
    """Traite SIGTERM (docker stop, systemd, kill) comme Ctrl+C : la tâche principale est annulée,
    donc les blocs finally sauvegardent l'historique et envoient le message de statut d'arrêt."""
    task = asyncio.current_task()

    def on_sigterm() -> None:
        log.info("Signal SIGTERM reçu, arrêt en cours")
        task.cancel()

    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, on_sigterm)
    except NotImplementedError:
        pass  # Windows : pas de gestionnaire de signaux dans la boucle asyncio, SIGTERM reste un arrêt brutal


async def run(config: AppConfig, once: bool = False, dry_run: bool = False) -> StopReason:
    """Assemble les composants, lance la surveillance et renvoie le motif de l'arrêt.

    once arrête la session après le premier cycle réussi. dry_run affiche les annonces dans les logs au lieu
    de les envoyer, et lit l'historique sans l'écrire.
    """
    _cancel_on_sigterm()
    settings = config.settings
    if dry_run:
        # Rien n'est envoyé à Discord : la pause entre deux messages ne ferait que ralentir l'affichage
        settings = replace(settings, delay_between_discord_msgs=0)
    store = SeenStore(settings.seen_file, read_only=dry_run)
    # Verrou pris avant tout contact avec Vinted : une session en double s'arrête sans rien envoyer
    with store.lock():
        notifier_context = nullcontext(LogNotifier()) if dry_run else DiscordNotifier(settings.status_webhook)
        async with notifier_context as notifier:
            try:
                async with VintedClient() as vinted:
                    monitor = Monitor(settings, config.channels, vinted, notifier, store, once=once)
                    return await monitor.run()
            except (VintedError, AntiBotBlockError):
                # Seule l'ouverture de la session lève ces erreurs, le Monitor traitant celles des cycles.
                # Sans ce message, un bot bloqué dès le démarrage resterait muet dans le salon de statut
                await notifier.send_status_stop(SessionSummary("session Vinted impossible à ouvrir", False, 0, 0))
                raise


def main(argv: list[str] | None = None) -> int:
    """Renvoie le code de sortie : 0 en fin normale, 1 si la configuration, l'initialisation ou l'historique échoue,
    6 si une autre instance tourne déjà, 143 après SIGTERM, sinon la valeur du motif d'arrêt (voir StopReason).
    Un cron ou un superviseur peut ainsi réagir."""
    parser = argparse.ArgumentParser(
        prog="vinted_monitor",
        description="Surveille le catalogue Vinted et relaie les nouvelles annonces vers Discord.",
    )
    parser.add_argument(
        "-c", "--config",
        default="config.toml",
        help="fichier de configuration TOML (défaut : %(default)s)",
    )
    parser.add_argument("--once", action="store_true", help="s'arrêter après le premier cycle réussi")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="afficher les annonces dans les logs sans les envoyer ni modifier l'historique",
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument("-v", "--verbose", action="store_true", help="logs détaillés du bot (niveau DEBUG)")
    verbosity.add_argument(
        "-q", "--quiet", action="store_true", help="console limitée aux avertissements et aux erreurs"
    )
    parser.add_argument(
        "--log-file",
        help="fichier où garder tous les logs, même avec --quiet (rotation au-delà de 5 Mo, 3 anciens gardés)",
    )
    args = parser.parse_args(argv)

    try:
        _setup_logging(args.verbose, args.quiet, args.log_file)
    except OSError as e:
        parser.error(f"fichier de log inaccessible : {e}")  # code de sortie 2, comme une option invalide

    # Les URLs des webhooks (secrets) sont lues depuis le fichier .env du dossier courant
    load_dotenv(find_dotenv(usecwd=True))
    try:
        config = load_config(args.config)
    except ConfigError as e:
        log.error("Configuration invalide : %s", e)
        return 1

    try:
        reason = asyncio.run(run(config, once=args.once, dry_run=args.dry_run))
    except (VintedError, AntiBotBlockError) as e:
        log.error("Échec de l'initialisation de la session Vinted : %s", e)
        if isinstance(e, AntiBotBlockError):
            return StopReason.BLOCKED.value
        if isinstance(e, RateLimitError):
            return StopReason.RATE_LIMITED.value
        return 1
    except StoreLockedError as e:
        log.error("Session annulée : %s", e)
        return EXIT_ALREADY_RUNNING
    except OSError as e:
        # Dossier absent, droits insuffisants, disque plein : le message nomme le fichier en cause
        log.error("Fichier d'historique inaccessible (seen_file) : %s", e)
        return 1
    except KeyboardInterrupt:
        return 0
    except asyncio.CancelledError:
        # Seul SIGTERM annule la tâche principale. L'état a déjà été sauvegardé par Monitor.run.
        return EXIT_SIGTERM
    if reason is not StopReason.TIME_ELAPSED:
        log.error("Session interrompue, code de sortie %s", reason.value)
    return reason.value


if __name__ == "__main__":
    sys.exit(main())
