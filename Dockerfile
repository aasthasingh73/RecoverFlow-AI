FROM ghcr.io/astral-sh/uv:0.13.13 AS uv
FROM python:3.11-slim
COPY --from=uv /uv /usr/local/bin/uv
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 UV_COMPILE_BYTECODE=1 \
    PATH="/opt/recoverflow/.venv/bin:$PATH"
WORKDIR /opt/recoverflow
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY README.md ./
COPY app ./app
RUN uv sync --locked --no-dev --no-editable
RUN useradd --create-home --uid 10001 recoverflow && \
    mkdir -p .cache && chown -R recoverflow:recoverflow .cache
USER recoverflow
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
