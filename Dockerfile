FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    HOST=0.0.0.0 \
    PORT=7860 \
    MAX_CONCURRENT_SNIFFS=1 \
    TEMP_DIR=/tmp/web-sniffer

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium \
    && chmod -R 755 /ms-playwright

RUN useradd -m -u 1000 user \
    && mkdir -p /tmp/web-sniffer \
    && chown -R user:user /app /tmp/web-sniffer

COPY --chown=user:user backend ./backend
COPY --chown=user:user frontend ./frontend

USER user

EXPOSE 7860

CMD ["sh", "-c", "uvicorn backend.main:app --host 0.0.0.0 --port ${PORT:-7860}"]
