from vinted_monitor.models import Item, SearchQuery


def test_from_api_ancien_format():
    raw = {
        "id": 123,
        "title": "Pull en laine",
        "price": "25.0",
        "size_title": "M",
        "brand_title": "Marque Test",
        "status": "Très bon état",
        "url": "https://www.vinted.fr/items/123-pull-en-laine",
        "photo": {"url": "https://images.example/123.jpg"},
        "created_at_ts": 1700000000,
    }

    assert Item.from_api(raw) == Item(
        id="123",
        title="Pull en laine",
        price="25.0",
        currency="EUR",
        size="M",
        brand="Marque Test",
        status="Très bon état",
        url="https://www.vinted.fr/items/123-pull-en-laine",
        photo_url="https://images.example/123.jpg",
        created_at_ts=1700000000,
    )


def test_from_api_nouveau_format_item_box():
    raw = {
        "id": 456,
        "title": "Veste",
        "price": {"amount": "42.5", "currency_code": "EUR"},
        "path": "/items/456-veste",
        "item_box": {"first_line": "Marque Test", "second_line": "M · Bon état"},
        "photo": {
            "full_size_url": "https://images.example/456.jpg",
            "high_resolution": {"timestamp": 1700000500},
        },
    }

    item = Item.from_api(raw)

    assert item.price == "42.5"
    assert item.brand == "Marque Test"
    assert item.size == "M"
    assert item.status == "Bon état"
    assert item.url == "https://www.vinted.fr/items/456-veste"  # chemin relatif rendu absolu
    assert item.photo_url == "https://images.example/456.jpg"
    assert item.created_at_ts == 1700000500


def test_from_api_item_box_sans_taille():
    item = Item.from_api({"id": 1, "item_box": {"second_line": "Neuf avec étiquette"}})

    assert item.size == "N/A"
    assert item.status == "Neuf avec étiquette"


def test_from_api_devise_etrangere():
    item = Item.from_api({"id": 1, "price": {"amount": "99", "currency_code": "PLN"}})

    assert (item.price, item.currency) == ("99", "PLN")


def test_from_api_date_iso_en_secours():
    item = Item.from_api({"id": 1, "created_at": "2024-01-01T12:00:00Z"})

    assert item.created_at_ts == 1704110400


def test_from_api_date_iso_invalide():
    item = Item.from_api({"id": 1, "created_at": "pas une date"})

    assert item.created_at_ts is None


def test_from_api_champs_absents():
    item = Item.from_api({"id": 7})

    assert item.id == "7"
    assert item.title == "Article Vinted"
    assert item.price == "N/C"
    assert (item.size, item.brand, item.status) == ("N/A", "N/A", "N/A")
    assert item.photo_url is None
    assert item.created_at_ts is None


def test_search_query_sans_filtre():
    assert SearchQuery("pull").to_params() == [
        ("search_text", "pull"),
        ("order", "newest_first"),
        ("page", "1"),
        ("per_page", "20"),
        ("currency", "EUR"),
    ]


def test_search_query_avec_filtres():
    params = SearchQuery("pull", size_ids=(207, 208), status_ids=(6,), price_to=50).to_params()

    assert ("size_ids[]", "207") in params
    assert ("size_ids[]", "208") in params
    assert ("status_ids[]", "6") in params
    assert ("price_to", "50") in params
