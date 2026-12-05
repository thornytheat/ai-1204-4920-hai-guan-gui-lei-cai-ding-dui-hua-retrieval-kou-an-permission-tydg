FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    TARIFF_RAG_DB=/app/data/tariff_rag.sqlite3 \
    TARIFF_RAG_POLICY=/app/configs/tariff_rag_policy.json \
    TARIFF_RAG_HOST=0.0.0.0 \
    TARIFF_RAG_PORT=8000

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests
COPY docs ./docs

RUN mkdir -p /app/data /app/exports

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).read()"

CMD ["python3", "-m", "tariff_rag_engine.api", "--host", "0.0.0.0", "--port", "8000"]
