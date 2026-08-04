# Backend_API image (FastAPI + uvicorn) - multi-stage build.
# Requirement 7.2: the image builds without errors and is runnable on port 8080.

# --- Stage 1: dependencies (isolated, cacheable virtual environment) ---
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build

# Only the dependency file: the source code does not invalidate this layer.
COPY requirements.txt ./
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

# --- Stage 2: runtime (interpreter + virtual environment + code, no toolchain) ---
FROM python:3.12-slim AS runtime

# Per-Environment configuration (DB secret, COGNITO_*, AWS_REGION) is injected
# at runtime from the ECS task definition: it is not baked into the image.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app

# Unprivileged user to run the server
RUN groupadd --system --gid 1001 appuser \
 && useradd --system --uid 1001 --gid appuser --no-create-home appuser

COPY --from=builder /opt/venv /opt/venv
COPY --chown=appuser:appuser src ./src

USER appuser
EXPOSE 8080

# The ALB routes /api/* to this port; it listens on all interfaces so that the
# ECS target group (awsvpc) can reach the task.
CMD ["uvicorn", "backend_api.main:app", "--host", "0.0.0.0", "--port", "8080"]
