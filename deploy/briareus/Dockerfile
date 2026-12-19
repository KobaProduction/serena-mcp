# The private KobaProduction Serena runtime owns multiple independent stdio
# processes. The public MCP/OAuth interface remains the Briareus Rust Hand.
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim@sha256:531f855bda2c73cd6ef67d56b733b357cea384185b3022bd09f05e002cd144ca
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_LINK_MODE=copy UV_HTTP_TIMEOUT=60 UV_HTTP_RETRIES=5
WORKDIR /opt/serena
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates curl netcat-openbsd \
    && rm -rf /var/lib/apt/lists/*
COPY ops/serena/system-packages.txt /tmp/service-packages.txt
RUN apt-get update && xargs -r apt-get install -y --no-install-recommends < /tmp/service-packages.txt \
    && rm -rf /var/lib/apt/lists/* /tmp/service-packages.txt
RUN groupadd --gid 1000 briareus && useradd --uid 1000 --gid 1000 --home-dir /home/briareus --create-home briareus
COPY deploy/briareus/package/ /opt/serena/
COPY src/ /opt/serena/src/
COPY ops/serena/ /opt/serena/ops/serena/
# Resolve PEP 517 build dependencies only from an explicitly hash-verified
# wheel bundle; the application and all runtime dependencies use the frozen lock.
RUN python ops/serena/fetch_build_wheels.py ops/serena/upstream-build-wheels.txt /tmp/serena-build-wheels \
    && uv sync --frozen --no-dev --no-index --find-links /tmp/serena-build-wheels \
    && rm -rf /tmp/serena-build-wheels
RUN mkdir -p /workspace /var/lib/briareus/serena && chown 1000:1000 /var/lib/briareus/serena \
    && ! command -v cargo && ! command -v rustc
ENV HOME=/home/briareus PATH="/opt/serena/.venv/bin:${PATH}" SERENA_DOCKER=1
USER 1000:1000
ENTRYPOINT ["/opt/serena/.venv/bin/python", "-m", "serena.managed_engine"]
