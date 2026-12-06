# Vinted Monitor

[![Tests](https://github.com/LouisPll/vinted-monitor/actions/workflows/tests.yml/badge.svg)](https://github.com/LouisPll/vinted-monitor/actions/workflows/tests.yml)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![Licence](https://img.shields.io/badge/licence-MIT-green)

Bot asynchrone qui surveille le catalogue Vinted en continu et publie dans des salons Discord les nouvelles annonces correspondant à des recherches précises, quelques secondes après leur mise en ligne.

<!-- Ajouter une capture d'une notification Discord :
![Aperçu d'une notification Discord](docs/apercu.png)
-->

---

## Fonctionnalités

* **Plusieurs recherches en parallèle :** chaque canal (texte, tailles, état, prix maximum) est relié à son propre salon Discord.
* **Configuration sans toucher au code :** les recherches sont décrites dans un fichier TOML et les secrets restent dans `.env`.
* **Notifications détaillées :** chaque message Discord affiche la photo, le prix, la taille, l'état, l'heure de publication et un lien direct vers l'annonce.
* **Aucun doublon :** les annonces déjà envoyées sont mémorisées d'un lancement à l'autre.
* **Robustesse :** le bot renouvelle la session quand elle expire, respecte les limites de débit de Discord et s'arrête proprement après des erreurs répétées.
* **Code testé :** une cinquantaine de tests automatisés tournent à chaque push via GitHub Actions.

---

## Architecture

```mermaid
flowchart LR
    CFG["config.toml + .env"] --> MAIN["__main__.py"]
    MAIN --> MON["Monitor<br/>boucle asynchrone"]
    MON -->|"requêtes concurrentes<br/>limitées par sémaphore"| VC["VintedClient"]
    VC -->|HTTP/2| API[("API Vinted")]
    MON -->|déduplication| STORE["SeenStore<br/>seen_items.json"]
    MON -->|interface Notifier| DN["DiscordNotifier"]
    DN -->|webhooks| DISCORD[("Discord")]
```

À chaque cycle :

1. Le `Monitor` interroge tous les canaux en parallèle, sans dépasser un nombre maximal de requêtes simultanées.
2. Les annonces déjà vues sont écartées grâce au `SeenStore`.
3. Les nouvelles annonces sont envoyées au `Notifier`, de la plus ancienne à la plus récente.
4. Le bot marque une pause de durée aléatoire, puis recommence jusqu'à la fin de la session.

```text
├── vinted_monitor/
│   ├── __main__.py        # Point d'entrée : lecture de la config, assemblage, lancement
│   ├── config.py          # Chargement et validation du fichier TOML
│   ├── models.py          # Dataclasses Item, SearchQuery et Channel
│   ├── monitor.py         # Monitor : cycles, concurrence, cold start, gestion des erreurs
│   ├── vinted.py          # VintedClient : client HTTP/2 en session invitée
│   ├── storage.py         # SeenStore : déduplication persistante
│   └── notifiers/
│       ├── base.py        # Interface Notifier
│       └── discord.py     # Implémentation Discord (webhooks)
├── tests/                 # Tests unitaires (pytest), sans aucun accès réseau
├── config.example.toml    # Exemple de configuration à copier
├── .env.example           # Exemple de variables d'environnement
└── pyproject.toml         # Dépendances et configuration des outils
```

---

## Installation

Prérequis : Python 3.11 ou plus récent.

```bash
git clone https://github.com/LouisPll/vinted-monitor.git
cd vinted-monitor
python3 -m venv venv
source venv/bin/activate
pip install -e ".[dev]"     # ".[dev]" ajoute pytest et ruff ; "." suffit pour utiliser le bot
```

## Configuration

**1. Copier les deux fichiers d'exemple.** Ils sont ignorés par git, donc vos recherches et vos webhooks restent privés.

```bash
cp config.example.toml config.toml
cp .env.example .env
```

**2. Renseigner les webhooks dans `.env`.** Pour en créer un : Discord > Paramètres du salon > Intégrations > Webhooks.

```bash
WEBHOOK_STATUT=https://discord.com/api/webhooks/...
WEBHOOK_SNEAKERS=https://discord.com/api/webhooks/...
```

**3. Décrire les recherches dans `config.toml`.** Il faut un bloc `[[channels]]` par recherche.

```toml
[[channels]]
name = "Sneakers Nike"
search_text = "nike air max"
size_ids = [784, 785, 786]       # pointures
status_ids = [6, 1, 2]           # neuf avec ou sans étiquette, très bon état
price_to = 80                    # prix maximum en euros
webhook_env = "WEBHOOK_SNEAKERS" # variable de .env contenant l'URL du webhook
```

> **Astuce :** pour trouver les identifiants de taille ou d'état, appliquez les filtres voulus sur vinted.fr, puis lisez les paramètres `size_ids[]` et `status_ids[]` dans l'URL.

La section `[settings]`, optionnelle, règle :

* la durée d'une session ;
* les délais entre deux cycles ;
* le nombre de requêtes simultanées.

Toutes les options sont décrites dans [config.example.toml](config.example.toml).

## Lancement

```bash
python -m vinted_monitor                        # utilise config.toml
python -m vinted_monitor --config autre.toml    # autre fichier de configuration
```

Le bot tourne pendant `run_time_minutes`, puis s'arrête proprement. Au tout premier lancement, il n'envoie que les `cold_start_limit` annonces les plus récentes de chaque canal, pour ne pas inonder Discord.

---

## Choix techniques

| Problème | Solution |
|---|---|
| Surveiller de nombreuses recherches rapidement | `asyncio` et `httpx` en HTTP/2 : toutes les recherches partent en parallèle sur une même connexion. |
| Garder un volume de requêtes modéré | Un `asyncio.Semaphore` plafonne les requêtes simultanées. Les cycles sont séparés par une pause de durée aléatoire. |
| Premier lancement | *Cold start* : seules les N annonces les plus récentes par canal sont envoyées. |
| Doublons entre deux lancements | `SeenStore` garde les IDs déjà vus dans un dictionnaire ordonné, limité aux 5 000 plus récents. Le fichier est écrit de façon atomique (fichier temporaire puis `os.replace`), donc l'historique ne peut pas être corrompu. |
| Session expirée (401/403) | Les cookies sont renouvelés sous `asyncio.Lock`, pour qu'un seul canal s'en charge, puis la requête est réessayée. Si le refus persiste, le bot s'arrête proprement. |
| Limite de débit Discord (429) | Le bot attend le délai `retry_after` indiqué par Discord, puis réessaie. |
| Erreurs réseau | Un canal en erreur ne bloque pas les autres. Le bot s'arrête après N cycles d'affilée en échec. |
| Ajouter une plateforme (Telegram, e-mail…) | Le `Monitor` dépend d'une interface `Notifier` (`typing.Protocol`) et non de Discord. Il suffit d'écrire une nouvelle classe. |
| Protection des secrets | Les URLs des webhooks sont lues depuis `.env`. Le fichier de configuration ne contient que le nom des variables. |
| Tests sans dépendance externe | Le réseau est simulé avec `httpx.MockTransport`, donc les tests n'appellent jamais Vinted ni Discord. |

---

## Tests

```bash
pytest -v        # tests unitaires
ruff check .     # analyse statique du code
```

Les tests couvrent :

* le parsing des annonces, avec plusieurs formats de réponse de l'API ;
* la validation de la configuration ;
* le client Vinted : renouvellement de session, blocage persistant, erreurs serveur ;
* l'envoi Discord : contenu des messages, limite de débit ;
* la logique du `Monitor` : cold start, déduplication, ordre d'envoi, gestion des erreurs.

Ils tournent automatiquement sur Python 3.11 et 3.13 à chaque push, via GitHub Actions.

---

## Pistes d'amélioration

* **Filtrer les annonces par vision par ordinateur :** analyser les photos avec un modèle comme CLIP (classification *zero-shot*) pour écarter les annonces hors sujet ou signaler des contrefaçons probables avant l'envoi.
* **Historique des prix :** stocker les annonces dans SQLite pour analyser les prix par marque et repérer automatiquement les bonnes affaires.
* **Déploiement :** empaqueter le bot dans un conteneur Docker et planifier les sessions avec cron.
* **Nouvelles notifications :** écrire un `TelegramNotifier` en implémentant l'interface `Notifier`.

---

## Avertissement

Ce projet personnel a un but éducatif et n'a aucun lien avec Vinted. Il n'utilise que les données publiques du catalogue, en session invitée et avec un volume de requêtes volontairement faible. Si vous l'utilisez, respectez les conditions d'utilisation de Vinted.

## Licence

Distribué sous licence MIT : voir [LICENSE](LICENSE).
