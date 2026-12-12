# agent-query-guard: library, supervisor demo and the Information Systems reproducibility package.
#   docker run --rm ghcr.io/sshari94/agent-query-guard                 # closed-loop demo (DuckDB, in memory)
#   docker run --rm -it ghcr.io/sshari94/agent-query-guard demo --ask  # approve each proposal yourself
#   docker compose up                                                   # PostgreSQL + experiments (see docker-compose.yml)
FROM python:3.12-slim

ENV PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src
COPY tests ./tests
RUN pip install ".[duckdb,postgres,mcp]" \
    && pip install duckdb==2.0.1 psycopg2-binary numpy pandas scipy matplotlib scikit-learn pytest

COPY examples ./examples
COPY experiments ./experiments
COPY docker/entrypoint.sh /usr/local/bin/aqg
RUN chmod +x /usr/local/bin/aqg && useradd -m runner && mkdir -p /data && chown runner /data
USER runner
VOLUME ["/data"]
ENTRYPOINT ["aqg"]
CMD ["demo"]
