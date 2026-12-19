import logging
import math
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path

from vinted_monitor.models import Channel, SearchQuery, normalize_label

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
    run_time_minutes: int = 3                # Durée d'activation du bot, 0 pour un fonctionnement sans limite
    seen_file: str = "seen_items.json"       # Fichier des IDs déjà vus
    status_webhook: str | None = None        # Webhook du canal de statut du bot


@dataclass(frozen=True)
class AppConfig:
    """Configuration complète : paramètres généraux et canaux surveillés."""

    settings: Settings
    channels: tuple[Channel, ...]


# Clés acceptées dans le fichier TOML (toute autre clé est une faute de frappe probable)
_ROOT_KEYS = {"settings", "channels"}
_CHANNEL_KEYS = {
    "name", "search_text", "size_ids", "status_ids", "price_to", "webhook_env",
    "price_from", "brand_ids", "catalog_ids", "color_ids", "exclude_words", "sizes", "statuses", "exclude_sellers",
}
# Transmis à l'API, qui les ignore (constaté le 19/12/2026) : sizes et statuses filtrent à leur place
_IGNORED_BY_API = ("size_ids", "status_ids")
# États affichés par Vinted. Les quatre premiers ont été observés dans les réponses de l'API, pas le dernier
KNOWN_STATUSES = ("Neuf avec étiquette", "Neuf sans étiquette", "Très bon état", "Bon état", "Satisfaisant")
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
    raw_settings = data.get("settings", {})
    if not isinstance(raw_settings, dict):
        raise ConfigError("« settings » doit être une table [settings]")
    raw_channels = data.get("channels", [])
    if not isinstance(raw_channels, list):
        raise ConfigError("Les canaux se déclarent avec [[channels]] (double crochet), un bloc par recherche")

    settings = _parse_settings(raw_settings, env)
    channels = tuple(_parse_channel(raw, index, env) for index, raw in enumerate(raw_channels, start=1))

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
    _text(webhook_env, "status_webhook_env", "[settings]")
    for key, value in values.items():
        _check_setting(key, value)

    settings = Settings(**values, status_webhook=env.get(webhook_env) or None)
    # Une pause nulle entre deux cycles enverrait les requêtes en rafale
    if settings.delay_between_cycles <= 0:
        raise ConfigError("delay_between_cycles doit être strictement positif dans [settings]")
    if settings.cycle_jitter >= settings.delay_between_cycles:
        raise ConfigError(
            f"cycle_jitter ({settings.cycle_jitter}) doit être inférieur à delay_between_cycles "
            f"({settings.delay_between_cycles}) dans [settings], sinon la pause peut tomber à zéro"
        )
    if not settings.status_webhook:
        log.warning("Variable %s absente : pas de messages de statut", webhook_env)
    return settings


# Paramètres pour lesquels zéro n'a pas de sens (aucune requête, arrêt immédiat)
_AT_LEAST_ONE = {"max_concurrent_requests", "max_consecutive_errors"}
_SETTINGS_TYPES = {f.name: f.type for f in fields(Settings)}


def _check_setting(key: str, value: object) -> None:
    """Vérifie le type et la valeur d'un paramètre de [settings] d'après le champ de Settings."""
    expected = _SETTINGS_TYPES[key]
    if expected is str:
        _text(value, key, "[settings]")
        return
    _number(value, key, "[settings]", integer=expected is int, minimum=1 if key in _AT_LEAST_ONE else 0)


