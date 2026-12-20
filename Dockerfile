FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OPENAPI_SPEC_PATH=/app/docs/api/openapi.yaml

WORKDIR /app

COPY docs/p3/requirements.txt /app/docs/p3/requirements.txt
RUN python -m pip install --no-cache-dir -r /app/docs/p3/requirements.txt

COPY Dockerfile docker-compose.yml .env.example .gitignore /app/
COPY docs/api/openapi.yaml /app/docs/api/openapi.yaml
COPY docs/p3 /app/docs/p3

WORKDIR /app/docs/p3

EXPOSE 8000

CMD ["sh", "-c", "python -m notifications.storage.postgres_migrations && exec uvicorn notifications.api.app:app --host 0.0.0.0 --port 8000"]
