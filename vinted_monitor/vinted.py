import asyncio
import logging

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


class AntiBotBlockError(Exception):
    """Levée lorsque Vinted refuse catégoriquement l'accès (double 403 / captcha)."""


class VintedClient:
    """Client HTTP/2 asynchrone en session invitée sur l'API catalogue de Vinted."""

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
        if res.status_code != 200:
            raise AntiBotBlockError(f"Page d'accueil inaccessible (Code {res.status_code})")

    async def _refresh_cookies(self) -> None:
        async with self._refresh_lock:
            self._client.cookies.clear()
            await self._load_cookies()

    async def _get(self, channel: Channel) -> httpx.Response:
        try:
            return await self._client.get(API_URL, params=channel.query.to_params(), headers=API_HEADERS)
        except httpx.HTTPError as e:
            raise VintedError(f"Erreur réseau : {e}") from e

    async def fetch(self, channel: Channel) -> list[Item]:
        """Renvoie les dernières annonces d'un canal."""
        res = await self._get(channel)

        # Cookies expirés : on renouvelle la session puis on réessaie une fois
        if res.status_code in (401, 403):
            log.warning("[%s] Accès refusé (Code %s), renouvellement des cookies", channel.name, res.status_code)
            await self._refresh_cookies()
            res = await self._get(channel)
            if res.status_code in (401, 403):
                raise AntiBotBlockError(
                    f"Blocage persistant sur l'API après renouvellement (Code {res.status_code})"
                )

        if res.status_code != 200:
            raise VintedError(f"Erreur API Vinted (Code {res.status_code})")

        try:
            raw_items = res.json().get("items", [])
        except ValueError as e:
            raise VintedError("Réponse JSON invalide") from e

        return [Item.from_api(raw) for raw in raw_items]
