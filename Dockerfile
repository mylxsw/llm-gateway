# syntax=docker/dockerfile:1

FROM --platform=$BUILDPLATFORM node:current-bookworm-slim AS frontend-builder
WORKDIR /build/frontend

COPY frontend/package.json frontend/package-lock.json* ./
RUN npm ci

COPY frontend/ ./
ENV NEXT_PUBLIC_API_BASE_URL=
RUN npm run build


FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/backend \
    TIKTOKEN_CACHE_DIR=/app/tiktoken-cache \
    FRONTEND_DIST_DIR=/app/static \
    DATABASE_URL=sqlite+aiosqlite:////data/llm_gateway.db

WORKDIR /app

COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir --prefer-binary -r /app/backend/requirements.txt
RUN python -c "import tiktoken; [tiktoken.get_encoding(name) for name in ('cl100k_base', 'p50k_base')]"

COPY llm_api_converter /app/llm_api_converter
RUN pip install --no-cache-dir /app/llm_api_converter

COPY backend/app /app/backend/app
COPY backend/squirrel_commercial /app/backend/squirrel_commercial

COPY --from=frontend-builder /build/frontend/out /app/static

RUN useradd -m -u 10001 appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /app /data

USER appuser

WORKDIR /app/backend

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
