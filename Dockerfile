# Image du bot. Construction : docker build -t vinted-monitor .
# Lancement : voir la section « Avec Docker » du README.
FROM python:3.13-slim

# Seuls les fichiers nécessaires à l'installation entrent dans l'image : ni .env, ni config.toml, ni historique.
# Le .dockerignore les tient aussi hors du contexte de construction.
COPY pyproject.toml README.md LICENSE /tmp/build/
COPY vinted_monitor /tmp/build/vinted_monitor
RUN pip install --no-cache-dir /tmp/build && rm -rf /tmp/build

# Utilisateur sans privilèges. Le dossier de travail /data reçoit config.toml et l'historique : monté depuis
# l'hôte, il survit au conteneur.
RUN useradd --uid 1000 --no-create-home bot && mkdir /data && chown bot /data
USER bot
WORKDIR /data

# Forme exec : le bot reçoit lui-même le SIGTERM de docker stop, sauvegarde l'historique et annonce son arrêt.
# Sous la forme shell, /bin/sh le recevrait à sa place, et docker tuerait le bot sans sauvegarde.
ENTRYPOINT ["vinted-monitor"]
