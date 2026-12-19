import asyncio
import logging
import math
from typing import Protocol

import httpx

from vinted_monitor.models import VINTED_BASE_URL, Channel, Item

log = logging.getLogger(__name__)

API_URL = "https://api.vinted.fr/svc-catalogue/items"

# En-têtes d'un navigateur Chrome récent, cohérents entre eux (User-Agent et Client Hints)
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate",  # pas de "br" : le paquet brotli n'est pas installé
    "sec-ch-ua": '"Chromium";v="128", "Not;A=Brand";v="24", "Google Chrome";v="128"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"macOS"',
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
    "Referer": f"{VINTED_BASE_URL}/catalog",
}

# En-têtes envoyés par le site lors de ses appels à api.vinted.fr (requête cross-origin)
API_HEADERS = {
    "Origin": VINTED_BASE_URL,
    "sec-fetch-site": "same-site",
    "Platform": "web",
    "X-Next-App": "marketplace-web",
}


class VintedError(Exception):
    """Erreur temporaire de l'API Vinted (réseau, 5xx, réponse invalide)."""


class RateLimitError(VintedError):
    """Vinted demande de ralentir (Code 429). retry_after : délai demandé en secondes, s'il est lisible."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class ApiFormatError(VintedError):
    """Réponse lisible, mais dont aucune annonce n'a le format attendu : l'API a sans doute changé."""


class AntiBotBlockError(Exception):
    """Levée lorsque Vinted refuse catégoriquement l'accès (double 403 / captcha)."""


def _rate_limit_error(res: httpx.Response, target: str) -> RateLimitError:
    """Construit l'erreur d'un 429 avec le délai de l'en-tête Retry-After, en secondes.

    La forme date HTTP de l'en-tête, rare, est ignorée : la pause retombe alors sur le backoff du Monitor.
    """
    try:
        delay = float(res.headers.get("Retry-After", ""))
    except ValueError:
        delay = None
    if delay is not None and (not math.isfinite(delay) or delay < 0):
        delay = None
    return RateLimitError(f"Trop de requêtes vers {target} (Code 429)", delay)


class CatalogClient(Protocol):
    """Source des annonces dont dépend le Monitor : le VintedClient, ou un faux client dans les tests.

    Le Monitor ne connaît que ce contrat : un autre client n'a qu'à implémenter cette méthode.
    """

    async def fetch(self, channel: Channel, page: int = 1) -> list[Item]:
        """Renvoie une page d'annonces du canal, de la plus récente à la plus ancienne.

        Les pages sont numérotées à partir de 1 et contiennent au plus PER_PAGE annonces : le Monitor charge
        la page 2 quand la première est pleine et entièrement nouvelle. Lève :
        - RateLimitError quand la plateforme demande de ralentir, avec le délai demandé s'il est connu ;
        - ApiFormatError quand aucune annonce n'a le format attendu, signe d'un changement de l'API ;
        - VintedError pour toute autre erreur temporaire : seul ce canal échoue, pour ce cycle ;
        - AntiBotBlockError quand l'accès reste refusé : le Monitor arrête aussitôt la session.
        """
        ...


