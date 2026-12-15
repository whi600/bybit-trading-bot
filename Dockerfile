FROM docker.io/library/python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl fonts-dejavu-core tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir /app/data \
    && chown 10001:10001 /app/data

COPY requirements.txt requirements-live.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY terminal/ ./terminal/
COPY dist/ ./dist/
COPY knowledge/ ./knowledge/

USER 10001:10001
VOLUME ["/app/data"]
EXPOSE 8766
HEALTHCHECK --interval=30s --timeout=5s --start-period=25s \
    CMD curl -fsS http://127.0.0.1:8766/ -o /dev/null
CMD ["python", "-m", "terminal.telegram_bot", "run", "--headless", "--data-dir", "/app/data", "--mode", "bybit", "--mini-port", "8766", "--mini-bind", "0.0.0.0"]
