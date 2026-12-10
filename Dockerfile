# PharosLens production image -- Google Cloud Run ready.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

WORKDIR /app

# curl is used by the Cloud Run health probe below and by operators.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Explicit runtime files only. No tests, no venv, no local secrets.
# No COPY cache/: a fresh clone or zip has no runtime cache, so the image
# build must not depend on it. The folder is created in-image below.
COPY beacon_guard.py lens_verifier.py signal_wire.py agora_council.py \
     ballast_risk.py layered_eval.py quant_charts.py gnani_client.py server.py ./
COPY ui/ ./ui/

RUN mkdir -p /app/cache && useradd -m appuser && chown -R appuser:appuser /app
USER appuser

# Cloud Run injects PORT (default 8080). Bind 0.0.0.0 in the container only.
ENV PORT=8080
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT}/health" || exit 1

CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT:-8080}"]
