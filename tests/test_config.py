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
