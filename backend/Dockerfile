# Tru8 API - Production Dockerfile (CPU-only PyTorch)
# Single-stage build to reduce peak memory usage on Railway

# Base pinned to its multi-arch index digest (P0.6, 2026-12-02): OS patches now
# arrive as weekly Dependabot docker PRs (tested in CI) instead of silently.
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

WORKDIR /app

# Install system dependencies (build + runtime)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    libpq-dev \
    curl \
    build-essential \
    libcairo2 \
    libcairo2-dev \
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    libgdk-pixbuf-2.0-0 \
    pkg-config \
    python3-dev \
    && rm -rf /var/lib/apt/lists/*

# CPU-only PyTorch FIRST (prevents sentence-transformers pulling 2.5GB CUDA).
# torchvision is gone (B3): nothing imports it.
RUN pip install --no-cache-dir \
    torch==2.5.1+cpu \
    --index-url https://download.pytorch.org/whl/cpu

# setuptools is a runtime dependency of torch on Python 3.12. 84.2.1 replaces
# the base image's 78.1.0 (CVE-2025-47273) and vendors fixed jaraco.context
# 6.1.0 and wheel 0.46.3 (B3; trivy, P0.5). The weekly audit reads this pin.
RUN pip install --no-cache-dir setuptools==84.2.1

# Install Python dependencies
# constraints.txt holds every transitive version; see its header.
COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt

# Remove build-only dependencies to shrink image
RUN apt-get update && apt-get remove -y \
    build-essential \
    libcairo2-dev \
    libpq-dev \
    pkg-config \
    python3-dev \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

# Bake the embedding model into the image (B3). Its own layer, before the
# code, so code changes reuse it. Outside /app so no volume mounted over
# /app/models can hide it; root-owned, read-only to the app user. A download
# failure fails the build (the previous deploy stays live).
ENV HF_HOME=/opt/tru8-models/hf \
    SENTENCE_TRANSFORMERS_HOME=/opt/tru8-models/st
COPY app/__init__.py /app/app/__init__.py
COPY app/core/__init__.py app/core/ml_models.py /app/app/core/
COPY scripts/download_models.py /app/scripts/download_models.py
RUN python scripts/download_models.py \
    && rm -rf "$HF_HOME/xet" \
    && chmod -R a+rX /opt/tru8-models \
    && du -sh /opt/tru8-models/*

# From here on nothing may reach the hub; prove the baked copy loads offline.
ENV HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1
RUN python -c "import sys; sys.path.insert(0, '/app'); \
from app.core.ml_models import EMBEDDING_MODEL as M, EMBEDDING_MODEL_REVISION as R; \
from sentence_transformers import SentenceTransformer; \
v = SentenceTransformer(M, revision=R).encode(['offline check'], normalize_embeddings=True); \
assert v.shape == (1, 384), v.shape; print('Baked model loads offline:', M, R[:8])"

# Copy application code (entrypoint.sh and scripts/ included)
COPY . .

# Remove unnecessary files and fix Windows line endings
RUN rm -rf tests/ docs/ *.md .pytest_cache/ __pycache__/ .coverage htmlcov/ \
    && sed -i 's/\r$//' entrypoint.sh \
    && chmod +x entrypoint.sh

# Non-root user
RUN groupadd -r tru8 && useradd -r -g tru8 tru8 && \
    chown -R tru8:tru8 /app
USER tru8

# Environment defaults (override in deployment)
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ENVIRONMENT=production \
    DEBUG=false \
    PORT=8000

EXPOSE ${PORT}

HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=5 \
    CMD curl -f http://localhost:${PORT:-8000}/api/v1/health/ || exit 1

ENTRYPOINT ["./entrypoint.sh"]
