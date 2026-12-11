#!/bin/sh
# Launches 5 ciadpi instances (SOCKS5 proxies on 1081-1085), one per
# bypass strategy. Each strategy can be overridden via BYEDPI_ALT1..BYEDPI_ALT5.
# Forwards SIGTERM/SIGINT to all children and waits for them to exit.
set -eu

ALT1="${BYEDPI_ALT1:---ip 0.0.0.0 --conn-ip 0.0.0.0 --port 1081 --split 1 --disorder 1 --auto=torst --tlsrec 1+s}"
ALT2="${BYEDPI_ALT2:---ip 0.0.0.0 --conn-ip 0.0.0.0 --port 1082 --oob 1 --split 1 --auto=torst}"
ALT3="${BYEDPI_ALT3:---ip 0.0.0.0 --conn-ip 0.0.0.0 --port 1083 --disorder 3+s --tlsrec 1+s --auto=torst}"
ALT4="${BYEDPI_ALT4:---ip 0.0.0.0 --conn-ip 0.0.0.0 --port 1084 --fake -1 --ttl 4 --split 1 --auto=torst}"
ALT5="${BYEDPI_ALT5:---ip 0.0.0.0 --conn-ip 0.0.0.0 --port 1085 --split 2 --oob 1 --tlsrec 1+s --auto=torst}"

PIDS=""

shutdown() {
    echo "[byedpi] signal received, stopping ciadpi processes..."
    for pid in ${PIDS}; do
        kill "${pid}" 2>/dev/null || true
    done
    wait 2>/dev/null || true
    exit 0
}

trap shutdown TERM INT

# shellcheck disable=SC2086
ciadpi ${ALT1} &
PIDS="${PIDS} $!"
# shellcheck disable=SC2086
ciadpi ${ALT2} &
PIDS="${PIDS} $!"
# shellcheck disable=SC2086
ciadpi ${ALT3} &
PIDS="${PIDS} $!"
# shellcheck disable=SC2086
ciadpi ${ALT4} &
PIDS="${PIDS} $!"
# shellcheck disable=SC2086
ciadpi ${ALT5} &
PIDS="${PIDS} $!"

echo "[byedpi] started 5 ciadpi strategies on ports 1081-1085"
wait
