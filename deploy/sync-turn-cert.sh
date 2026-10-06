#!/bin/sh
# Copy the TURN certificate that Caddy obtained and renews into
# PARRO_TURN_CERT_DIRECTORY, and restart LiveKit when it changed.
# Run from the repository root after the first start and then daily (cron).
set -eu

ENV_FILE=${ENV_FILE:-.env.production}
COMPOSE="docker compose --env-file $ENV_FILE -f docker-compose.production.yml"

value() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1; }
DOMAIN=$(value PARRO_TURN_DOMAIN)
DEST=$(value PARRO_TURN_CERT_DIRECTORY)
[ -n "$DOMAIN" ] && [ -n "$DEST" ] || { echo "PARRO_TURN_DOMAIN and PARRO_TURN_CERT_DIRECTORY are required in $ENV_FILE" >&2; exit 1; }
[ -d "$DEST" ] || { echo "$DEST does not exist" >&2; exit 1; }

# Caddy stores certificates per issuer; take the newest one for the domain.
CERT=$($COMPOSE exec -T frontend sh -c "ls -t /data/caddy/certificates/*/$DOMAIN/$DOMAIN.crt 2>/dev/null | head -n 1")
if [ -z "$CERT" ]; then
	echo "Caddy has no certificate for $DOMAIN yet (check DNS and that public port 80 reaches PARRO_HTTP_PORT)" >&2
	exit 1
fi
KEY="${CERT%.crt}.key"

umask 077
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
$COMPOSE exec -T frontend cat "$CERT" > "$TMP/fullchain.pem"
$COMPOSE exec -T frontend cat "$KEY" > "$TMP/privkey.pem"
[ -s "$TMP/fullchain.pem" ] && [ -s "$TMP/privkey.pem" ] || { echo "empty certificate or key" >&2; exit 1; }

if cmp -s "$TMP/fullchain.pem" "$DEST/fullchain.pem" && cmp -s "$TMP/privkey.pem" "$DEST/privkey.pem"; then
	echo "TURN certificate for $DOMAIN unchanged"
	exit 0
fi
# LiveKit runs as root in its container; the files stay readable only by this user and root.
cp "$TMP/fullchain.pem" "$DEST/fullchain.pem"
cp "$TMP/privkey.pem" "$DEST/privkey.pem"
$COMPOSE restart livekit
echo "TURN certificate for $DOMAIN updated; LiveKit restarted"
