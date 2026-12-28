#!/usr/bin/env bash
set -e

CERT_DIR="${DATA_DIR:-/data}/certs"
mkdir -p "$CERT_DIR"

if [ ! -f "$CERT_DIR/cert.pem" ] || [ ! -f "$CERT_DIR/key.pem" ]; then
    echo "[JFPlay] Generating self-signed TLS certificate for LAN Gamepad API support..."
    openssl req -x509 -newkey rsa:2048 -nodes \
        -keyout "$CERT_DIR/key.pem" \
        -out "$CERT_DIR/cert.pem" \
        -days 3650 \
        -subj "/CN=jfplay.local" \
        -addext "subjectAltName=DNS:jfplay.local,DNS:localhost,IP:127.0.0.1"
fi

exec uvicorn app:app \
    --no-access-log \
    --timeout-graceful-shutdown 3 \
    --host 0.0.0.0 \
    --port "${PORT:-8443}" \
    --ssl-keyfile "$CERT_DIR/key.pem" \
    --ssl-certfile "$CERT_DIR/cert.pem"
