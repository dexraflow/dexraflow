# A small generic image. Mount your rules.yaml and a volume for the SQLite file.
#   docker build -t dexraflow .
#   docker run --rm dexraflow demo
#   docker run --rm --env-file .env -v "$PWD/rules.yaml:/data/rules.yaml" -v dexraflow-data:/data dexraflow check
#   docker run -d --restart unless-stopped --env-file .env -v "$PWD/rules.yaml:/data/rules.yaml" -v dexraflow-data:/data dexraflow monitor
# The inbound webhook, for a proxy on the same machine (in the container it listens on every address,
# and -p decides who can reach it):
#   docker run -d --env-file .env -v dexraflow-data:/data -p 127.0.0.1:8010:8010 --entrypoint python dexraflow -m dexraflow.webhook
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DEXRAFLOW_RULES=/data/rules.yaml \
    DEXRAFLOW_DB=/data/dexraflow.db \
    WEBHOOK_HOST=0.0.0.0

WORKDIR /app
COPY pyproject.toml README.md ./
COPY dexraflow ./dexraflow
RUN pip install ".[ai]"

RUN useradd --create-home --uid 10001 dexraflow && mkdir /data && chown dexraflow /data
USER dexraflow
WORKDIR /data

ENTRYPOINT ["dexraflow"]
CMD ["--help"]
