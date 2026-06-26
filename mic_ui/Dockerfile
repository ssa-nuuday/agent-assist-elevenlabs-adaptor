# Mic UI — browser mic capture + signed AudioHook bridge to the adapter.
# Self-contained: build context is just mic_ui/ (signing is vendored in app.py).
#   az acr build --registry <acr> --image mic-ui:poc mic_ui/
FROM python:3.11-slim

WORKDIR /app

RUN pip install --no-cache-dir \
    "fastapi>=0.110" "uvicorn[standard]>=0.27" "websockets>=12"

COPY app.py ./app.py

RUN useradd -m -u 1000 appuser
USER appuser

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=9100

EXPOSE 9100

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://localhost:'+os.environ.get('PORT','9100')+'/health')"

CMD ["sh", "-c", "python -m uvicorn app:app --host 0.0.0.0 --port ${PORT:-9100}"]
