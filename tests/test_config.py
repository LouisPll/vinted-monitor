from pathlib import Path

import pytest

from vinted_monitor.config import ConfigError, Settings, load_config
from vinted_monitor.models import SearchQuery

EXAMPLE_CONFIG = Path(__file__).resolve().parent.parent / "config.example.toml"

MINIMAL_CHANNEL = """
[[channels]]
name = "Test"
search_text = "pull"
webhook_env = "HOOK_TEST"
"""


def write_config(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(content, encoding="utf-8")
    return path


def test_le_fichier_exemple_est_valide():
    config = load_config(EXAMPLE_CONFIG, env={})

    assert config.channels
    assert all(channel.name and channel.query.text for channel in config.channels)


def test_webhooks_lus_depuis_l_environnement(tmp_path):
    path = write_config(tmp_path, '[settings]\nstatus_webhook_env = "STATUT"\n' + MINIMAL_CHANNEL)

    config = load_config(path, env={"HOOK_TEST": "https://hook/test", "STATUT": "https://hook/statut"})

    assert config.channels[0].webhook_url == "https://hook/test"
    assert config.settings.status_webhook == "https://hook/statut"


def test_variable_de_webhook_absente(tmp_path, caplog):
    config = load_config(write_config(tmp_path, MINIMAL_CHANNEL), env={})

    assert config.channels[0].webhook_url is None
    assert "HOOK_TEST" in caplog.text


def test_criteres_de_recherche(tmp_path):
    path = write_config(tmp_path, """
[[channels]]
name = "Test"
search_text = "pull"
size_ids = [207, 208]
status_ids = [6]
price_to = 50
""")

    config = load_config(path, env={})

    assert config.channels[0].query == SearchQuery("pull", size_ids=(207, 208), status_ids=(6,), price_to=50)


def test_parametres_par_defaut(tmp_path):
    config = load_config(write_config(tmp_path, MINIMAL_CHANNEL), env={})

    assert config.settings == Settings()


def test_parametres_surcharges(tmp_path):
    path = write_config(tmp_path, "[settings]\nrun_time_minutes = 10\n" + MINIMAL_CHANNEL)

    settings = load_config(path, env={}).settings

    assert settings.run_time_minutes == 10
    assert settings.delay_between_cycles == Settings().delay_between_cycles


def test_duree_nulle_pour_un_fonctionnement_sans_limite(tmp_path):
    path = write_config(tmp_path, "[settings]\nrun_time_minutes = 0\n" + MINIMAL_CHANNEL)

    assert load_config(path, env={}).settings.run_time_minutes == 0


def test_fichier_absent(tmp_path):
    with pytest.raises(ConfigError, match="config.example.toml"):
        load_config(tmp_path / "absent.toml", env={})


@pytest.mark.parametrize(
    ("content", "message"),
    [
        pytest.param(MINIMAL_CHANNEL + "prix_max = 30\n", "prix_max", id="cle-inconnue-canal"),
        pytest.param("[settings]\nduree = 3\n" + MINIMAL_CHANNEL, "duree", id="cle-inconnue-settings"),
        pytest.param('[[channels]]\nname = "Test"\n', "search_text", id="champ-obligatoire"),
        pytest.param("[settings]\nrun_time_minutes = 3\n", "Aucun canal", id="aucun-canal"),
        pytest.param(MINIMAL_CHANNEL + MINIMAL_CHANNEL, "double", id="nom-en-double"),
        pytest.param("ceci n'est pas du TOML", "TOML", id="syntaxe"),
    ],
)
def test_configuration_invalide(tmp_path, content, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write_config(tmp_path, content), env={})


def channel_with(ligne: str) -> str:
    """Bloc de canal minimal complété d'une ligne."""
    return MINIMAL_CHANNEL + ligne + "\n"


@pytest.mark.parametrize(
    ("content", "message"),
    [
        # Canaux
        pytest.param(channel_with('size_ids = "784"'), "size_ids", id="tailles-en-texte"),
        pytest.param(channel_with('size_ids = [784, "785"]'), "size_ids", id="taille-en-texte-dans-la-liste"),
        pytest.param(channel_with("status_ids = [true]"), "status_ids", id="etat-booleen"),
        pytest.param(channel_with("status_ids = [0]"), "status_ids", id="etat-nul"),
        pytest.param(channel_with('price_to = "50"'), "price_to", id="prix-en-texte"),
        pytest.param(channel_with("price_to = 0"), "price_to", id="prix-nul"),
        pytest.param(channel_with('price_from = "10"'), "price_from", id="prix-minimum-en-texte"),
        pytest.param(channel_with("price_from = 0"), "price_from", id="prix-minimum-nul"),
        pytest.param(channel_with("price_from = 50\nprice_to = 40"), "price_from",
                     id="prix-minimum-au-dessus-du-maximum"),
        pytest.param(channel_with('brand_ids = "53"'), "brand_ids", id="marques-en-texte"),
        pytest.param(channel_with("catalog_ids = [0]"), "catalog_ids", id="categorie-nulle"),
        pytest.param(channel_with('color_ids = ["1"]'), "color_ids", id="couleur-en-texte"),
        pytest.param(channel_with('exclude_words = "lot"'), "exclude_words", id="mots-exclus-hors-liste"),
        pytest.param(channel_with('exclude_words = [""]'), "exclude_words", id="mot-exclu-vide"),
        pytest.param(channel_with("exclude_words = [3]"), "exclude_words", id="mot-exclu-non-texte"),
        pytest.param(channel_with('exclude_sellers = "pseudo"'), "exclude_sellers", id="vendeurs-hors-liste"),
        pytest.param(channel_with("exclude_sellers = [33207715]"), "exclude_sellers", id="identifiant-sans-guillemets"),
        pytest.param(channel_with('sizes = "M"'), "sizes", id="tailles-hors-liste"),
        pytest.param(channel_with("sizes = [42]"), "sizes", id="taille-en-nombre"),
        pytest.param(channel_with('statuses = [""]'), "statuses", id="etat-vide"),
        pytest.param('[[channels]]\nname = 3\nsearch_text = "pull"\n', "name", id="nom-non-texte"),
        pytest.param('[[channels]]\nname = "Test"\nsearch_text = ["pull"]\n', "search_text", id="recherche-en-liste"),
        pytest.param('[[channels]]\nname = "Test"\nsearch_text = "pull"\nwebhook_env = 5\n', "webhook_env",
                     id="webhook-non-texte"),
        pytest.param('[channels]\nname = "Test"\nsearch_text = "pull"\n', r"\[\[channels\]\]", id="table-simple"),
        pytest.param("channels = [1]\n", "canal n°1", id="canal-non-table"),
        # Paramètres généraux
        pytest.param("[settings]\nmax_concurrent_requests = 0\n" + MINIMAL_CHANNEL, "max_concurrent_requests",
                     id="aucune-requete-simultanee"),
        pytest.param('[settings]\nrun_time_minutes = "3"\n' + MINIMAL_CHANNEL, "run_time_minutes", id="duree-en-texte"),
        pytest.param("[settings]\nrun_time_minutes = true\n" + MINIMAL_CHANNEL, "run_time_minutes",
                     id="duree-booleenne"),
        pytest.param("[settings]\nrun_time_minutes = 2.5\n" + MINIMAL_CHANNEL, "run_time_minutes",
                     id="duree-decimale"),
        pytest.param("[settings]\nrun_time_minutes = -1\n" + MINIMAL_CHANNEL, "run_time_minutes",
                     id="duree-negative"),
        pytest.param("[settings]\nretry_delay = -1\n" + MINIMAL_CHANNEL, "retry_delay", id="delai-negatif"),
        pytest.param("[settings]\ndelay_between_cycles = 0\ncycle_jitter = 0\n" + MINIMAL_CHANNEL,
                     "delay_between_cycles", id="pause-nulle"),
        pytest.param("[settings]\ndelay_between_cycles = 10\ncycle_jitter = 12\n" + MINIMAL_CHANNEL, "cycle_jitter",
                     id="variance-superieure-a-la-pause"),
        pytest.param("[settings]\ndelay_between_cycles = inf\n" + MINIMAL_CHANNEL, "delay_between_cycles",
                     id="pause-infinie"),
        pytest.param("[settings]\nseen_file = 3\n" + MINIMAL_CHANNEL, "seen_file", id="fichier-non-texte"),
        pytest.param("[settings]\nstatus_webhook_env = 3\n" + MINIMAL_CHANNEL, "status_webhook_env",
                     id="webhook-statut-non-texte"),
        pytest.param("settings = 3\n" + MINIMAL_CHANNEL, "settings", id="settings-non-table"),
    ],
)
def test_types_et_valeurs_invalides(tmp_path, content, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write_config(tmp_path, content), env={})


def test_nombres_decimaux_acceptes(tmp_path):
    path = write_config(tmp_path, "[settings]\ndelay_between_cycles = 2.5\ncycle_jitter = 0.5\n"
                        + channel_with("price_to = 39.9"))

    config = load_config(path, env={})

    assert config.settings.delay_between_cycles == 2.5
    assert config.channels[0].query.price_to == 39.9


def test_filtres_supplementaires(tmp_path):
    path = write_config(tmp_path, channel_with(
        'price_from = 10\nprice_to = 50\nbrand_ids = [53]\ncatalog_ids = [79, 80]\ncolor_ids = [1]\n'
        'exclude_words = ["lot", "taché"]'
    ))

    query = load_config(path, env={}).channels[0].query

    assert (query.price_from, query.price_to) == (10, 50)
    assert (query.brand_ids, query.catalog_ids, query.color_ids) == ((53,), (79, 80), (1,))
    assert query.exclude_words == ("lot", "taché")


def test_liste_noire_de_vendeurs(tmp_path):
    path = write_config(tmp_path, channel_with('exclude_sellers = ["grossiste.pro", " 33207715 "]'))

    assert load_config(path, env={}).channels[0].query.exclude_sellers == ("grossiste.pro", "33207715")


def test_filtres_de_taille_et_d_etat(tmp_path, caplog):
    path = write_config(tmp_path, channel_with(
        'sizes = ["M", "L"]\nstatuses = ["Neuf avec étiquette", "très bon état"]'
    ))

    query = load_config(path, env={}).channels[0].query

    assert query.sizes == ("M", "L")
    assert query.statuses == ("Neuf avec étiquette", "très bon état")
    assert "État inconnu" not in caplog.text  # majuscules et accents ne comptent pas


def test_etat_inconnu_signale(tmp_path, caplog):
    load_config(write_config(tmp_path, channel_with('statuses = ["Comme neuf"]')), env={})

    assert "État inconnu" in caplog.text
    assert "Comme neuf" in caplog.text


def test_size_ids_et_status_ids_signales_comme_ignores(tmp_path, caplog):
    path = write_config(tmp_path, channel_with("size_ids = [208]\nstatus_ids = [6]"))

    query = load_config(path, env={}).channels[0].query

    # Toujours acceptés, pour ne pas casser les configurations existantes, mais signalés
    assert (query.size_ids, query.status_ids) == ((208,), (6,))
    assert "size_ids, status_ids : ignoré par l'API" in caplog.text
