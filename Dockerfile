# Dockerfile
FROM python:3.12-slim AS base
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONPYCACHEPREFIX=/app/.tmp/pycache TMPDIR=/app/.tmp/temp \
    PATH="/app/.venv/bin:$PATH"
COPY --from=ghcr.io/astral-sh/uv:0.12.23 /uv /usr/local/bin/uv
RUN apt-get update && apt-get install -y --no-install-recommends antiword tesseract-ocr tesseract-ocr-rus \
    && rm -rf /var/lib/apt/lists/*
COPY --chown=11001:11001 pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project --no-dev
COPY --chown=11001:11001 app app
COPY --chown=11001:11001 migrations migrations
COPY --chown=11001:11001 alembic.ini .env.example ./
RUN groupadd --gid 11001 procurement \
    && useradd --uid 11001 --gid procurement --no-create-home procurement \
    && chmod -R a+rX /app/app /app/migrations \
    && chmod a+r /app/.env.example /app/alembic.ini /app/pyproject.toml /app/uv.lock \
    && mkdir -p /app/data /app/.tmp/temp /app/.tmp/incoming \
    && chown -R procurement:procurement /app/data /app/.tmp
COPY --chown=11001:11001 docs/ONEC_PRICING.md ./docs/
# Из рабочей папки примеров в образ допускается только исходный реестр категорий.
RUN --mount=type=bind,target=/build \
    if [ -f /build/examples/petrovich_reestr.json ]; then \
        install -D -m 0444 /build/examples/petrovich_reestr.json /app/examples/petrovich_reestr.json; \
    fi
ARG PPC_BUILD_SHA=unversioned
RUN printf '%s\n' "$PPC_BUILD_SHA" > /app/BUILD_SHA
USER procurement
CMD ["python", "-m", "app.main"]
