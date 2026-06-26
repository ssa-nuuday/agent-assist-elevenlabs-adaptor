# Mock Cognigy live-transcript demo UI — single-stage slim image.
FROM python:3.11-slim

WORKDIR /app

# uvicorn[standard] pulls in the websockets implementation the /ws endpoint needs.
RUN pip install --no-cache-dir "fastapi>=0.110" "uvicorn[standard]>=0.27"

COPY app.py ./

# Non-root
RUN useradd -m -u 1000 appuser
USER appuser

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=9000

EXPOSE 9000

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://localhost:'+os.environ.get('PORT','9000')+'/health')"

# Shell form so ${PORT} is honoured at runtime.
CMD ["sh", "-c", "python -m uvicorn app:app --host 0.0.0.0 --port ${PORT:-9000}"]
