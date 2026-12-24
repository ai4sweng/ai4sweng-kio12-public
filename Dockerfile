# KIO12 v3 for KIO1: Ollama + FastAPI service in one image. No model weights in the image:
# the GGUF is mounted read-only at /models at run time (docker/compose.yml).
#
# Base: the Ollama release the v3 models were tested with.
FROM ollama/ollama:0.40.21 AS runtime

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /opt/venv
COPY requirements.txt /app/requirements.txt
RUN /opt/venv/bin/pip install --no-cache-dir -r /app/requirements.txt

COPY kio12/ /app/kio12/
COPY docker/entrypoint.sh /app/docker/entrypoint.sh
COPY docker/ollama-model/ /app/docker/ollama-model/
RUN useradd --uid 10012 --create-home kio12 \
 && mkdir -p /ollama/models /state \
 && chown -R kio12:kio12 /ollama /state /app

WORKDIR /app
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 OTEL_SDK_DISABLED=true \
    OLLAMA_HOST=127.0.0.1:11444 \
    OLLAMA_MODELS=/ollama/models \
    OLLAMA_NUM_PARALLEL=1 \
    OLLAMA_MAX_LOADED_MODELS=1 \
    OLLAMA_KEEP_ALIVE=-1 \
    OLLAMA_NOPRUNE=1 \
    KIO12_OLLAMA_URL=http://127.0.0.1:11444 \
    KIO12_TOKENIZER_DIR=/tokenizer \
    KIO12_STATE_DB=/state/kio12_tasks.sqlite3
# OLLAMA_NUM_PARALLEL=1 / OLLAMA_MAX_LOADED_MODELS=1: as in our evaluation (single slot =
# per-item reproducibility). KEEP_ALIVE=-1: the model stays loaded (no cold start inside a task).
USER kio12
EXPOSE 8000 8001
# Start period covers the one-time sha256 check of the GGUF (7-13 GB) and `ollama create`.
HEALTHCHECK --interval=15s --timeout=5s --start-period=900s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)" || exit 1
ENTRYPOINT ["/app/docker/entrypoint.sh"]

# Test image: runtime + pytest + tests (mock backend, no GPU).
FROM runtime AS test
USER root
COPY requirements-dev.txt /app/requirements-dev.txt
RUN /opt/venv/bin/pip install --no-cache-dir -r /app/requirements-dev.txt
COPY tests/ /app/tests/
RUN chown -R kio12:kio12 /app
USER kio12
ENTRYPOINT []
CMD ["python", "-m", "pytest", "-q", "tests"]

# Handover image for the KIO1 team: runtime + Google's Gemma 4 tokenizer/chat template (Apache-2.0, see
# NOTICE) baked in, so the only run-time mount is the GGUF. Build: make build-handover (needs `make tokenizer`).
FROM runtime AS handover
USER root
COPY assets/tokenizer/ /opt/kio12-tokenizer/
COPY docker/tokenizer-NOTICE.txt /opt/kio12-tokenizer/NOTICE.txt
RUN chmod -R a+rX /opt/kio12-tokenizer && cd /opt/kio12-tokenizer && sha256sum -c --quiet SHA256SUMS
ENV KIO12_TOKENIZER_DIR=/opt/kio12-tokenizer
USER kio12
