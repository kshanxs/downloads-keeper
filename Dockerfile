# syntax=docker/dockerfile:1
# Downloads Keeper: keeps an Umbrel Downloads folder sorted for Radarr, Sonarr and Jellyfin.
# Built by .github/workflows/release.yml and published as ghcr.io/kshanxs/downloads-keeper (and on
# Docker Hub when the repository has Docker Hub secrets). Standard library only: nothing to install.
FROM python:3.13.18-alpine@sha256:b47659d21a60135f52f162f9a9234784dcef99bdbaf6cd57c8486bfd0eddb29d

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data \
    DOWNLOADS=/downloads \
    PORT=9097

WORKDIR /app
COPY keeper.py web.py cli.py recyclarr.yml VERSION ./
RUN chmod 755 cli.py && ln -s /app/cli.py /usr/local/bin/keeper  # `keeper status` inside the container

USER 1000:1000
EXPOSE 9097
CMD ["python", "/app/keeper.py"]
