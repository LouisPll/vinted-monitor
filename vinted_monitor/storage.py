import json
import logging
import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows : pas de verrou de fichier
    fcntl = None

log = logging.getLogger(__name__)


class StoreLockedError(Exception):
    """Une autre instance du bot utilise déjà le même fichier d'historique."""


class SeenStore:
    """Mémorise les IDs d'annonces déjà traitées et les canaux déjà initialisés, avec persistance JSON.

    En lecture seule (essai à blanc), l'historique est lu mais jamais écrit ni verrouillé : les annonces
    traitées pendant la session ne sont retenues qu'en mémoire.
    """

    def __init__(self, path: str, max_size: int = 5000, read_only: bool = False):
        self.path = Path(path)
        self.read_only = read_only
        # Les canaux initialisés (cold start fait) sont dans un fichier voisin, pour ne pas changer
        # le format de l'historique : seen_items.json -> seen_items.channels.json
        self.channels_path = self.path.with_name(f"{self.path.stem}.channels{self.path.suffix}")
        self.max_size = max_size
        # dict utilisé comme ensemble ordonné : on garde l'ordre d'ajout pour purger les plus anciens
        self._ids: dict[str, None] = {}
        self._channels: set[str] = set()
        # Vrai si l'historique existe sans liste de canaux : il vient d'une version antérieure du bot
        self.missing_channels = False
        # Contenu des fichiers lors de la dernière lecture ou écriture : inutile de réécrire le même
        self._saved_ids: list[str] | None = None
        self._saved_channels: list[str] | None = None

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Réserve l'historique pour toute la session, ou lève StoreLockedError s'il est déjà réservé.

        Deux instances lancées en même temps, par un cron qui se chevauche par exemple, écraseraient
        mutuellement leurs fichiers. Le verrou est libéré par le système si le processus meurt.
        """
        # Sans écriture, aucun risque d'écraser une session en cours : un essai peut tourner à côté d'elle
        if fcntl is None or self.read_only:
            yield
            return
        with self.path.with_name(self.path.name + ".lock").open("a") as lock_file:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StoreLockedError(f"{self.path} est déjà utilisé par une autre instance du bot") from None
            try:
                yield
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)

    def load(self) -> None:
        data = self._read(self.path)
        self._ids = dict.fromkeys(str(i) for i in data) if data is not None else {}
        self._saved_ids = list(self._ids) if data is not None else None
        self._channels = set()
        self._saved_channels = None
        self.missing_channels = False

        # Historique vide : tous les canaux repartent en cold start, même si une liste de canaux est restée
        if not self._ids:
            return
        channels = self._read(self.channels_path)
        if channels is None:
            self.missing_channels = True
        else:
            self._channels = {str(c) for c in channels}
            self._saved_channels = sorted(self._channels)

    def save(self) -> None:
        if self.read_only:
            return
        # On ne garde que les entrées vues le plus récemment (voir touch)
        if len(self._ids) > self.max_size:
            self._ids = dict.fromkeys(list(self._ids)[-self.max_size:])

        # Écriture seulement si le contenu a changé : un cycle sans nouveauté ne touche pas au disque
        ids = list(self._ids)
        if ids != self._saved_ids:
            self._write(self.path, ids)
            self._saved_ids = ids
        channels = sorted(self._channels)
        if channels != self._saved_channels:
            self._write(self.channels_path, channels)
            self._saved_channels = channels

    def _read(self, path: Path) -> list | None:
        """Renvoie la liste JSON d'un fichier, ou None s'il est absent, illisible ou au contenu inattendu."""
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            log.warning("Lecture de %s impossible, contenu ignoré : %s", path, e)
            return None
        # Une liste de textes ou de nombres est attendue (bool est un sous-type de int, d'où son exclusion)
        if not isinstance(data, list) or not all(
            isinstance(value, str | int) and not isinstance(value, bool) for value in data
        ):
            log.warning("Contenu inattendu dans %s, une liste d'identifiants était attendue : contenu ignoré", path)
            return None
        return data

    @staticmethod
    def _write(path: Path, data: list) -> None:
        # Écriture atomique : fichier temporaire synchronisé sur le disque, puis remplacement.
        # Sans fsync, une coupure de courant juste après le remplacement peut laisser un fichier vide.
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def add(self, item_id: str, channel: str | None = None) -> None:
        """Marque une annonce comme vue par un canal, ou par tous les canaux si channel est None.

        Une entrée par canal ("Sneakers Nike:123456") : une annonce qui correspond à deux recherches
        est envoyée dans les deux salons. Les entrées sans canal, écrites par les versions antérieures,
        restent valables pour tous les canaux : l'ancien fichier se lit tel quel, sans conversion.
        """
        self._ids[item_id if channel is None else f"{channel}:{item_id}"] = None

    def seen(self, item_id: str, channel: str) -> bool:
        """Vrai si l'annonce a déjà été vue par ce canal, ou par tous les canaux."""
        return f"{channel}:{item_id}" in self._ids or item_id in self._ids

    def touch(self, item_id: str, channel: str) -> None:
        """Remet en fin de file une annonce déjà vue qui est toujours dans les résultats.

        La purge retire les entrées les plus anciennes de la file : sans ce rafraîchissement, une annonce
        qui reste en tête d'une recherche calme finirait purgée, puis renvoyée comme nouvelle.
        Une annonce inconnue n'est pas ajoutée.
        """
        for key in (f"{channel}:{item_id}", item_id):
            if key in self._ids:
                del self._ids[key]
                self._ids[key] = None
                return

    def add_channel(self, key: str) -> None:
        self._channels.add(key)

    def has_channel(self, key: str) -> bool:
        return key in self._channels

    def retain_channels(self, keys: Iterable[str]) -> list[str]:
        """Oublie les canaux initialisés absents de keys, et renvoie ceux qui ont été oubliés, triés.

        Sans cela, la liste ne ferait que grandir : un canal retiré de la config puis remis plus tard
        resterait initialisé et enverrait d'un coup les annonces accumulées entre-temps, voire des annonces
        déjà envoyées si leurs entrées ont été purgées. Oublié, il repasse par le cold start.
        """
        keep = set(keys)
        forgotten = sorted(self._channels - keep)
        self._channels &= keep
        return forgotten

    def __contains__(self, item_id: str) -> bool:
        return item_id in self._ids

    def __len__(self) -> int:
        return len(self._ids)

    @property
    def is_empty(self) -> bool:
        return not self._ids
