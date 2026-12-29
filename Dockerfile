FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY alembic.ini ./
COPY migrations migrations
COPY setup setup
COPY src src
RUN uv sync --locked --no-dev --no-editable
USER nobody
# Cloud Run sets PORT and records each request itself, so uvicorn's access log is off.
CMD ["sh", "-c", "exec uvicorn --factory horizon.app:create_app --host 0.0.0.0 --port ${PORT:-8080} --no-access-log"]
