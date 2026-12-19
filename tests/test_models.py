import pytest

from vinted_monitor.models import Channel, Item, SearchQuery, parse_price_cents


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
        "user": {"business": False, "id": 33207715, "login": "vendeur.test"},
    }

    item = Item.from_api(raw)

    assert (item.seller, item.seller_id) == ("vendeur.test", "33207715")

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
    assert (item.seller, item.seller_id) == ("N/A", None)


def test_from_api_vendeur_illisible_garde_l_annonce():
    for user in ("vendeur.test", None, {"login": None}):
        item = Item.from_api({"id": 7, "user": user})

        assert (item.seller, item.seller_id) == ("N/A", None)


def test_from_api_horodatage_illisible_ignore():
    # L'annonce reste valable : elle sera envoyée sans date plutôt que perdue
    item = Item.from_api({"id": 7, "created_at_ts": "demain"})

    assert item.id == "7"
    assert item.created_at_ts is None


def test_from_api_annonce_remontee_garde_sa_date_de_publication():
    # Remontée par son vendeur : la mise à jour est récente, la photo date de la mise en ligne
    raw = {"id": 1, "updated_at_ts": 1700900000, "photo": {"high_resolution": {"timestamp": 1700000000}}}

    item = Item.from_api(raw)

    assert (item.created_at_ts, item.updated_at_ts) == (1700000000, 1700900000)


def test_from_api_date_de_mise_a_jour_seule_n_est_pas_une_publication():
    item = Item.from_api({"id": 1, "updated_at_ts": 1700900000})

    assert (item.created_at_ts, item.updated_at_ts) == (None, 1700900000)


def test_from_api_date_iso_preferee_a_l_horodatage_de_la_photo():
    raw = {"id": 1, "created_at": "2024-01-01T12:00:00Z", "photo": {"high_resolution": {"timestamp": 1700000000}}}

    assert Item.from_api(raw).created_at_ts == 1704110400


def test_from_api_horodatage_illisible_remplace_par_celui_de_la_photo():
    raw = {"id": 1, "created_at_ts": "demain", "photo": {"high_resolution": {"timestamp": 1700000000}}}

    assert Item.from_api(raw).created_at_ts == 1700000000


def test_from_api_sans_identifiant_leve_une_erreur():
    with pytest.raises(ValueError):
        Item.from_api({"title": "Sans identifiant"})


@pytest.mark.parametrize(
    "price, cents",
    [
        ("10", 1000),
        ("12.5", 1250),
        ("12,50", 1250),
        (" 7.99 ", 799),
        ("0.29", 29),  # en float, 0.29 * 100 donne 28.999999999999996
        ("12.345", 1235),  # arrondi au centime le plus proche
        ("N/C", None),
        ("", None),
        ("abc", None),
        ("NaN", None),
        ("-5", None),
    ],
)
def test_conversion_du_prix_en_centimes(price, cents):
    assert parse_price_cents(price) == cents


def test_prix_en_centimes_d_une_annonce():
    item = Item.from_api({"id": 1, "price": {"amount": "0.29", "currency_code": "EUR"}})
    sans_prix = Item.from_api({"id": 2})

    assert (item.price, item.price_cents) == ("0.29", 29)
    assert (sans_prix.price, sans_prix.price_cents) == ("N/C", None)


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


def test_search_query_page_suivante():
    params = SearchQuery("pull").to_params(page=2)

    assert ("page", "2") in params
    assert ("page", "1") not in params


def test_search_query_filtres_supplementaires():
    query = SearchQuery("pull", price_from=10, brand_ids=(53,), catalog_ids=(79,), color_ids=(1, 2))

    params = query.to_params()

    assert ("price_from", "10") in params
    assert ("brand_ids[]", "53") in params
    assert ("catalog_ids[]", "79") in params
    assert [value for key, value in params if key == "color_ids[]"] == ["1", "2"]


def test_mots_exclus_cherches_comme_mots_entiers_sans_tenir_compte_de_la_casse():
    query = SearchQuery("pull", exclude_words=("lot", "taché"))

    assert not query.matches(Item.from_api({"id": 1, "title": "LOT de 3 pulls"}))
    assert not query.matches(Item.from_api({"id": 2, "title": "Pull taché au col"}))
    assert query.matches(Item.from_api({"id": 3, "title": "Culotte en coton"}))  # « lot » dans un autre mot


