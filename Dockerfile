FROM python:3.12-slim AS builder

WORKDIR /build
COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN pip install --no-cache-dir --upgrade pip build \
    && python -m build --wheel --outdir /wheels

FROM python:3.12-slim

LABEL org.opencontainers.image.title="mi-fitness-mcp" \
      org.opencontainers.image.description="Local-first Mi Fitness MCP server, REST API & web dashboard" \
      org.opencontainers.image.source="https://github.com/HUAYUE1024/mi-fitness-mcp-cn" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    XDG_CONFIG_HOME=/data \
    XDG_DATA_HOME=/data \
    XDG_STATE_HOME=/data

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 app \
    && mkdir -p /data \
    && chown app:app /data

COPY --from=builder /wheels/*.whl /tmp/wheels/
RUN pip install --no-cache-dir "/tmp/wheels/$(ls /tmp/wheels)[all]" \
    && rm -rf /tmp/wheels

USER app
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8321

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:8321/healthz', timeout=3)" || exit 1

CMD ["mi-fitness-mcp", "dashboard", "--host", "0.0.0.0", "--port", "8321", "--no-browser"]
