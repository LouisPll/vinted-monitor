import logging
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path

from vinted_monitor.models import Channel, SearchQuery

log = logging.getLogger(__name__)

DEFAULT_STATUS_WEBHOOK_ENV = "WEBHOOK_STATUT"


class ConfigError(Exception):
    """Fichier de configuration absent ou invalide."""


@dataclass(frozen=True)
class Settings:
    """Paramètres de fonctionnement du bot (délais en secondes)."""

    delay_between_discord_msgs: float = 0.6  # Pause entre deux messages pour ne pas spammer le webhook
    delay_between_cycles: float = 10         # Pause avant de recommencer un tour complet
    cycle_jitter: float = 3                  # Variance aléatoire (±) ajoutée à la pause entre cycles
    retry_delay: float = 10                  # Pause après un cycle en erreur
    cold_start_limit: int = 5                # Articles envoyés par canal au tout premier lancement
    max_consecutive_errors: int = 3          # Cycles en erreur d'affilée avant l'arrêt du bot
    max_concurrent_requests: int = 3         # Requêtes Vinted simultanées max
    run_time_minutes: int = 3                # Durée d'activation du bot
    seen_file: str = "seen_items.json"       # Fichier des IDs déjà vus
    status_webhook: str | None = None        # Webhook du canal de statut du bot


@dataclass(frozen=True)
class AppConfig:
    """Configuration complète : paramètres généraux et canaux surveillés."""

    settings: Settings
    channels: tuple[Channel, ...]


# Clés acceptées dans le fichier TOML (toute autre clé est une faute de frappe probable)
_ROOT_KEYS = {"settings", "channels"}
_CHANNEL_KEYS = {"name", "search_text", "size_ids", "status_ids", "price_to", "webhook_env"}
# Le webhook de statut est un secret : on ne donne que le nom de sa variable d'environnement
_SETTINGS_KEYS = {f.name for f in fields(Settings)} - {"status_webhook"} | {"status_webhook_env"}


def load_config(path: str | Path, env: Mapping[str, str] = os.environ) -> AppConfig:
    """Lit le fichier TOML et résout les URLs des webhooks depuis les variables d'environnement."""
    path = Path(path)
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(
            f"Fichier {path} introuvable : copiez config.example.toml en config.toml puis adaptez-le"
        ) from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path} n'est pas un fichier TOML valide : {e}") from e

    _check_keys(data, _ROOT_KEYS, "la racine du fichier")
    settings = _parse_settings(data.get("settings", {}), env)
    channels = tuple(
        _parse_channel(raw, index, env) for index, raw in enumerate(data.get("channels", []), start=1)
    )

    if not channels:
        raise ConfigError(f"Aucun canal déclaré dans {path} (ajoutez au moins un bloc [[channels]])")
    names = [channel.name for channel in channels]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ConfigError(f"Noms de canaux en double : {', '.join(duplicates)}")

    return AppConfig(settings, channels)


def _parse_settings(raw: dict, env: Mapping[str, str]) -> Settings:
    _check_keys(raw, _SETTINGS_KEYS, "[settings]")
    values = dict(raw)
    webhook_env = values.pop("status_webhook_env", DEFAULT_STATUS_WEBHOOK_ENV)
    status_webhook = env.get(webhook_env) or None
    if not status_webhook:
        log.warning("Variable %s absente : pas de messages de statut", webhook_env)
    return Settings(**values, status_webhook=status_webhook)


def _parse_channel(raw: dict, index: int, env: Mapping[str, str]) -> Channel:
    where = f"le canal n°{index}"
    _check_keys(raw, _CHANNEL_KEYS, where)
    for key in ("name", "search_text"):
        if not raw.get(key):
            raise ConfigError(f"Champ obligatoire « {key} » manquant dans {where}")

    name = raw["name"]
    query = SearchQuery(
        text=raw["search_text"],
        size_ids=tuple(raw.get("size_ids", ())),
        status_ids=tuple(raw.get("status_ids", ())),
        price_to=raw.get("price_to"),
    )

    webhook_env = raw.get("webhook_env")
    webhook_url = env.get(webhook_env) if webhook_env else None
    if not webhook_env:
        log.warning("[%s] Aucun webhook_env : les annonces ne seront pas envoyées", name)
    elif not webhook_url:
        log.warning("[%s] Variable %s absente : les annonces ne seront pas envoyées", name, webhook_env)

    return Channel(name, query, webhook_url or None)


def _check_keys(table: dict, allowed: set[str], where: str) -> None:
    unknown = set(table) - allowed
    if unknown:
        raise ConfigError(f"Clé(s) inconnue(s) dans {where} : {', '.join(sorted(unknown))}")