def test_bornes_de_prix_reverifiees_localement():
    query = SearchQuery("pull", price_from=10, price_to=50)

    def annonce(price, currency="EUR"):
        return Item.from_api({"id": 1, "price": {"amount": price, "currency_code": currency}})

    assert query.matches(annonce("10")) and query.matches(annonce("50"))
    assert not query.matches(annonce("9.99"))
    assert not query.matches(annonce("50.01"))
    # Sans prix lisible ou dans une autre devise, la comparaison n'a pas de sens : l'annonce est gardée
    assert query.matches(annonce("N/C"))
    assert query.matches(annonce("5", currency="PLN"))


def annonce_avec(second_line: str) -> Item:
    """Annonce au nouveau format, dont la taille et l'état sont lus dans item_box."""
    return Item.from_api({"id": 1, "item_box": {"second_line": second_line}})


def test_tailles_et_etats_filtres_localement():
    query = SearchQuery("veste", sizes=("M", "L"), statuses=("Neuf avec étiquette", "Très bon état"))

    assert query.matches(annonce_avec("M · Très bon état"))
    assert query.matches(annonce_avec("L · Neuf avec étiquette"))
    assert not query.matches(annonce_avec("XL · Très bon état"))  # taille non demandée
    assert not query.matches(annonce_avec("M · Bon état"))  # état non demandé


def test_libelles_compares_sans_majuscules_accents_ni_espaces_insecables():
    query = SearchQuery("jean", sizes=("eu 36",), statuses=("tres bon etat",))

    # Vinted sépare « EU » et « 36 » par une espace insécable
    assert query.matches(annonce_avec("EU\xa036 · Très bon état"))
    assert not query.matches(annonce_avec("EU\xa038 · Très bon état"))


def test_annonce_sans_taille_ni_etat_lisible_gardee():
    query = SearchQuery("veste", sizes=("M",), statuses=("Bon état",))

    # Sans taille dans item_box, ou sans item_box du tout : rien à comparer, l'annonce n'est pas perdue
    assert query.matches(annonce_avec("Bon état"))
    assert query.matches(Item.from_api({"id": 2}))


def test_cle_de_canal_change_avec_les_filtres_locaux():
    canal = Channel("Sneakers", SearchQuery("nike"), None)
    filtres = [
        SearchQuery("nike", exclude_words=("lot",)),
        SearchQuery("nike", sizes=("42",)),
        SearchQuery("nike", statuses=("Bon état",)),
    ]

    keys = {canal.key} | {Channel("Sneakers", query, None).key for query in filtres}
    assert len(keys) == 4


def test_cle_de_canal_identique_pour_les_memes_criteres():
    canal = Channel("Sneakers", SearchQuery("nike", size_ids=(784,), price_to=80), None)
    meme_canal = Channel("Sneakers", SearchQuery("nike", size_ids=(784,), price_to=80), "https://webhook")

    # Le webhook ne fait pas partie de la recherche : la clé ne change pas
    assert canal.key == meme_canal.key
    assert canal.key.startswith("Sneakers:")


def test_cle_de_canal_change_avec_les_criteres():
    canal = Channel("Sneakers", SearchQuery("nike", price_to=80), None)
    modifie = Channel("Sneakers", SearchQuery("nike", price_to=50), None)

    assert canal.key != modifie.key


def test_cle_de_canal_stable_d_un_lancement_a_l_autre():
    # Valeur figée : hash() de Python changerait à chaque lancement, pas cette empreinte
    assert Channel("A", SearchQuery("a"), None).key == "A:412c2a44b147"


def annonce_de(seller: str, seller_id: str | None) -> Item:
    return Item.from_api({"id": 1, "user": {"id": seller_id and int(seller_id), "login": seller}})


def test_vendeurs_exclus_par_pseudo_ou_par_identifiant():
    query = SearchQuery("levis", exclude_sellers=("Grossiste.Pro", "33207715"))

    assert not query.matches(annonce_de("grossiste.pro", "1"))  # pseudo, sans tenir compte de la casse
    assert not query.matches(annonce_de("nouveau.pseudo", "33207715"))  # identifiant, même si le pseudo change
    assert query.matches(annonce_de("autre.vendeur", "2"))
    assert query.matches(Item.from_api({"id": 3}))  # vendeur inconnu : rien à comparer, l'annonce est gardée


def test_liste_noire_de_vendeurs_sans_effet_sur_la_cle_du_canal():
    # La compléter ne doit pas relancer le cold start du canal
    canal = Channel("Levis", SearchQuery("levis"), None)

    assert Channel("Levis", SearchQuery("levis", exclude_sellers=("grossiste.pro",)), None).key == canal.key
