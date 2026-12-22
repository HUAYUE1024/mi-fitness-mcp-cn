# syntax=docker/dockerfile:1

FROM python:3.12-slim-bookworm AS builder

WORKDIR /build
COPY pyproject.toml ./

# Create a pip-free runtime venv and cache third-party dependencies separately from src/.
RUN --mount=type=cache,target=/root/.cache/pip \
    python -m venv --without-pip /opt/venv \
    && python -m pip install --upgrade pip build "hatchling>=1.27.0" \
    && python -c "import tomllib, pathlib; p = tomllib.loads(pathlib.Path('pyproject.toml').read_text('utf-8'))['project']; print('\n'.join(p['dependencies'] + p['optional-dependencies']['api']))" > /tmp/requirements.txt \
    && python -m pip --python /opt/venv/bin/python install -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt

COPY README.md LICENSE hatch_build.py ./
ARG MI_FITNESS_BUILD_COMMIT
COPY src ./src

RUN python -m build --wheel --no-isolation --outdir /wheels \
    && python -m pip --python /opt/venv/bin/python install --no-deps --no-cache-dir /wheels/*.whl \
    && /opt/venv/bin/python -m compileall -q /opt/venv \
    && rm -rf /wheels

FROM python:3.12-slim-bookworm

LABEL org.opencontainers.image.title="mi-fitness-mcp" \
      org.opencontainers.image.description="Local-first Mi Fitness MCP server, REST API & web dashboard" \
      org.opencontainers.image.source="https://github.com/HUAYUE1024/mi-fitness-mcp-cn" \
      org.opencontainers.image.licenses="MIT"

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    XDG_CONFIG_HOME=/data \
    XDG_DATA_HOME=/data \
    XDG_STATE_HOME=/data \
    XDG_CACHE_HOME=/tmp/.cache

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 app \
    && mkdir -p /data \
    && chmod 0700 /data \
    && chown app:app /data

COPY --from=builder /opt/venv /opt/venv

USER app
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8321

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -S -c "import http.client, sys; c = http.client.HTTPConnection('127.0.0.1', 8321, timeout=3); c.request('GET', '/healthz'); r = c.getresponse(); sys.exit(0 if r.status == 200 else 1)"

CMD ["mi-fitness-mcp", "dashboard", "--host", "0.0.0.0", "--port", "8321", "--no-browser"]
