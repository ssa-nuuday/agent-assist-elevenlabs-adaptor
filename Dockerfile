# Multi-stage build — final image is a slim Python 3.11 container.
# Stage 1: install deps into a virtual environment
# Stage 2: copy the venv and source; run as non-root

# ---- builder ----
FROM python:3.11-slim AS builder

WORKDIR /build

# System deps for building wheels (audioop is stdlib in 3.11, no extra needed)
RUN apt-get update && apt-get install -y --no-install-recommends gcc && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml ./
RUN pip install --upgrade pip && \
    pip install --no-cache-dir build && \
    pip install --no-cache-dir ".[prod]" --target=/build/deps

# ---- final ----
FROM python:3.11-slim AS final

WORKDIR /app

# Non-root user
RUN useradd -m -u 1000 appuser

# Copy installed packages and application source
COPY --from=builder /build/deps /usr/local/lib/python3.11/site-packages
COPY adapter/ ./adapter/

USER appuser

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/health')"

# NOTE: do NOT pass `--log-config /dev/null` — uvicorn tries to PARSE that path as
# a logging config and exits 1 (CrashLoopBackOff). The app sets up its own logging
# in adapter/app.py; uvicorn's default logging coexists fine.
CMD ["python", "-m", "uvicorn", "adapter.app:app", \
     "--host", "0.0.0.0", "--port", "8080"]
