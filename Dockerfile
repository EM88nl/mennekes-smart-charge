FROM node:22-alpine AS web
WORKDIR /src/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY backend/app ./app
COPY --from=web /src/backend/static ./static
ENV DATA_DIR=/data PORT=3001 PYTHONUNBUFFERED=1
CMD ["sh", "-c", "exec .venv/bin/uvicorn app.main:make_app --factory --host 0.0.0.0 --port ${PORT}"]
