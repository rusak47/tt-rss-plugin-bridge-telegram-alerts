#!/bin/bash
# Builds fullchain.pem + privkey.pem from the newest valid cPanel cert covering $HOST.
set -euo pipefail

HOST="some.domain"            # name the existing cert must cover
CERT_DIR="/home/user/ssl/certs"
KEY_DIR="/home/user/ssl/keys"
OUT="/home/user/tls"
RELOAD_CMD="pkill -HUP -u user -f '^python3 -u app/server\.py$'"  # e.g. "docker kill -s HUP myapp"

umask 077
mkdir -p "$OUT"
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT

# 1. Newest unexpired cert that matches the hostname
best=""; best_start=0
for f in "$CERT_DIR"/*.crt; do
  openssl x509 -in "$f" -noout -checkend 0 >/dev/null 2>&1 || continue
  openssl x509 -in "$f" -noout -checkhost "$HOST" 2>/dev/null | grep -q "does match" || continue
  start=$(date -d "$(openssl x509 -in "$f" -noout -startdate | cut -d= -f2)" +%s)
  if [ "$start" -gt "$best_start" ]; then best="$f"; best_start="$start"; fi
done
[ -n "$best" ] || { echo "ERROR: no valid cert for $HOST in $CERT_DIR" >&2; exit 1; }

# 2. Matching private key, by public-key hash
want=$(openssl x509 -in "$best" -noout -pubkey | openssl sha256 | awk '{print $NF}')
key=""
for k in "$KEY_DIR"/*; do
  h=$(openssl pkey -in "$k" -pubout 2>/dev/null | openssl sha256 | awk '{print $NF}') || continue
  if [ "$h" = "$want" ]; then key="$k"; break; fi
done
[ -n "$key" ] || { echo "ERROR: no private key matches $best" >&2; exit 1; }

# 3. Intermediates from the live site; keep the previous chain if the fetch fails
openssl s_client -showcerts -connect "$HOST:443" -servername "$HOST" </dev/null 2>/dev/null \
  | awk '/BEGIN CERTIFICATE/{n++; p=1} p && n>=2 {print} /END CERTIFICATE/{p=0}' > "$tmp/chain.pem" || true
if [ ! -s "$tmp/chain.pem" ]; then
  [ -s "$OUT/chain.pem" ] || { echo "ERROR: cannot fetch chain and no cached copy" >&2; exit 1; }
  cp "$OUT/chain.pem" "$tmp/chain.pem"
fi

# 4. Build and verify (note the newline between the files)
{ cat "$best"; echo; cat "$tmp/chain.pem"; } > "$tmp/fullchain.pem"
openssl verify -untrusted "$tmp/chain.pem" "$best" >/dev/null \
  || { echo "ERROR: chain verification failed" >&2; exit 1; }
cp -L "$key" "$tmp/privkey.pem"

# 5. Install only if changed, atomically
if cmp -s "$tmp/fullchain.pem" "$OUT/fullchain.pem" && cmp -s "$tmp/privkey.pem" "$OUT/privkey.pem"; then
  exit 0
fi
cp "$tmp/chain.pem" "$OUT/chain.pem"
mv "$tmp/privkey.pem"   "$OUT/privkey.pem"
mv "$tmp/fullchain.pem" "$OUT/fullchain.pem"
echo "$(date -u +%FT%TZ) installed $(basename "$best")"
ls -la ~/tls

[ -n "$RELOAD_CMD" ] && $RELOAD_CMD
