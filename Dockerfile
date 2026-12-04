FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN groupadd --system appuser && useradd --system --gid appuser --home /app appuser \
    && mkdir -p /data /app/secrets \
    && chown -R appuser:appuser /data /app/secrets

COPY pyproject.toml GEMINI.md ./
COPY app ./app
COPY scripts ./scripts

RUN pip install --no-cache-dir .

USER appuser

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
