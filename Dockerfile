# Cadre photo — image légère, sans dépendance Python externe
FROM python:3.13-alpine

# fuseaux horaires (dates des vidéos, noms des fichiers iCloud)
RUN apk add --no-cache tzdata

WORKDIR /app
COPY server.py icloud.py ./
COPY static ./static

ENV CADRE_DATA_DIR=/data \
    CADRE_PORT=8080 \
    TZ=Europe/Paris \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8

VOLUME /data
EXPOSE 8080

HEALTHCHECK --interval=60s --timeout=5s --start-period=10s \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/' % os.environ.get('CADRE_PORT','8080'), timeout=4)" || exit 1

CMD ["python", "server.py"]
