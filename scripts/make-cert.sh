#!/usr/bin/env bash
# Creates a self-signed wildcard certificate (*.DOMAIN and DOMAIN).
# Usage: ./scripts/make-cert.sh [domain]     default domain: tirok.ir
# Output: certs/fullchain.pem and certs/privkey.pem
set -euo pipefail
DOMAIN="${1:-tirok.ir}"
cd "$(dirname "$0")/.."
mkdir -p certs
openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 825 \
  -keyout certs/privkey.pem -out certs/fullchain.pem \
  -subj "/CN=*.${DOMAIN}" \
  -addext "subjectAltName=DNS:*.${DOMAIN},DNS:${DOMAIN}" \
  -addext "basicConstraints=CA:FALSE" \
  -addext "keyUsage=digitalSignature,keyEncipherment" \
  -addext "extendedKeyUsage=serverAuth"
chmod 600 certs/privkey.pem
echo "Created certs/fullchain.pem and certs/privkey.pem for *.${DOMAIN} and ${DOMAIN} (valid 825 days)"