class VintedClient:
    """Client HTTP/2 asynchrone en session invitée sur l'API catalogue de Vinted. Implémente CatalogClient."""

    def __init__(
        self,
        headers: dict[str, str] = DEFAULT_HEADERS,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,  # permet d'injecter un faux réseau en test
    ):
        self._client = httpx.AsyncClient(
            headers=headers,
            http2=True,
            follow_redirects=True,
            timeout=timeout,
            transport=transport,
        )
        # Évite que plusieurs canaux renouvellent les cookies en même temps
        self._refresh_lock = asyncio.Lock()
        # Incrémentée à chaque renouvellement tenté : un canal refusé avec d'anciens cookies le détecte
        self._session_generation = 0
        # Erreur du dernier renouvellement, transmise aux canaux qui l'attendaient au lieu de le retenter
        self._refresh_error: Exception | None = None

    async def __aenter__(self) -> "VintedClient":
        try:
            await self._load_cookies()
        except BaseException:
            await self._client.aclose()
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        await self._client.aclose()

    async def _load_cookies(self) -> None:
        """Visite la page d'accueil pour obtenir les cookies de session invitée."""
        try:
            res = await self._client.get(VINTED_BASE_URL)
        except httpx.HTTPError as e:
            raise VintedError(f"Initialisation de session impossible : {e}") from e
        if res.status_code in (401, 403):
            raise AntiBotBlockError(f"Page d'accueil refusée (Code {res.status_code})")
        if res.status_code == 429:
            raise _rate_limit_error(res, "la page d'accueil")
        if res.status_code != 200:
            # Maintenance ou panne passagère (5xx) : erreur temporaire, réessayée au cycle suivant
            raise VintedError(f"Page d'accueil indisponible (Code {res.status_code})")

    async def _refresh_cookies(self, generation: int) -> None:
        """Renouvelle la session, sauf si un autre canal l'a déjà tenté depuis la génération indiquée."""
        async with self._refresh_lock:
            if generation != self._session_generation:
                # Renouvellement fait pendant l'attente du verrou : on reprend son résultat sans le refaire
                if self._refresh_error is not None:
                    raise VintedError(f"Session non renouvelée : {self._refresh_error}")
                return
            self._client.cookies.clear()
            try:
                await self._load_cookies()
                self._refresh_error = None
            except Exception as e:
                self._refresh_error = e
                raise
            finally:
                self._session_generation += 1

    async def _get(self, channel: Channel, page: int) -> httpx.Response:
        try:
            return await self._client.get(API_URL, params=channel.query.to_params(page), headers=API_HEADERS)
        except httpx.HTTPError as e:
            raise VintedError(f"Erreur réseau : {e}") from e

    async def fetch(self, channel: Channel, page: int = 1) -> list[Item]:
        """Renvoie les annonces d'un canal, de la plus récente à la plus ancienne, page par page."""
        generation = self._session_generation
        res = await self._get(channel, page)

        # Cookies expirés : on renouvelle la session puis on réessaie une fois
        if res.status_code in (401, 403):
            log.warning("[%s] Accès refusé (Code %s), renouvellement des cookies", channel.name, res.status_code)
            await self._refresh_cookies(generation)
            res = await self._get(channel, page)
            if res.status_code in (401, 403):
                raise AntiBotBlockError(
                    f"Blocage persistant sur l'API après renouvellement (Code {res.status_code})"
                )

        if res.status_code == 429:
            raise _rate_limit_error(res, "l'API Vinted")
        if res.status_code != 200:
            raise VintedError(f"Erreur API Vinted (Code {res.status_code})")

        try:
            data = res.json()
        except ValueError as e:
            raise VintedError("Réponse JSON invalide") from e
        if not isinstance(data, dict):
            raise ApiFormatError("Réponse JSON inattendue : un objet était attendu")
        # Une recherche sans résultat renvoie "items": [] (vérifié le 19/12/2026) : sans la clé, le format a changé
        if "items" not in data:
            raise ApiFormatError("Réponse JSON inattendue : pas de liste d'annonces")
        raw_items = data["items"] or []
        if not isinstance(raw_items, list):
            raise ApiFormatError("Réponse JSON inattendue : la liste des annonces est invalide")

        # Annonce par annonce : une seule annonce atypique ne doit pas faire perdre tout le canal
        items, errors = [], []
        for raw in raw_items:
            try:
                items.append(Item.from_api(raw))
            except (AttributeError, TypeError, ValueError) as e:
                errors.append(e)
        # Toutes rejetées : le format a sans doute changé. Le canal échoue au lieu de paraître sans nouveauté.
        if errors and not items:
            raise ApiFormatError(f"Format des annonces inattendu, les {len(errors)} annonces rejetées : {errors[0]}")
        for e in errors:
            log.warning("[%s] Annonce ignorée, format inattendu : %s", channel.name, e)
        return items
