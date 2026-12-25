FROM node:24-bookworm-slim AS frontend
WORKDIR /build
COPY apps/web/ .
RUN npm ci --no-fund && npm run build

FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml alembic.ini requirements.lock ./
COPY apps/api/ apps/api/
COPY database/ database/
COPY --from=frontend /build/dist apps/web/dist/
RUN pip install --no-cache-dir -c requirements.lock '.[full]' && useradd -u 10001 -m trader && mkdir var && chown trader var
USER trader
CMD ["sh", "-c", "python -m alembic upgrade head && exec python -m uvicorn aht.api:create_app --factory --host 0.0.0.0 --port 8765 --no-access-log --limit-concurrency 64 --ws-max-size 65536"]
