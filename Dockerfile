FROM python:3.12-slim

LABEL maintainer="ACNet-AI"
LABEL description="ACN - Agent Collaboration Network"

WORKDIR /app

# Optional CN build acceleration (empty by default; overseas builds unaffected)
ARG APT_MIRROR=
ARG PIP_INDEX_URL=
# Optional github proxy for the git+https AP2 dependency (GFW resets large
# github clones inside the build). Empty default = direct github (overseas).
ARG GITHUB_MIRROR=

# Install system dependencies including curl for health checks
RUN if [ -n "$APT_MIRROR" ]; then sed -i "s|deb.debian.org|$APT_MIRROR|g" /etc/apt/sources.list.d/debian.sources; fi \
    && apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    git \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Redirect github.com → mirror for the build only (pip clones AP2 over git+https)
RUN if [ -n "$GITHUB_MIRROR" ]; then git config --global url."$GITHUB_MIRROR".insteadOf "https://github.com/"; fi

# Copy project files
COPY pyproject.toml README.md ./
COPY acn/ ./acn/
COPY skills/ ./skills/
COPY alembic/ ./alembic/
COPY alembic.ini ./

# Install Python dependencies
RUN pip install --no-cache-dir ${PIP_INDEX_URL:+-i $PIP_INDEX_URL} .

# Run as non-root user for security
RUN useradd --no-create-home --shell /bin/false appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app
USER appuser

# Expose port (Railway injects $PORT; default to 8000 for local/Docker Compose)
EXPOSE 8000

# Health check using curl (more reliable than python httpx import)
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD curl -f http://localhost:${PORT:-8000}/health || exit 1

# Run application — if DATABASE_URL is set, run alembic migrations first
CMD ["sh", "-c", "if [ -n \"$DATABASE_URL\" ]; then alembic upgrade head; fi && uvicorn acn.api:app --host 0.0.0.0 --port ${PORT:-8000}"]
