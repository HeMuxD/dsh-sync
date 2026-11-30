# dsh-sync-server
#
# The server is pure standard library, so the image needs no build stage, no
# pip install and no network access to build. Copying the package in and
# running it as a module is the whole build.

FROM python:3.13-slim

# Unbuffered output so `docker logs` shows the startup banner immediately;
# no .pyc keeps the image clean when /app is mounted read-only.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8 \
    PYTHONPATH=/app

# A fixed uid keeps volume ownership predictable across hosts and recreations.
RUN groupadd --gid 10001 dshsync \
 && useradd --uid 10001 --gid 10001 --home-dir /data --no-create-home --shell /usr/sbin/nologin dshsync \
 && mkdir -p /app /data \
 && chown -R 10001:10001 /data

WORKDIR /app
COPY dsh_sync_server ./dsh_sync_server

USER 10001:10001
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8787

# 0.0.0.0 because a container's loopback is not reachable from the host. The
# deployment is expected to terminate TLS in front of it.
ENTRYPOINT ["python", "-m", "dsh_sync_server"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8787", "--data-dir", "/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8787/v1/health', timeout=3).status==200 else 1)"]
