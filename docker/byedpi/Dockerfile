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

HEALTHCHECK --interval=15s --timeout=3s --start-period=3s --retries=3 CMD nc -z 127.0.0.1 1083 || exit 1

ENTRYPOINT ["/entrypoint.sh"]