def _parse_channel(raw: object, index: int, env: Mapping[str, str]) -> Channel:
    where = f"le canal n°{index}"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} doit être un bloc [[channels]]")
    _check_keys(raw, _CHANNEL_KEYS, where)
    for key in ("name", "search_text"):
        if not raw.get(key):
            raise ConfigError(f"Champ obligatoire « {key} » manquant dans {where}")

    name = _text(raw["name"], "name", where)
    where = f"le canal « {name} »"
    prices = {}
    for key in ("price_from", "price_to"):
        if raw.get(key) is not None:
            prices[key] = _number(raw[key], key, where, integer=False, minimum=0, strict=True)
    if prices.get("price_from", 0) > prices.get("price_to", math.inf):
        raise ConfigError(f"« price_from » doit être inférieur ou égal à « price_to » dans {where}")
    query = SearchQuery(
        text=_text(raw["search_text"], "search_text", where),
        size_ids=_ids(raw.get("size_ids", []), "size_ids", where),
        status_ids=_ids(raw.get("status_ids", []), "status_ids", where),
        brand_ids=_ids(raw.get("brand_ids", []), "brand_ids", where),
        catalog_ids=_ids(raw.get("catalog_ids", []), "catalog_ids", where),
        color_ids=_ids(raw.get("color_ids", []), "color_ids", where),
        exclude_words=_words(raw.get("exclude_words", []), "exclude_words", where),
        sizes=_words(raw.get("sizes", []), "sizes", where, example='"M", "L"'),
        statuses=_words(raw.get("statuses", []), "statuses", where, example='"Très bon état"'),
        exclude_sellers=_words(
            raw.get("exclude_sellers", []), "exclude_sellers", where, example='"pseudo", "33207715"'
        ),
        **prices,
    )
    ignored = [key for key in _IGNORED_BY_API if raw.get(key)]
    if ignored:
        log.warning("[%s] %s : ignoré par l'API de Vinted, utilisez plutôt sizes et statuses", name, ", ".join(ignored))
    # Un état mal écrit écarterait toutes les annonces sans erreur : on le signale
    known = {normalize_label(status) for status in KNOWN_STATUSES}
    unknown = [status for status in query.statuses if normalize_label(status) not in known]
    if unknown:
        log.warning("[%s] État inconnu dans statuses : %s (états affichés par Vinted : %s)",
                    name, ", ".join(unknown), ", ".join(KNOWN_STATUSES))

    webhook_env = raw.get("webhook_env")
    if webhook_env is not None:
        _text(webhook_env, "webhook_env", where)
    webhook_url = env.get(webhook_env) if webhook_env else None
    if not webhook_env:
        log.warning("[%s] Aucun webhook_env : les annonces ne seront pas envoyées", name)
    elif not webhook_url:
        log.warning("[%s] Variable %s absente : les annonces ne seront pas envoyées", name, webhook_env)

    return Channel(name, query, webhook_url or None)


def _text(value: object, key: str, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"« {key} » doit être un texte non vide dans {where} (valeur : {value!r})")
    return value


def _number(value: object, key: str, where: str, *, integer: bool, minimum: float, strict: bool = False) -> float:
    """Vérifie qu'une valeur est un nombre fini, supérieur ou égal au minimum (strictement si strict)."""
    # bool est un sous-type de int en Python : true et false ne doivent pas passer pour des nombres
    allowed = int if integer else (int, float)
    if isinstance(value, bool) or not isinstance(value, allowed) or not math.isfinite(value):
        kind = "un entier" if integer else "un nombre"
        raise ConfigError(f"« {key} » doit être {kind} dans {where} (valeur : {value!r})")
    if value < minimum or (strict and value == minimum):
        comparison = "strictement supérieur à" if strict else "supérieur ou égal à"
        raise ConfigError(f"« {key} » doit être {comparison} {minimum} dans {where} (valeur : {value!r})")
    return value


def _ids(value: object, key: str, where: str) -> tuple[int, ...]:
    """Vérifie une liste d'identifiants Vinted : des entiers positifs, entre crochets."""
    if not isinstance(value, list):
        raise ConfigError(f"« {key} » doit être une liste d'entiers entre crochets dans {where}, par exemple [784]")
    return tuple(_number(item, key, where, integer=True, minimum=1) for item in value)


def _words(value: object, key: str, where: str, example: str = '"lot"') -> tuple[str, ...]:
    """Vérifie une liste de mots ou de libellés : des textes non vides, entre crochets."""
    if not isinstance(value, list):
        raise ConfigError(
            f"« {key} » doit être une liste de textes entre crochets dans {where}, par exemple [{example}]"
        )
    words = tuple(_text(word, key, where).strip() for word in value)
    if not all(words):
        raise ConfigError(f"« {key} » ne doit pas contenir de texte vide dans {where}")
    return words


def _check_keys(table: dict, allowed: set[str], where: str) -> None:
    unknown = set(table) - allowed
    if unknown:
        raise ConfigError(f"Clé(s) inconnue(s) dans {where} : {', '.join(sorted(unknown))}")
