import json
import os
import sys

import pytest

from vinted_monitor.storage import SeenStore, StoreLockedError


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

    assert sorted(p.name for p in tmp_path.iterdir()) == ["seen.channels.json", "seen.json"]


def test_canaux_initialises_sauvegardes_puis_recharges(tmp_path):
    path = tmp_path / "seen.json"
    store = SeenStore(str(path))
    store.add("1")
    store.add_channel("A:abc")
    store.save()

    reloaded = SeenStore(str(path))
    reloaded.load()

    assert reloaded.has_channel("A:abc")
    assert not reloaded.has_channel("B:def")
    assert not reloaded.missing_channels


def test_canaux_absents_oublies_puis_sauvegardes(tmp_path):
    path = tmp_path / "seen.json"
    store = SeenStore(str(path))
    store.add("1")
    for key in ("A:abc", "B:def", "C:ghi"):
        store.add_channel(key)

    forgotten = store.retain_channels(["A:abc", "Z:nouveau"])
    store.save()
    reloaded = SeenStore(str(path))
    reloaded.load()

    assert forgotten == ["B:def", "C:ghi"]
    assert reloaded.has_channel("A:abc")
    # Un canal oublié n'est plus initialisé, et garder un canal inconnu ne l'initialise pas
    assert not any(reloaded.has_channel(key) for key in ("B:def", "C:ghi", "Z:nouveau"))


def test_historique_d_une_version_anterieure_sans_fichier_de_canaux(tmp_path):
    path = tmp_path / "seen.json"
    path.write_text('["1", "2"]', encoding="utf-8")

    store = SeenStore(str(path))
    store.load()

    assert store.missing_channels


def test_historique_vide_relance_le_cold_start_de_tous_les_canaux(tmp_path):
    # seen_items.json supprimé à la main, mais la liste des canaux est restée
    (tmp_path / "seen.channels.json").write_text('["A:abc"]', encoding="utf-8")

    store = SeenStore(str(tmp_path / "seen.json"))
    store.load()

    assert not store.has_channel("A:abc")
    assert not store.missing_channels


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


def test_annonce_vue_par_un_canal_reste_nouvelle_pour_un_autre(tmp_path):
    store = SeenStore(str(tmp_path / "seen.json"))
    store.add("1", "A")

    assert store.seen("1", "A")
    assert not store.seen("1", "B")


def test_vues_par_canal_sauvegardees_puis_rechargees(tmp_path):
    path = tmp_path / "seen.json"
    store = SeenStore(str(path))
    store.add("1", "A")
    store.save()

    reloaded = SeenStore(str(path))
    reloaded.load()

    assert reloaded.seen("1", "A")
    assert not reloaded.seen("1", "B")


def test_historique_sans_canal_vaut_pour_tous_les_canaux(tmp_path):
    # Fichier écrit par une version antérieure : une liste d'IDs, sans canal
    path = tmp_path / "seen.json"
    path.write_text('["1"]', encoding="utf-8")

    store = SeenStore(str(path))
    store.load()

    assert store.seen("1", "A") and store.seen("1", "B")


def test_annonce_revue_n_est_pas_purgee(tmp_path):
    store = SeenStore(str(tmp_path / "seen.json"), max_size=3)
    for item_id in ["1", "2", "3"]:
        store.add(item_id, "A")

    store.touch("1", "A")  # toujours dans les résultats : remise en fin de file
    store.add("4", "A")
    store.save()

    assert store.seen("1", "A")
    assert not store.seen("2", "A")  # la plus ancienne non revue est purgée


def test_annonce_d_un_ancien_historique_revue_n_est_pas_purgee(tmp_path):
    path = tmp_path / "seen.json"
    path.write_text('["1", "2", "3"]', encoding="utf-8")
    store = SeenStore(str(path), max_size=3)
    store.load()

    store.touch("1", "A")
    store.add("4", "A")
    store.save()

    assert store.seen("1", "A")
    assert not store.seen("2", "A")


