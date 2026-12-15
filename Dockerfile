# One image for api, worker and migrations; the command differs per service.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app

# Dev images also get pytest/ruff/mypy (docker compose sets INSTALL_DEV=true).
ARG INSTALL_DEV=false

# Dependencies first, for layer caching.
COPY pyproject.toml uv.lock README.md ./
RUN if [ "$INSTALL_DEV" = "true" ]; then uv sync --frozen --no-install-project; \
    else uv sync --frozen --no-install-project --no-dev; fi

COPY . .
RUN if [ "$INSTALL_DEV" = "true" ]; then uv sync --frozen; \
    else uv sync --frozen --no-dev; fi

RUN useradd --create-home --uid 1000 atlas \
    && mkdir -p /data/uploads \
    && chown -R atlas /data
USER atlas

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
