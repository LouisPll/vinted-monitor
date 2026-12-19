"""Cohérence du Dockerfile avec le projet, vérifiée sans Docker ni réseau."""

import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def instructions(name: str) -> list[str]:
    """Arguments de chaque instruction du Dockerfile portant ce nom, dans l'ordre."""
    return [match.group(1).strip() for match in re.finditer(rf"^{name}\s+(.+)$", DOCKERFILE, re.MULTILINE)]


def copied_sources() -> set[str]:
    """Fichiers et dossiers du dépôt copiés dans l'image : tous les arguments de COPY sauf la destination."""
    return {source for copy in instructions("COPY") for source in copy.split()[:-1]}


def test_image_sur_une_version_de_python_testee_par_la_ci():
    image = re.fullmatch(r"python:(\d+)\.(\d+)-slim", instructions("FROM")[0])
    workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    tested = re.findall(r'"(\d+\.\d+)"', re.search(r"python-version: \[(.+)\]", workflow).group(1))
    minimum = tuple(int(n) for n in re.search(r">=(\d+)\.(\d+)", PROJECT["requires-python"]).groups())

    assert image
    assert f"{image[1]}.{image[2]}" in tested
    assert (int(image[1]), int(image[2])) >= minimum


def test_point_d_entree_declare_et_en_forme_exec():
    # La forme exec (liste JSON) fait du bot le processus qui reçoit SIGTERM : il sauvegarde alors l'historique
    entrypoint = json.loads(instructions("ENTRYPOINT")[-1])

    assert entrypoint[0] in PROJECT["scripts"]


def test_fichiers_copies_suffisants_pour_l_installation():
    # pyproject.toml exige son README et sa licence à l'installation
    needed = {"pyproject.toml", PROJECT["readme"], PROJECT["license"]["file"], "vinted_monitor"}

    assert needed <= copied_sources()


def test_contexte_de_construction_limite_aux_fichiers_copies():
    rules = [line.strip() for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()]
    rules = [rule for rule in rules if rule and not rule.startswith("#")]

    # Tout exclu d'abord, puis seuls les fichiers copiés réintégrés : .env et config.toml restent dehors
    assert rules[0] == "*"
    assert {rule[1:].rstrip("/") for rule in rules if rule.startswith("!")} == copied_sources()


def test_bot_lance_sans_droits_root_dans_le_dossier_de_donnees():
    assert instructions("USER")[-1] not in {"root", "0"}
    assert instructions("WORKDIR")[-1] == "/data"
