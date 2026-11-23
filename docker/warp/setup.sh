#!/usr/bin/env bash
set -euo pipefail

mkdir -p /var/lib/cloudflare-warp /etc/warp

/bin/warp-svc &
warp_pid=$!

cleanup() {
    kill "$warp_pid" 2>/dev/null || true
    wait "$warp_pid" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

for _ in {1..30}; do
    if warp-cli --accept-tos status >/dev/null 2>&1; then
        break
    fi
    if ! kill -0 "$warp_pid" 2>/dev/null; then
        printf 'WARP daemon exited during startup.\n' >&2
        exit 1
    fi
    sleep 1
done

if ! warp-cli --accept-tos status >/dev/null 2>&1; then
    printf 'WARP daemon did not respond during startup.\n' >&2
    exit 1
fi

if ! warp-cli --accept-tos registration show >/dev/null 2>&1; then
    warp-cli --accept-tos registration new
fi

if [[ -n ${WARP_LICENSE_KEY:-} ]]; then
    if ! warp-cli --accept-tos registration license "$WARP_LICENSE_KEY" >/dev/null 2>&1; then
        printf 'WARP license setup failed.\n' >&2
        exit 1
    fi
fi

if [[ -n ${WARP_TUNNEL_PROTOCOL:-} ]]; then
    warp-cli --accept-tos tunnel protocol set "$WARP_TUNNEL_PROTOCOL"
fi

warp-cli --accept-tos mode warp+doh
warp-cli --accept-tos connect
wait "$warp_pid"
