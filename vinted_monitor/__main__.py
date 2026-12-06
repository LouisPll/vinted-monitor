"""Point d'entrée : python -m vinted_monitor [--config config.toml]"""

import argparse
import asyncio
import logging
import sys

from dotenv import find_dotenv, load_dotenv

from vinted_monitor.config import AppConfig, ConfigError, load_config
from vinted_monitor.monitor import Monitor
from vinted_monitor.notifiers import DiscordNotifier
from vinted_monitor.storage import SeenStore
from vinted_monitor.vinted import AntiBotBlockError, VintedClient, VintedError

log = logging.getLogger("vinted_monitor")


async def run(config: AppConfig) -> None:
    """Assemble les composants puis lance la surveillance."""
    settings = config.settings
    async with VintedClient() as vinted, DiscordNotifier(settings.status_webhook) as notifier:
        monitor = Monitor(settings, config.channels, vinted, notifier, SeenStore(settings.seen_file))
        await monitor.run()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="vinted_monitor",
        description="Surveille le catalogue Vinted et relaie les nouvelles annonces vers Discord.",
    )
    parser.add_argument(
        "-c", "--config",
        default="config.toml",
        help="fichier de configuration TOML (défaut : %(default)s)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    # httpx journalise chaque requête en INFO : trop verbeux
    logging.getLogger("httpx").setLevel(logging.WARNING)

    # Les URLs des webhooks (secrets) sont lues depuis le fichier .env du dossier courant
    load_dotenv(find_dotenv(usecwd=True))
    try:
        config = load_config(args.config)
    except ConfigError as e:
        log.error("Configuration invalide : %s", e)
        return 1

    try:
        asyncio.run(run(config))
    except (VintedError, AntiBotBlockError) as e:
        log.error("Échec de l'initialisation de la session Vinted : %s", e)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
