# MiniMe backend — FastAPI app (api/server.py)
#
# python:3.12-slim — NOT 3.11. pyproject.toml's ruff target-version="py311"
# is only the linter's syntax target, not the actual runtime floor.
# requirements.txt pins numpy==2.5.1, which requires Python >=3.12 (confirmed
# against PyPI); building on 3.11 fails at `pip install` with no matching
# distribution found. If you deliberately need 3.11 for another reason,
# pin numpy back to a 2.x release that still supports it (e.g. 2.4.6)
# instead of bumping the base image — but 3.12 is the simpler fix here.
FROM python:3.12-slim

# libpq5 — psycopg2-binary's wheel is self-contained, but a couple of
# distros still need the shared lib present at runtime; cheap to include.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libpq5 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy requirements first so Docker's layer cache skips the (long) pip
# install step on rebuilds where only application code changed.
COPY backend/requirements.txt backend/requirements-laya.txt backend/requirements-torch-cpu.txt ./
# CPU-only torch FIRST, from PyTorch's own index. `pip install torch` from PyPI on
# Linux drags in the CUDA stack (nvidia-cudnn-*, nvidia-nccl-*, triton: several GB)
# that this service never uses. With the CPU wheel already installed, laya's
# `torch>=...` requirement below is satisfied and pip does not replace it.
RUN pip install --no-cache-dir -r requirements-torch-cpu.txt
# requirements-laya.txt = the Laya guards + the local embedding backend (see its
# header). One resolve for both files, so laya's transitive deps (transformers,
# safetensors, ...) are solved against the pins in requirements.txt.
RUN pip install --no-cache-dir -r requirements.txt -r requirements-laya.txt

# PV-04 -- bake the local embedding model into the image (anonymous download:
# no HuggingFace key needed). Pinned to a commit, not `main`. Keep
# EMBEDDING_REVISION equal to utils/embedding.py's default. EMBEDDING_OFFLINE=1
# makes only utils/embedding.py read this copy without network access (a global
# HF_HUB_OFFLINE=1 would also cut off the laya guard's own huggingface_hub use).
# Runs before `USER app`; the chown below hands /opt/hf to the app user.
ARG EMBEDDING_REVISION=c9745ed1d9f207416be6d2e6f8de32d1f16199bf
ENV HF_HOME=/opt/hf
RUN python -c "import os; from huggingface_hub import snapshot_download; snapshot_download('sentence-transformers/all-MiniLM-L6-v2', revision=os.environ['EMBEDDING_REVISION'], allow_patterns=['config.json', 'tokenizer.json', 'tokenizer_config.json', 'vocab.txt', 'special_tokens_map.json', 'model.safetensors'])"
ENV EMBEDDING_OFFLINE=1 \
    EMBEDDING_REVISION=${EMBEDDING_REVISION}

COPY backend/ .

# S04b -- protocol/ is the wire contract between the device client (m2c/) and
# the server: protocol/validate.py plus the schemas in protocol/v1/*.json.
# codeagent/ws.py validates every device message with it, and
# codeagent.ws.load_protocol() looks for it at <backend>/protocol, which in
# this image is /app/protocol (WORKDIR /app holds the contents of backend/).
# Without this line the image has no protocol/ and the device socket fails
# closed (answers `internal`, closes 1011) on every connection. The build
# context is the repo root (docker-compose.yml: context: .), so protocol/ is
# reachable here, and .dockerignore does not exclude it. Copied AFTER
# `COPY backend/ .` (nothing under backend/ may shadow it) and BEFORE the
# chown below, so the non-root `app` user owns it like everything else.
# docker-compose.dev.yml mounts ./protocol at the same path for the same reason.
COPY protocol/ /app/protocol/

# data/exports is where NOTES_EXPORTS_DIR (api/server.py) writes generated
# reports/decks/scripts — needs to exist and be writable in the container,
# not just on your local disk.
#
# apps/ is where the code agents write generated projects (APPS_ROOT in
# agents/file_manager.py). It is created here, before the chown below,
# because docker-compose.yml mounts a named volume on /app/data and
# /app/apps: Docker seeds a new named volume from the image directory,
# *including its ownership*. If apps/ didn't exist in the image, Docker
# would create the mount point root-owned and the non-root `app` user
# couldn't write to it.
RUN mkdir -p data/exports apps

# Run as a non-root user (Semgrep dockerfile.security.missing-user) —
# python:3.12-slim has no unprivileged user baked in like node:*-slim
# does, so create one explicitly and hand it ownership of /app (it
# needs to write into data/exports at runtime, not just read code).
RUN groupadd --system app && useradd --system --gid app --no-create-home app \
    && chown -R app:app /app /opt/hf
USER app

EXPOSE 8000

# Matches how you've been running it locally: uvicorn api.server:app --port 8000.
# No --reload in production — that's a dev-only flag. For local container
# development with live reload, use docker-compose.dev.yml, which overrides
# this CMD (see the comments there for why its --reload-dir list is
# deliberate).
CMD ["uvicorn", "api.server:app", "--host", "0.0.0.0", "--port", "8000"]
