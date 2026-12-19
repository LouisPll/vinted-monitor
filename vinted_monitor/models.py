import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

VINTED_BASE_URL = "https://www.vinted.fr"
PER_PAGE = 20  # Annonces renvoyées par page de résultats
QUERY_CURRENCY = "EUR"  # Devise des prix demandés à l'API, et des bornes price_from / price_to
UNKNOWN = "N/A"  # Valeur d'un champ texte absent de l'annonce (taille, marque, état)


def normalize_label(label: str) -> str:
    """Forme comparable d'un libellé de taille ou d'état : sans majuscules, accents ni espaces superflus.

    « Très bon état » et « tres bon etat » donnent le même résultat, de même que « EU 36 » écrit avec
    l'espace insécable que Vinted place dans certaines tailles.
    """
    decomposed = unicodedata.normalize("NFKD", label)
    without_accents = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(without_accents.casefold().split())


def _label_allowed(label: str, allowed: tuple[str, ...]) -> bool:
    """Vrai sans filtre, pour un libellé absent de l'annonce, ou s'il figure parmi les libellés acceptés."""
    label = str(label)
    if not allowed or not label or label == UNKNOWN:
        return True
    return normalize_label(label) in {normalize_label(value) for value in allowed}


def parse_price_cents(price: str) -> int | None:
    """Convertit un prix affiché en centimes : "10" donne 1000, "12.5" et "12,50" donnent 1250.

    Renvoie None pour un prix absent, illisible ou négatif ("N/C", "", "abc"). Le calcul passe par Decimal
    et non par float, qui arrondit mal : float("0.29") * 100 vaut 28.999999999999996.
    """
    try:
        amount = Decimal(price.strip().replace(",", "."))
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return int((amount * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _timestamp(value: object) -> int | None:
    """Horodatage Unix en secondes, ou None s'il est absent ou illisible."""
    if not value:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _iso_timestamp(value: object) -> int | None:
    """Horodatage Unix d'une date ISO 8601 comme "2024-01-01T12:00:00Z", ou None si elle est illisible."""
    if not isinstance(value, str):
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class Item:
    """Annonce Vinted normalisée."""

    id: str
    title: str
    price: str
    currency: str
    size: str
    brand: str
    status: str
    url: str
    photo_url: str | None
    created_at_ts: int | None  # mise en ligne
    updated_at_ts: int | None = None  # dernière mise à jour, rapprochée quand le vendeur remonte l'annonce
    seller: str = UNKNOWN  # pseudo du vendeur, qu'il peut changer
    seller_id: str | None = None  # identifiant du vendeur, qui ne change pas

    @property
    def price_cents(self) -> int | None:
        """Prix en centimes, pour les calculs (tri, filtrage, historique). None si le prix est inconnu.

        Calculé à partir de price, la chaîne affichée, pour que les deux ne puissent pas diverger.
        """
        return parse_price_cents(self.price)

    @classmethod
    def from_api(cls, raw: dict) -> "Item":
        """Construit un Item à partir des données brutes de l'API Vinted.

        Lève ValueError si l'annonce n'a pas d'identifiant : elle recevrait sinon l'ID "None",
        et serait dédupliquée avec toutes les autres annonces dans le même cas.
        """
        if raw.get("id") is None:
            raise ValueError("annonce sans identifiant")
        photo = raw.get("photo") or {}
        photo_url = photo.get("url") or photo.get("full_size_url")

        # Mise en ligne : champs explicites, sinon horodatage de la photo. Vinted n'en fournit plus aucun depuis
        # décembre 2026 ; ils restent lus au cas où ils reviendraient. Une remontée de l'annonce ne change pas
        # la photo. Une date illisible est ignorée, sans perdre l'annonce.
        created_at_ts = (
            _timestamp(raw.get("created_at_ts"))
            or _iso_timestamp(raw.get("created_at"))
            or _timestamp((photo.get("high_resolution") or {}).get("timestamp"))
        )
        # Mise à jour : jamais présentée comme une mise en ligne, sinon une annonce remontée paraîtrait neuve
        updated_at_ts = _timestamp(raw.get("updated_at_ts"))

        raw_price = raw.get("price")
        if isinstance(raw_price, dict):
            amount = raw_price.get("amount")
            currency = raw_price.get("currency_code") or "EUR"
        else:
            amount, currency = raw_price, "EUR"

        path = raw.get("path") or raw.get("url") or ""
        url = path if path.startswith("http") else f"{VINTED_BASE_URL}{path}"

        # Nouveau format de l'API : marque, taille et état sont dans "item_box"
        # first_line = "Nike", second_line = "M · Bon état" (ou juste "Bon état" sans taille)
        box = raw.get("item_box") or {}
        box_size, box_status = None, None
        second_line = box.get("second_line") or ""
        if " · " in second_line:
            box_size, box_status = second_line.split(" · ", 1)
        elif second_line:
            box_status = second_line

        # Vendeur : "user": {"id": 33207715, "login": "pseudo", "business": false} (vérifié le 19/12/2026).
        # Absent ou illisible, il est inconnu : l'annonce n'est pas perdue pour autant
        user = raw.get("user")
        if not isinstance(user, dict):
            user = {}
        seller_id = user.get("id")

        return cls(
            id=str(raw.get("id")),
            title=raw.get("title") or "Article Vinted",
            price=str(amount) if amount is not None else "N/C",
            currency=currency,
            size=raw.get("size_title") or box_size or UNKNOWN,
            brand=raw.get("brand_title") or box.get("first_line") or UNKNOWN,
            status=raw.get("status") or box_status or UNKNOWN,
            url=url,
            photo_url=photo_url,
            created_at_ts=created_at_ts,
            updated_at_ts=updated_at_ts,
            seller=str(user.get("login") or UNKNOWN),
            seller_id=str(seller_id) if seller_id is not None else None,
        )


@dataclass(frozen=True, slots=True)
class SearchQuery:
    """Critères d'une recherche Vinted, convertis en paramètres d'URL."""

    text: str
    size_ids: tuple[int, ...] = ()
    status_ids: tuple[int, ...] = ()
    price_to: float | None = None
    price_from: float | None = None
    brand_ids: tuple[int, ...] = ()
    catalog_ids: tuple[int, ...] = ()
    color_ids: tuple[int, ...] = ()
    exclude_words: tuple[str, ...] = ()  # filtre local : mots qui écartent une annonce s'ils sont dans son titre
    # Filtres locaux sur les libellés affichés par Vinted, car l'API ignore size_ids et status_ids
    sizes: tuple[str, ...] = ()     # tailles acceptées, comme « M » ou « 42 »
    statuses: tuple[str, ...] = ()  # états acceptés, comme « Très bon état »
    exclude_sellers: tuple[str, ...] = ()  # filtre local : vendeurs écartés, par pseudo ou par identifiant

    def to_params(self, page: int = 1) -> list[tuple[str, str]]:
        params = [
            ("search_text", self.text),
            ("order", "newest_first"),
            ("page", str(page)),
            ("per_page", str(PER_PAGE)),
            ("currency", QUERY_CURRENCY),
        ]
        params += [("size_ids[]", str(s)) for s in self.size_ids]
        params += [("status_ids[]", str(s)) for s in self.status_ids]
        if self.price_to is not None:
            params.append(("price_to", str(self.price_to)))
        # Ajoutés après les critères historiques, et seulement s'ils sont utilisés : les paramètres d'une
        # recherche existante, donc la clé de son canal, ne changent pas
        if self.price_from is not None:
            params.append(("price_from", str(self.price_from)))
        params += [("brand_ids[]", str(b)) for b in self.brand_ids]
        params += [("catalog_ids[]", str(c)) for c in self.catalog_ids]
        params += [("color_ids[]", str(c)) for c in self.color_ids]
        return params

    def matches(self, item: Item) -> bool:
        """Filtres appliqués localement à une annonce renvoyée par l'API.

        Écarte les titres contenant un mot exclu, cherché comme mot entier et sans tenir compte de la casse
        (« lot » n'écarte pas « culotte »). Écarte aussi les tailles et les états absents des libellés acceptés,
        comparés sans majuscules ni accents ; une annonce sans taille ou sans état lisible est gardée.
        Écarte les vendeurs de la liste noire, reconnus à leur pseudo, sans tenir compte de la casse, ou à leur
        identifiant. Revérifie enfin les bornes de prix, au cas où l'API en ignorerait une, sauf pour un prix
        illisible ou dans une autre devise, qui ne se compare pas.
        """
        title = str(item.title)
        if any(re.search(rf"\b{re.escape(word)}\b", title, re.IGNORECASE) for word in self.exclude_words):
            return False
        if self.exclude_sellers:
            excluded = {seller.casefold() for seller in self.exclude_sellers}
            if item.seller.casefold() in excluded or item.seller_id in excluded:
                return False
        if not _label_allowed(item.size, self.sizes) or not _label_allowed(item.status, self.statuses):
            return False
        cents = item.price_cents
        if cents is None or item.currency != QUERY_CURRENCY:
            return True
        if self.price_from is not None and cents < parse_price_cents(str(self.price_from)):
            return False
        return self.price_to is None or cents <= parse_price_cents(str(self.price_to))


@dataclass(frozen=True, slots=True)
class Channel:
    """Un canal surveillé : une recherche Vinted reliée à un webhook Discord."""

    name: str
    query: SearchQuery
    webhook_url: str | None

    @property
    def key(self) -> str:
        """Identifiant stable du canal : son nom suivi d'une empreinte de ses critères de recherche.

        Modifier les critères change la clé, ce qui relance le cold start du canal. L'empreinte vient
        de hashlib, car hash() donne un résultat différent à chaque lancement de Python. Elle porte
        toujours sur la première page, pour que la pagination ne change pas la clé.
        """
        params = self.query.to_params()
        # Les filtres locaux, hors de l'URL, comptent quand même dans les critères. Absents, ils n'ajoutent
        # rien : la clé d'un canal qui ne les utilise pas reste la même. Seule la liste noire de vendeurs n'y
        # entre pas : on la complète au fil de l'eau, et ni l'allonger ni la raccourcir ne fait apparaître
        # d'annonces en masse, puisque les annonces écartées sont marquées vues. Pas de cold start inutile.
        params += [("exclude_words[]", word) for word in self.query.exclude_words]
        params += [("sizes[]", size) for size in self.query.sizes]
        params += [("statuses[]", status) for status in self.query.statuses]
        criteria = json.dumps(params, ensure_ascii=False)
        return f"{self.name}:{hashlib.sha256(criteria.encode()).hexdigest()[:12]}"
