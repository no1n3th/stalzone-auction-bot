# syntax=docker/dockerfile:1
# Local DPI-bypass sidecar (byedpi / ciadpi) exposing a pool of 5 SOCKS5
# strategies on ports 1081-1085. Notification traffic (Discord/Telegram)
# goes through it; Stalzone API traffic stays direct (trust_env=False).

# --- Build stage -------------------------------------------------------------
FROM alpine:3.20 AS build

RUN apk add --no-cache gcc make musl-dev linux-headers git

WORKDIR /src
RUN git clone --depth 1 https://github.com/hufrea/byedpi . \
    && make ciadpi

# --- Runtime stage -----------------------------------------------------------
FROM alpine:3.20

RUN apk add --no-cache curl

COPY --from=build /src/ciadpi /usr/local/bin/ciadpi
COPY entrypoint.sh /entrypoint.sh
RUN sed -i 's/\r$//' /entrypoint.sh && chmod +x /entrypoint.sh

EXPOSE 1081 1082 1083 1084 1085

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD for p in 1081 1082 1083 1084 1085; do \
            curl -s -m 2 --socks5-hostname "127.0.0.1:$p" https://www.gstatic.com/generate_204 >/dev/null || exit 1; \
        done; exit 0

ENTRYPOINT ["/entrypoint.sh"]
