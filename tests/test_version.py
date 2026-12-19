import tomllib
from importlib import metadata
from pathlib import Path

import pytest

import vinted_monitor

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def test_version_ecrite_une_seule_fois():
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))

    # Aucune version en dur dans pyproject.toml : elle est lue dans le paquet à l'installation
    assert "version" not in project["project"]
    assert "version" in project["project"]["dynamic"]
    assert project["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "vinted_monitor.__version__"}


def test_version_installee_identique_a_celle_du_paquet():
    try:
        installed = metadata.version("vinted-monitor")
    except metadata.PackageNotFoundError:
        pytest.skip("paquet non installé : pip install -e .")
    # Une installation faite avant une montée de version garde l'ancienne : il suffit de réinstaller
    assert installed == vinted_monitor.__version__, "version installée périmée : relancer pip install -e ."
