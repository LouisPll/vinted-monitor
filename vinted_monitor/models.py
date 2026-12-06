from dataclasses import dataclass
from datetime import datetime

VINTED_BASE_URL = "https://www.vinted.fr"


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
    created_at_ts: int | None

    @classmethod
    def from_api(cls, raw: dict) -> "Item":
        """Construit un Item à partir des données brutes de l'API Vinted."""
        photo = raw.get("photo") or {}
        photo_url = photo.get("url") or photo.get("full_size_url")

        # Timestamp de mise en ligne (Vinted le place souvent dans la photo)
        ts = (
            raw.get("created_at_ts")
            or raw.get("updated_at_ts")
            or (photo.get("high_resolution") or {}).get("timestamp")
        )
        if not ts and raw.get("created_at"):
            try:
                iso_str = raw["created_at"].replace("Z", "+00:00")
                ts = int(datetime.fromisoformat(iso_str).timestamp())
            except ValueError:
                ts = None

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

        return cls(
            id=str(raw.get("id")),
            title=raw.get("title") or "Article Vinted",
            price=str(amount) if amount is not None else "N/C",
            currency=currency,
            size=raw.get("size_title") or box_size or "N/A",
            brand=raw.get("brand_title") or box.get("first_line") or "N/A",
            status=raw.get("status") or box_status or "N/A",
            url=url,
            photo_url=photo_url,
            created_at_ts=int(ts) if ts else None,
        )


@dataclass(frozen=True, slots=True)
class SearchQuery:
    """Critères d'une recherche Vinted, convertis en paramètres d'URL."""

    text: str
    size_ids: tuple[int, ...] = ()
    status_ids: tuple[int, ...] = ()
    price_to: int | None = None

    def to_params(self) -> list[tuple[str, str]]:
        params = [
            ("search_text", self.text),
            ("order", "newest_first"),
            ("page", "1"),
            ("per_page", "20"),
            ("currency", "EUR"),
        ]
        params += [("size_ids[]", str(s)) for s in self.size_ids]
        params += [("status_ids[]", str(s)) for s in self.status_ids]
        if self.price_to is not None:
            params.append(("price_to", str(self.price_to)))
        return params


@dataclass(frozen=True, slots=True)
class Channel:
    """Un canal surveillé : une recherche Vinted reliée à un webhook Discord."""

    name: str
    query: SearchQuery
    webhook_url: str | None
