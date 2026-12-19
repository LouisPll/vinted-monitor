# Vinted Monitor

[![Tests](https://github.com/LouisPll/vinted-monitor/actions/workflows/tests.yml/badge.svg)](https://github.com/LouisPll/vinted-monitor/actions/workflows/tests.yml)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![Licence](https://img.shields.io/badge/licence-MIT-green)

Bot Python asynchrone qui surveille le catalogue Vinted et publie dans Discord les nouvelles annonces correspondant à vos recherches, quelques secondes après leur mise en ligne.

![Deux annonces envoyées par le bot dans un salon Discord](docs/apercu.png)

## En bref

* **Ce qu'il fait :** il interroge plusieurs recherches Vinted en parallèle, écarte les annonces déjà vues et envoie les nouvelles dans un salon Discord par recherche.
* **Technologies :** Python 3.11+, `asyncio`, `httpx` en HTTP/2, webhooks Discord, configuration TOML, Docker.
* **Qualité :** plus de 270 tests automatisés sans accès réseau, analyse statique avec `ruff`, intégration continue GitHub Actions sur Python 3.11 et 3.13.
* **Conception :** composants découplés par des interfaces (`typing.Protocol`), réseau injectable pour les tests, arrêt propre, codes de sortie exploitables par un superviseur.

**Sommaire :** [Fonctionnalités](#fonctionnalités) · [Architecture](#architecture) · [Choix techniques](#choix-techniques) · [Démarrage rapide](#démarrage-rapide) · [Utilisation](#utilisation) · [Tests](#tests) · [Limites connues](#limites-connues) · [Pistes d'amélioration](#pistes-damélioration)

---

## Fonctionnalités

* **Plusieurs recherches en parallèle :** chaque recherche a ses critères (texte, prix, tailles, état, mots et vendeurs exclus) et son propre salon Discord.
* **Notifications détaillées :** photo, prix, marque, taille, état, heure de repérage et lien direct vers l'annonce, jusqu'à 10 annonces par message.
* **Aucun doublon :** les annonces déjà envoyées sont mémorisées d'un lancement à l'autre.
* **Configuration sans toucher au code :** les recherches sont décrites dans un fichier TOML, et les secrets restent dans `.env`.
* **Essai à blanc :** `--dry-run` affiche ce qui serait envoyé, sans rien publier.
* **Robustesse :** le bot renouvelle sa session quand elle expire, respecte les limites de débit de Vinted et de Discord, retente les envois si Discord est en panne et s'arrête proprement sur Ctrl+C ou SIGTERM.
* **Déploiement :** image Docker, fonctionnement en service sans limite de durée, logs réglables et codes de sortie pour cron ou un superviseur.

---

## Architecture

```mermaid
flowchart LR
    CFG["config.toml + .env"] --> MAIN["__main__.py"]
    MAIN --> MON["Monitor<br/>boucle asynchrone"]
    MON -->|"interface CatalogClient<br/>requêtes limitées par sémaphore"| VC["VintedClient"]
    VC -->|HTTP/2| API[("API Vinted")]
    MON -->|déduplication| STORE["SeenStore<br/>seen_items.json"]
    MON -->|interface Notifier| DN["DiscordNotifier"]
    DN -->|webhooks| DISCORD[("Discord")]
```

À chaque cycle :

1. Le `Monitor` interroge toutes les recherches en parallèle, sans dépasser un nombre maximal de requêtes simultanées.
2. Les annonces déjà vues sont écartées grâce au `SeenStore`, et les filtres de la recherche sont appliqués.
3. Les nouvelles annonces sont envoyées au `Notifier`, de la plus ancienne à la plus récente.
4. Le bot marque une pause de durée aléatoire, puis recommence jusqu'à la fin de la session.

```text
├── vinted_monitor/
│   ├── __main__.py        # Point d'entrée : lecture de la config, assemblage, lancement
│   ├── config.py          # Chargement et validation du fichier TOML
│   ├── models.py          # Dataclasses Item, SearchQuery et Channel
│   ├── monitor.py         # Monitor : cycles, concurrence, cold start, gestion des erreurs
│   ├── vinted.py          # Interface CatalogClient et VintedClient, client HTTP/2 en session invitée
│   ├── storage.py         # SeenStore : déduplication persistante
│   └── notifiers/
│       ├── base.py        # Interfaces Notifier et BatchNotifier
│       ├── discord.py     # Implémentation Discord (webhooks)
│       └── log.py         # Essai à blanc (--dry-run) : annonces écrites dans les logs
├── tests/                 # Tests unitaires (pytest), sans aucun accès réseau
├── config.example.toml    # Exemple de configuration à copier
├── .env.example           # Exemple de variables d'environnement
├── Dockerfile             # Image du bot (voir « Avec Docker »)
└── pyproject.toml         # Dépendances et configuration des outils
```

---

## Choix techniques

| Problème | Solution |
|---|---|
| Surveiller de nombreuses recherches rapidement | `asyncio` et `httpx` en HTTP/2 : les recherches partent en parallèle sur une même connexion. |
| Rester discret envers Vinted | Un `asyncio.Semaphore` plafonne les requêtes simultanées, et les cycles sont séparés par une pause de durée aléatoire. Après un 429, la pause suit l'en-tête `Retry-After` et double à chaque cycle limité, jusqu'à 10 minutes. |
| Ne jamais envoyer deux fois une annonce | `SeenStore` mémorise, pour chaque recherche, les annonces déjà vues. Une annonce à envoyer n'est marquée vue qu'après son envoi : si Discord est en panne, elle repart à un cycle suivant. |
| Ne pas corrompre l'historique | Écriture atomique : fichier temporaire, `fsync`, puis `os.replace`. Un verrou de fichier empêche deux sessions d'utiliser le même historique. |
| Ne pas inonder Discord au premier passage | *Cold start* : une recherche nouvelle ou modifiée n'envoie que ses N annonces les plus récentes. |
| Absorber un afflux d'annonces | Si la première page de 20 annonces est entièrement nouvelle, la suivante est chargée. Les annonces partent par messages de 10 au plus. |
| Session Vinted expirée (401/403) | Les cookies sont renouvelés une seule fois, même si plusieurs recherches sont refusées ensemble, grâce à un `asyncio.Lock` et à un compteur de génération. Si le refus persiste, le bot s'arrête. |
| Pannes et limites de débit de Discord | Un 429 court est attendu sur place. Sinon le webhook est mis en pause, avec un délai qui double jusqu'à 5 minutes, et ses annonces sont retentées ensuite. Il en va de même pour un webhook supprimé ou mal recopié. |
| Changement de l'API de Vinted | Une annonce illisible est ignorée sans faire échouer la recherche. Si plus aucune annonce n'est lisible, le bot s'arrête avec un code de sortie dédié. |
| Arrêt et supervision | Ctrl+C et SIGTERM sauvegardent l'historique et annoncent l'arrêt dans Discord. Chaque motif d'arrêt a son code de sortie. |
| Ajouter une plateforme (Telegram, e-mail…) | Le `Monitor` dépend des interfaces `Notifier` et `CatalogClient` (`typing.Protocol`), pas de Discord ni de Vinted : il suffit d'écrire une classe. |
| Protéger les secrets | Les URLs des webhooks viennent de `.env`. Elles n'apparaissent ni dans la configuration, ni dans les logs, ni dans l'image Docker. |
| Tester sans réseau | Le réseau est simulé avec `httpx.MockTransport` : les tests n'appellent jamais Vinted ni Discord. |

---

## Démarrage rapide

Prérequis : Python 3.11 ou plus récent.

```bash
git clone https://github.com/LouisPll/vinted-monitor.git
cd vinted-monitor
python3 -m venv venv
source venv/bin/activate
pip install -e ".[dev]"     # ".[dev]" ajoute pytest et ruff ; "." suffit pour utiliser le bot
```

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

`WEBHOOK_STATUT` désigne le salon qui reçoit les messages de démarrage et d'arrêt du bot. Les autres variables portent le nom de votre choix : une par recherche.

**3. Décrire les recherches dans `config.toml`.** Il faut un bloc `[[channels]]` par recherche.

```toml
[[channels]]
name = "Sneakers Nike"
search_text = "nike air max"
price_to = 80                         # prix maximum en euros
sizes = ["42", "43"]                  # pointures acceptées
statuses = ["Neuf avec étiquette", "Très bon état"]
exclude_words = ["lot", "enfant"]     # mots qui écartent une annonce
webhook_env = "WEBHOOK_SNEAKERS"      # variable de .env contenant l'URL du webhook
```

**4. Faire un essai, puis lancer.**

```bash
python -m vinted_monitor --once --dry-run    # essai : un cycle, rien n'est envoyé
python -m vinted_monitor                     # session réelle
```

L'essai affiche les annonces qui seraient envoyées. Exemple de sortie, raccourci et avec des annonces fictives :

```text
12:00:01 [INFO] Essai à blanc : annonces affichées ici, rien n'est envoyé sur Discord ni enregistré dans l'historique
12:00:02 [INFO] [Sneakers Nike] Envoi des 5 annonces récentes (cold start)
12:00:02 [INFO] [Sneakers Nike] Nike Air Max 90 blanches | 45.00 EUR | Nike | 42 | Très bon état | https://www.vinted.fr/items/...
12:00:02 [INFO] [Sneakers Nike] Air Max 1 édition limitée | 70.00 EUR | Nike | 43 | Neuf avec étiquette | https://www.vinted.fr/items/...
[...]
12:00:02 [INFO] Cycle unique terminé
12:00:02 [INFO] Bilan : cycle unique terminé, 5 annonce(s) envoyée(s) en 1 cycle(s)
12:00:02 [INFO] Bot hors ligne
```

---

## Utilisation

### Filtres d'une recherche

| Clé de `[[channels]]` | Rôle |
|---|---|
| `name`, `search_text` | Nom de la recherche et texte recherché sur Vinted. Obligatoires. |
| `price_from`, `price_to` | Prix minimum et maximum, en euros. |
| `sizes` | Tailles acceptées, écrites comme Vinted les affiche : `"M"`, `"42"`, `"EU 36"`. |
| `statuses` | États acceptés : « Neuf avec étiquette », « Neuf sans étiquette », « Très bon état », « Bon état », « Satisfaisant ». |
| `exclude_words` | Mots qui écartent une annonce s'ils sont dans son titre, cherchés comme mots entiers. |
| `exclude_sellers` | Vendeurs écartés, par pseudo ou par identifiant : le nombre au début de l'adresse de leur profil, comme `vinted.fr/member/33207715-pseudo`. |
| `webhook_env` | Variable de `.env` qui contient l'URL du webhook du salon. |

Le bot vérifie lui-même ces filtres sur chaque annonce reçue. Les majuscules ne comptent pas, ni les accents pour les tailles et les états. Une annonce sans taille ou sans état lisible est gardée. L'identifiant d'un vendeur reste valable s'il change de pseudo.

> **Filtres sans effet :** `size_ids` et `status_ids` sont encore acceptés, mais l'API actuelle de Vinted les ignore (constaté le 19/12/2026). Le bot le signale au démarrage : utilisez `sizes` et `statuses` à leur place. `brand_ids`, `catalog_ids` et `color_ids` (marque, catégorie, couleur) n'ont pas été vérifiés et peuvent être ignorés de la même façon.

La section `[settings]`, optionnelle, règle la durée d'une session, les délais entre deux cycles et le nombre de requêtes simultanées. Toutes les options sont décrites dans [config.example.toml](config.example.toml).

<details>
<summary><strong>Combien de recherches peut-on surveiller ?</strong></summary>

Le code ne fixe pas de limite. Ce qui compte, c'est le nombre de requêtes envoyées à Vinted : à chaque cycle, le bot fait une requête par recherche, 3 au plus en même temps, puis attend `delay_between_cycles` secondes. Plus il y a de recherches, plus le rythme augmente, et avec lui le risque d'être ralenti ou bloqué.

Jusqu'à 6 recherches, la pause par défaut de 10 s convient. Au-delà, comptez environ **3 s de pause par recherche**, pour garder à peu près le rythme d'une configuration à 3 recherches :

| Recherches | Pause par défaut (10 s) | Pause conseillée | Avec la pause conseillée |
|---|---|---|---|
| 3 | ~17 requêtes/min, chaque recherche revue toutes les ~11 s | 10 s | identique |
| 6 | ~33 requêtes/min, toutes les ~11 s | 10 s | identique |
| 10 | ~50 requêtes/min, toutes les ~12 s | 30 s | ~19 requêtes/min, toutes les ~32 s |
| 15 | ~72 requêtes/min, toutes les ~13 s | 45 s | ~19 requêtes/min, toutes les ~48 s |
| 20 | ~89 requêtes/min, toutes les ~14 s | 60 s | ~19 requêtes/min, toutes les ~1 min |

Ce sont des ordres de grandeur, pas des garanties :

* **Hypothèses.** Le calcul suppose environ 0,5 s par requête. Une page supplémentaire est parfois chargée lors d'un afflux d'annonces, et les envois vers Discord allongent aussi le cycle.
* **Seuil inconnu.** Vinted ne publie pas de limite. Si le bot journalise « Vinted demande de ralentir », ou s'arrête avec le code 3 ou 5, augmentez la pause ou réduisez le nombre de recherches.
* **Réactivité.** Une pause plus longue espace les passages sur chaque recherche. Au-delà d'une quinzaine, mieux vaut regrouper les recherches proches.
* **Discord.** Gardez un webhook par recherche. Des recherches qui partagent un webhook partagent aussi sa limite de débit.

</details>

### Options de la ligne de commande

| Option | Effet |
|---|---|
| `-c`, `--config FICHIER` | Utilise un autre fichier de configuration que `config.toml`. |
| `--once` | S'arrête après le premier cycle réussi. Un cycle en échec est retenté, jusqu'à `max_consecutive_errors` fois. |
| `--dry-run` | Essai à blanc : les annonces s'affichent dans les logs, rien n'est envoyé sur Discord et l'historique n'est pas modifié. Un essai peut tourner pendant une vraie session. |
| `-v`, `--verbose` | Ajoute, pour chaque recherche et chaque cycle, le nombre d'annonces reçues et de nouvelles. |
| `-q`, `--quiet` | Limite la console aux avertissements et aux erreurs, par exemple sous cron. |
| `--log-file FICHIER` | Écrit aussi tous les logs, datés, dans un fichier, même avec `--quiet`. Au-delà de 5 Mo, le fichier est renommé et un nouveau commence ; trois anciens fichiers sont gardés. |

`--verbose` et `--quiet` ne se combinent pas. Chaque fichier de configuration doit avoir son propre historique, réglé par `seen_file` dans `[settings]` : deux configurations qui partagent le même fichier se renvoient l'une l'autre au premier passage.

### Déroulement d'une session

* **Durée.** Le bot tourne pendant `run_time_minutes`, puis s'arrête proprement. Avec `run_time_minutes = 0`, il tourne sans limite, comme un service, jusqu'à Ctrl+C, SIGTERM ou trop d'erreurs d'affilée.
* **Premier passage.** Une recherche nouvelle, ou dont les critères ont changé, n'envoie que ses `cold_start_limit` annonces les plus récentes, pour ne pas inonder Discord. Compléter la liste `exclude_sellers` ne compte pas comme un changement.
* **Salon de statut.** Il reçoit un message au démarrage, puis un message de fin avec le motif de l'arrêt et le bilan de la session, par exemple « 🔴 Bot arrêté : durée écoulée. 12 annonces envoyées en 18 cycles. ». Une fin sur erreur commence par ⚠️, y compris quand la session Vinted ne peut pas s'ouvrir. Son webhook est lu dans la variable `WEBHOOK_STATUT`, ou dans celle que nomme `status_webhook_env`.

### Codes de sortie

Un cron ou un superviseur peut s'en servir pour alerter ou différer la session suivante.

| Code | Signification |
|---|---|
| 0 | Fin normale : durée écoulée, cycle unique terminé (`--once`) ou Ctrl+C |
| 1 | Configuration invalide, session Vinted impossible à ouvrir, ou fichier d'historique inaccessible |
| 2 | Options de la ligne de commande invalides, ou fichier de log impossible à ouvrir |
| 3 | Blocage anti-bot : accès refusé par Vinted |
| 4 | Trop de cycles en échec d'affilée |
| 5 | Trop de cycles en échec, Vinted demandant de ralentir (429) |
| 6 | Une autre session utilise déjà le même historique, par exemple un cron qui se chevauche |
| 7 | Plus aucune annonce au format attendu : l'API de Vinted a sans doute changé, relancer ne sert à rien |
| 143 | Arrêt par SIGTERM (`docker stop`, systemd, `kill`), après sauvegarde de l'historique et message d'arrêt |

### Avec Docker

L'image ne contient ni `.env`, ni `config.toml`, ni historique. `config.toml` est placé dans un dossier monté sur `/data`, où le bot écrit aussi son historique. Les webhooks sont passés par `--env-file`.

```bash
docker build -t vinted-monitor .
mkdir -p data && cp config.toml data/

# Essai : un cycle, rien n'est envoyé
docker run --rm --env-file .env --user "$(id -u):$(id -g)" -v "$PWD/data:/data" vinted-monitor --once --dry-run

# Service, avec run_time_minutes = 0 dans data/config.toml
docker run -d --name vinted-monitor --restart on-failure:3 --env-file .env \
  --user "$(id -u):$(id -g)" -v "$PWD/data:/data" vinted-monitor --quiet --log-file bot.log
```

* Les options du bot se placent après le nom de l'image.
* `--user` fait écrire l'historique avec vos droits, dans le dossier `data`.
* `--env-file` lit les valeurs telles quelles : dans `.env`, elles s'écrivent sans guillemets, comme dans `.env.example`.
* `docker stop` envoie SIGTERM : le bot sauvegarde son historique, envoie le message d'arrêt et s'arrête avec le code 143.
* `--restart on-failure:3` relance le bot au plus trois fois après un arrêt sur erreur. Docker n'attend qu'une minute au plus entre deux relances, même après un blocage anti-bot : surveillez les logs avec `docker logs vinted-monitor`.
* Pour reprendre l'historique d'une installation existante, copiez aussi `seen_items.json` et `seen_items.channels.json` dans `data`.

---

## Tests

```bash
pytest -v        # tests unitaires
ruff check .     # analyse statique du code
```

Les tests tournent automatiquement sur Python 3.11 et 3.13 à chaque push, via GitHub Actions. Aucun n'accède au réseau. Ils couvrent :

* la lecture des annonces, avec plusieurs formats de réponse de l'API ;
* les filtres appliqués par le bot : tailles, états, mots et vendeurs exclus, bornes de prix ;
* la validation de la configuration ;
* le client Vinted : renouvellement de session, blocage persistant, erreurs serveur, format inattendu ;
* l'envoi Discord : contenu des messages, regroupement par 10, limite de débit, webhook en panne ou supprimé ;
* la logique du `Monitor` : cold start, déduplication, ordre d'envoi, gestion des erreurs, motifs d'arrêt ;
* l'historique des annonces vues : sauvegarde atomique, purge, fichier invalide, verrou contre deux sessions simultanées ;
* le lancement : codes de sortie, arrêt par SIGTERM, réglage des logs, cycle unique et essai à blanc ;
* la cohérence du projet : interfaces respectées par chaque implémentation, version écrite à un seul endroit, Dockerfile aligné sur la CI et sans secrets.

---

## Limites connues

* **API non officielle.** Le bot lit l'API utilisée par le site de Vinted, qui peut changer sans préavis. Il détecte un changement complet de format, pas un champ qui disparaît.
* **Pas de date de publication.** Vinted ne la fournit plus : les messages affichent l'heure à laquelle le bot a repéré l'annonce.
* **Afflux.** Le bot charge au plus 40 annonces par recherche entre deux passages. Au-delà, les plus anciennes ne sont pas envoyées, et un avertissement le signale dans les logs.
* **Windows.** Le verrou sur l'historique et l'arrêt propre sur SIGTERM n'y existent pas.

---

## Pistes d'amélioration

* **Filtrer les annonces par vision par ordinateur :** analyser les photos avec un modèle comme CLIP (classification *zero-shot*) pour écarter les annonces hors sujet ou signaler des contrefaçons probables avant l'envoi.
* **Historique des prix :** stocker les annonces dans SQLite pour analyser les prix par marque et repérer automatiquement les bonnes affaires.
* **Qualité :** ajouter une vérification de types (mypy) et une mesure de couverture à l'intégration continue.
* **Déploiement :** construire l'image Docker dans la CI et la publier sur un registre, par exemple GitHub Container Registry.
* **Nouvelles notifications :** écrire un `TelegramNotifier` en implémentant l'interface `Notifier`.

---

## Avertissement

Ce projet personnel a un but éducatif et n'a aucun lien avec Vinted. Il n'utilise que les données publiques du catalogue, en session invitée et avec un volume de requêtes volontairement faible. Si vous l'utilisez, respectez les conditions d'utilisation de Vinted.

## Licence

Distribué sous licence MIT : voir [LICENSE](LICENSE).
