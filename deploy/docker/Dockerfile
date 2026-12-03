# Optional: the MCP server as a non-root container. The primary deploy is deploy/alpine/ (OpenRC).
#   docker build -f deploy/docker/Dockerfile -t mcp-server-shieldtv .
#   docker run --rm -it --network host -v shieldtv-data:/data mcp-server-shieldtv pair   # once; code shows on the TV
#   docker run -d --name shieldtv --network host -v shieldtv-data:/data mcp-server-shieldtv
# Pairing writes the client certificate and key (cert.pem, key.pem), the optional ADB key and config.json
# into /data, so keep that volume: without it the Shield has to be paired again. Treat it like a password.
# The container needs TCP 6466 and 6467 to the Shield (5555 for the optional ADB tools). mDNS discovery
# (`discover`, and `pair` without --host) needs --network host; with a bridge network pass `pair --host <ip>`.
# The server listens on 127.0.0.1 by default, which --network host exposes only to the host. To publish
# it from a bridge network, set MCP_HTTP_BIND=0.0.0.0 with the Cloudflare Access settings (remote.py
# refuses otherwise).
FROM python:3.12-alpine AS builder
RUN apk add --no-cache build-base linux-headers
WORKDIR /build
COPY . .
RUN pip wheel --no-cache-dir --wheel-dir=/wheels .

FROM python:3.12-alpine
RUN addgroup -S mcp && adduser -S -G mcp -u 10001 mcp \
    && mkdir /data && chown mcp:mcp /data
COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels
USER 10001
WORKDIR /home/mcp
# Pairing state: cert.pem, key.pem, adbkey, config.json.
ENV SHIELDTV_CONFIG_DIR=/data
VOLUME /data
EXPOSE 8712
# 200 while the server is up (any answer means it started).
HEALTHCHECK --interval=30s --timeout=3s CMD wget -qO- http://127.0.0.1:8712/healthz || exit 1
ENTRYPOINT ["mcp-server-shieldtv"]
CMD ["serve", "--http"]
