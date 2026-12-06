import json

from vinted_monitor.storage import SeenStore


def test_sauvegarde_puis_rechargement(tmp_path):
    path = tmp_path / "seen.json"
    store = SeenStore(str(path))
    store.add("1")
    store.add("2")
    store.save()

    reloaded = SeenStore(str(path))
    reloaded.load()

    assert len(reloaded) == 2
    assert "1" in reloaded and "2" in reloaded
    assert "3" not in reloaded


def test_purge_garde_les_plus_recents(tmp_path):
    path = tmp_path / "seen.json"
    store = SeenStore(str(path), max_size=3)
    for item_id in ["1", "2", "3", "4", "5"]:
        store.add(item_id)
    store.save()

    assert json.loads(path.read_text(encoding="utf-8")) == ["3", "4", "5"]
    assert "1" not in store


def test_ecriture_atomique_sans_fichier_temporaire(tmp_path):
    store = SeenStore(str(tmp_path / "seen.json"))
    store.add("1")
    store.save()

    assert [p.name for p in tmp_path.iterdir()] == ["seen.json"]


def test_fichier_absent_donne_un_store_vide(tmp_path):
    store = SeenStore(str(tmp_path / "absent.json"))
    store.load()

    assert store.is_empty


def test_fichier_corrompu_ignore_sans_crash(tmp_path):
    path = tmp_path / "seen.json"
    path.write_text("{pas du json", encoding="utf-8")

    store = SeenStore(str(path))
    store.load()

    assert store.is_empty


def test_ids_numeriques_convertis_en_texte(tmp_path):
    path = tmp_path / "seen.json"
    path.write_text("[1, 2]", encoding="utf-8")

    store = SeenStore(str(path))
    store.load()

    assert "1" in store and "2" in store
