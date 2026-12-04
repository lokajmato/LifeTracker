FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN groupadd --gid 1000 appuser && useradd --uid 1000 --gid 1000 --home /app --shell /usr/sbin/nologin appuser \
    && mkdir -p /data /app/secrets \
    && chown -R appuser:appuser /data /app/secrets

# Cache third-party dependencies separately from application source changes.
COPY pyproject.toml GEMINI.md ./
RUN mkdir -p app && touch app/__init__.py && pip install --no-cache-dir ".[gdrive]"

COPY app ./app
COPY scripts ./scripts
RUN pip install --no-cache-dir --no-deps .

USER appuser

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
