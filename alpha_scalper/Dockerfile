# Pinned Debian Bookworm Python 3.12 image — never use floating `latest` tag (Section 4)
FROM python:3.12.8-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=UTC \
    PYTHONPATH=/app \
    TRADING_ENABLED=false \
    SIGNING_ENABLED=false

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        tzdata \
    && ln -snf /usr/share/zoneinfo/UTC /etc/localtime \
    && echo "UTC" > /etc/timezone \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 alphascalper \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin alphascalper

WORKDIR /app

COPY pyproject.toml README.md ./
COPY __init__.py main.py ./
COPY config ./config
COPY storage ./storage
COPY data ./data
COPY research ./research
COPY infrastructure ./infrastructure
COPY scripts ./scripts

RUN pip install --no-cache-dir --upgrade pip==24.3.1 \
    && pip install --no-cache-dir . \
    && mkdir -p /app/data_store/spool /app/data_store/exports /app/data_store/research /app/logs \
    && chown -R alphascalper:alphascalper /app

USER alphascalper

HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD ["python", "scripts/check_connections.py", "--healthcheck-only"]

CMD ["python", "main.py", "collect"]
