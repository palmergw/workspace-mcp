# workspace-mcp: Python + the MCP SDK + git. The base is pinned by digest: bump it deliberately.
FROM python:3.13-alpine@sha256:9ef1a599f863231c3d91e941389bfdc4a2d6070557243d54df1a4e57015b960e
RUN apk add --no-cache git openssh-client \
 && mkdir /data && chown 65534:65534 /data
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY docker/gitconfig /etc/gitconfig
COPY pyproject.toml ./
COPY workspace ./workspace
USER 65534:65534
ENV WS_DATA=/data
# The version comes from pyproject.toml (CI's metadata step labels released images with it).
LABEL org.opencontainers.image.title=workspace-mcp
EXPOSE 8080
# /livez: the process answers and can still start git (unreaped git helpers once exhausted the PID limit).
# /healthz is stricter (every store synced recently, no failing push) and is for monitoring, not for Docker: a
# GitHub outage must not make the proxy drop a service that can still serve reads from its clones.
HEALTHCHECK --interval=30s --timeout=8s --start-period=120s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/livez', timeout=7).status == 200 else 1)"
CMD ["python", "-u", "-m", "workspace.server"]
