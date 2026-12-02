# KASANE MCP server image for a RITSU-managed stack.
# The build context is the stack directory itself (RITSU's compose policy rejects
# a build context outside it); `prepare-stack.sh` copies the source into ./app.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    KASANE_VAULT_PATH=/data/vault.db \
    KASANE_INDEX_PATH=/data/index.db

COPY app /app
RUN pip install /app && rm -rf /app \
    && useradd --system --uid 10001 --home-dir /data kasane \
    && mkdir -p /data && chown kasane /data

USER kasane
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8000
CMD ["kasane-mcp", "serve", "--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8000"]
