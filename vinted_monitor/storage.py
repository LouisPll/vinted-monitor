import json
import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)


class SeenStore:
    """Mémorise les IDs d'annonces déjà traitées, avec persistance JSON."""

    def __init__(self, path: str, max_size: int = 5000):
        self.path = Path(path)
        self.max_size = max_size
        # dict utilisé comme ensemble ordonné : on garde l'ordre d'ajout pour purger les plus anciens
        self._ids: dict[str, None] = {}

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._ids = dict.fromkeys(str(i) for i in data)
        except (OSError, ValueError) as e:
            log.warning("Lecture de %s impossible, historique ignoré : %s", self.path, e)
            self._ids = {}

    def save(self) -> None:
        # On ne garde que les IDs les plus récents
        if len(self._ids) > self.max_size:
            self._ids = dict.fromkeys(list(self._ids)[-self.max_size:])

        # Écriture atomique : fichier temporaire puis remplacement
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(list(self._ids), indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def add(self, item_id: str) -> None:
        self._ids[item_id] = None

    def __contains__(self, item_id: str) -> bool:
        return item_id in self._ids

    def __len__(self) -> int:
        return len(self._ids)

    @property
    def is_empty(self) -> bool:
        return not self._ids
