FROM python:3.12-slim

WORKDIR /app

COPY src/core_client.py src/gateway_store.py src/gateway.py /app/src/

RUN mkdir -p /app/data

ENV GW_HOST=0.0.0.0 \
    GW_PORT=8780 \
    GW_DB=/app/data/gateway.db \
    GW_SYNC_INTERVAL=30

EXPOSE 8780

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8780/api/health', timeout=3)"

CMD ["python", "src/gateway.py"]