def test_rafraichir_une_annonce_inconnue_ne_l_ajoute_pas(tmp_path):
    store = SeenStore(str(tmp_path / "seen.json"))

    store.touch("1", "A")

    assert not store.seen("1", "A")
    assert store.is_empty


@pytest.mark.parametrize("contenu", ["5", '{"123": null}', '"abc"', "[1, [2]]"])
def test_historique_au_contenu_inattendu_ignore_sans_crash(tmp_path, contenu):
    (tmp_path / "seen.json").write_text(contenu, encoding="utf-8")
    store = SeenStore(str(tmp_path / "seen.json"))

    store.load()

    assert store.is_empty


def test_liste_de_canaux_au_contenu_inattendu_ignoree(tmp_path):
    (tmp_path / "seen.json").write_text('["1"]', encoding="utf-8")
    (tmp_path / "seen.channels.json").write_text("5", encoding="utf-8")
    store = SeenStore(str(tmp_path / "seen.json"))

    store.load()

    # Traitée comme absente, à la manière d'un historique d'une version antérieure
    assert store.missing_channels
    assert store.seen("1", "A")


def test_ecriture_synchronisee_sur_le_disque_avant_le_remplacement(tmp_path, monkeypatch):
    calls = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        calls.append("fsync")
        real_fsync(fd)

    def replace(src, dst):
        calls.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    store = SeenStore(str(tmp_path / "seen.json"))
    store.add("1")

    store.save()

    # Un fichier par écriture : l'historique, puis la liste des canaux
    assert calls == ["fsync", "replace", "fsync", "replace"]


def test_sauvegarde_sans_changement_n_ecrit_rien(tmp_path, monkeypatch):
    store = SeenStore(str(tmp_path / "seen.json"))
    store.add("1")
    store.add("2")
    store.add_channel("A:x")
    store.save()
    writes = []
    monkeypatch.setattr(store, "_write", lambda path, data: writes.append(path.name))

    store.touch("1", "A")
    store.touch("2", "A")  # même ordre qu'avant : rien n'a changé
    store.save()
    assert writes == []

    store.add("3", "A")
    store.save()
    assert writes == ["seen.json"]


def test_historique_recharge_sans_changement_n_est_pas_reecrit(tmp_path, monkeypatch):
    first = SeenStore(str(tmp_path / "seen.json"))
    first.add("1")
    first.add_channel("A:x")
    first.save()
    store = SeenStore(str(tmp_path / "seen.json"))
    store.load()
    writes = []
    monkeypatch.setattr(store, "_write", lambda path, data: writes.append(path.name))

    store.save()

    assert writes == []


@pytest.mark.skipif(sys.platform == "win32", reason="pas de verrou de fichier sous Windows")
def test_deuxieme_instance_refusee_tant_que_la_premiere_tourne(tmp_path):
    path = str(tmp_path / "seen.json")

    with SeenStore(path).lock():
        with pytest.raises(StoreLockedError):
            with SeenStore(path).lock():
                pass

    # Verrou libéré en fin de session : une nouvelle instance peut démarrer
    with SeenStore(path).lock():
        pass


def test_historique_en_lecture_seule_jamais_ecrit(tmp_path):
    path = tmp_path / "seen.json"
    store = SeenStore(str(path))
    store.add("1", "A")
    store.add_channel("A:cle")
    store.save()
    contenu = path.read_text(encoding="utf-8")

    essai = SeenStore(str(path), read_only=True)
    essai.load()
    essai.add("2", "A")
    essai.add_channel("B:cle")
    essai.save()

    # Lu comme l'historique réel, mais modifié seulement en mémoire
    assert essai.seen("1", "A") and essai.seen("2", "A")
    assert path.read_text(encoding="utf-8") == contenu
    assert not SeenStore(str(path), read_only=True).has_channel("B:cle")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["seen.channels.json", "seen.json"]


@pytest.mark.skipif(sys.platform == "win32", reason="pas de verrou de fichier sous Windows")
def test_historique_en_lecture_seule_utilisable_pendant_une_session(tmp_path):
    path = str(tmp_path / "seen.json")

    with SeenStore(path).lock():
        with SeenStore(path, read_only=True).lock():
            pass
