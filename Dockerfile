FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8000 \
    MCP_PATH=/mcp \
    MCP_TLS_DIR=/var/lib/iserv-mcp/certs

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY iserv_*.py ./

# Smoke-Test: schlägt fehl, wenn ein importiertes Modul im Image fehlt
RUN python -c "import iserv_mcp_server"

RUN mkdir -p /var/lib/iserv-mcp/certs \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin iserv \
    && chown -R iserv:iserv /app /var/lib/iserv-mcp

USER iserv

EXPOSE 8000
VOLUME ["/var/lib/iserv-mcp/certs"]

CMD ["python", "iserv_mcp_server.py"]
