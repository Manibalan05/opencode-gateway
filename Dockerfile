FROM python:3.12-slim-bookworm

ARG OPENCODE_VERSION=2.4.3

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl tar bash passwd \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 app \
 && mkdir -p /home/app/.local/share/opencode \
 && chown -R app:app /home/app/.local
ENV HOME=/home/app
USER app
WORKDIR /home/app

# OpenCode 2 installer (the v1 installer refuses 2.x).
RUN curl -fsSL https://opencode.ai/v2/install \
      | bash -s -- --version "${OPENCODE_VERSION}" --no-modify-path
ENV PATH="/home/app/.opencode/bin:${PATH}"

WORKDIR /app
COPY --chown=app:app gateway.py docker-entrypoint.sh /app/
RUN chmod +x /app/docker-entrypoint.sh

ENV GATEWAY_HOST=0.0.0.0 \
    GATEWAY_PORT=8765 \
    OPENCODE_PORT=49380

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=4)"

ENTRYPOINT ["/app/docker-entrypoint.sh"]
