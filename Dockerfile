FROM ghcr.io/astral-sh/uv:0.13.10 AS uv
FROM python:3.12-slim-bookworm AS python
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1

FROM python AS builder
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock LICENSE README.md ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable --no-cache \
    && .venv/bin/aegis-train --output /app/artifacts

FROM python AS runtime
RUN groupadd --gid 10001 aegis && useradd --no-create-home --uid 10001 --gid aegis \
    --shell /usr/sbin/nologin aegis
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/artifacts/model.json /app/artifacts/model.json
ENV PATH="/app/.venv/bin:$PATH" AEGIS_DB=/data/aegis.sqlite3
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=4s --start-period=30s --retries=4 \
    CMD ["python","-c","import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=3).close()"]
CMD ["uvicorn","aegis_fraud.api:app","--host","0.0.0.0","--port","8000","--workers","1","--no-access-log","--no-proxy-headers"]
