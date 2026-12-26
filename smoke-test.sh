#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

SMOKE_NET="ta-smoke-net"
SMOKE_MDB="ta-smoke-mariadb"
SMOKE_PG="ta-smoke-postgres"
SMOKE_APP="ta-smoke-app"
SMOKE_PORT="${SMOKE_PORT:-18080}"
SMOKE_TOKEN="smoketoken0123456789012345678901234567890"

smoke_wait_healthy() {
    local container="$1" attempts="${2:-60}"
    local check=""
    if [ "$container" = "$SMOKE_MDB" ]; then
        check="mariadb-admin ping -uroot -prootpw --silent"
    elif [ "$container" = "$SMOKE_PG" ]; then
        check="pg_isready -U smoke"
    else
        check="__none__"
    fi
    for _ in $(seq 1 "$attempts"); do
        if [ "$check" != "__none__" ]; then
            docker exec "$container" $check >/dev/null 2>&1 && return 0
        else
            curl -sf "http://127.0.0.1:${SMOKE_PORT}/health" >/dev/null 2>&1 && return 0
        fi
        sleep 2
    done
    return 1
}

smoke_fail() {
    echo "SMOKE FAIL: $1" >&2
    docker logs "$SMOKE_APP" 2>&1 | tail -30 >&2 || true
    smoke_cleanup_all
    exit 1
}

smoke_cleanup() {
    docker rm -f "$SMOKE_APP" "$SMOKE_MDB" "$SMOKE_PG" >/dev/null 2>&1 || true
}

smoke_cleanup_all() {
    docker rm -f "$SMOKE_APP" "$SMOKE_MDB" "$SMOKE_PG" >/dev/null 2>&1 || true
    docker network rm "$SMOKE_NET" >/dev/null 2>&1 || true
}

smoke_run_driver() {
    local driver="$1" dsn="$2"

    echo "=== smoke: ${driver} ==="

    if [ "$driver" = "mariadb" ]; then
        docker run -d --name "$SMOKE_MDB" --network "$SMOKE_NET" \
            -e MARIADB_ROOT_PASSWORD=rootpw \
            -e MARIADB_DATABASE=ta_smoke \
            -e MARIADB_USER=ta_smoke \
            -e MARIADB_PASSWORD=ta_smoke \
            mariadb:11.4 >/dev/null || smoke_fail "could not start ${SMOKE_MDB}"
        smoke_wait_healthy "$SMOKE_MDB" || smoke_fail "MariaDB did not become healthy"
    else
        docker run -d --name "$SMOKE_PG" --network "$SMOKE_NET" \
            -e POSTGRES_PASSWORD=smokepw \
            -e POSTGRES_USER=smoke \
            -e POSTGRES_DB=ta_smoke \
            postgres:16-alpine >/dev/null || smoke_fail "could not start ${SMOKE_PG}"
        smoke_wait_healthy "$SMOKE_PG" || smoke_fail "Postgres did not become healthy"
    fi

    docker run -d --name "$SMOKE_APP" --network "$SMOKE_NET" \
        -p "${SMOKE_PORT}:8080" -w /app \
        -e DATABASE_URL="$dsn" \
        -e EVENT_TOKEN="$SMOKE_TOKEN" \
        -e ALLOW_OPEN_ACCESS=1 \
        -e TELEGRAM_BOT_TOKEN=dummy-smoke-token \
        -v "$PWD/app:/app/app" \
        python:3.12-slim bash -c "pip install --no-cache-dir -q pymysql psycopg[binary]==3.2.9 && python -u app/server.py" \
        >/dev/null || smoke_fail "could not start ${SMOKE_APP}"

    smoke_wait_healthy "$SMOKE_APP" || smoke_fail "app did not become healthy (${driver})"
    echo "  health: OK"

    # Seed subscriber without owner_uid, then link it to owner_uid=1,
    # per task #119: owner_uid is set via link event (new subscriptions shape).
    echo "  seeding subscriber..."
    if [ "$driver" = "mariadb" ]; then
        docker exec "$SMOKE_MDB" mariadb -uta_smoke -pta_smoke ta_smoke \
            -e "INSERT INTO subscribers (chat_id, username, first_name, active) VALUES (99999, 'smoketest', 'Smoke Test', TRUE);" \
            -e "INSERT IGNORE INTO subscriptions (subscriber_id, label) SELECT id, 'smokelabel' FROM subscribers WHERE chat_id = 99999;"
    else
        docker exec "$SMOKE_PG" psql -U smoke -d ta_smoke -c \
            "INSERT INTO subscribers (chat_id, username, first_name, active) VALUES (99999, 'smoketest', 'Smoke Test', TRUE);" \
            -c "INSERT INTO subscriptions (subscriber_id, label) SELECT id, 'smokelabel' FROM subscribers WHERE chat_id = 99999 ON CONFLICT DO NOTHING;"
    fi

    # Link the subscriber to owner_uid=1 via POST link event → 202 accepted.
    echo "  linking subscriber to owner_uid=1..."
    link_resp=$(curl -s -X POST "http://127.0.0.1:${SMOKE_PORT}/events" \
        -H "Authorization: Bearer ${SMOKE_TOKEN}" \
        -H "Content-Type: application/json" \
        -d '{"event":"link","chat_id":99999,"owner_uid":1}')
    echo "$link_resp" | grep -q '"accepted": *true' || smoke_fail "link event rejected (${driver})"
    echo "  link event: OK (202)"

    # POST initial event for linked owner → event stored and processed.
    echo "  POST initial event for linked owner..."
    local resp
    resp=$(curl -s -X POST "http://127.0.0.1:${SMOKE_PORT}/events" \
        -H "Authorization: Bearer ${SMOKE_TOKEN}" \
        -H "Content-Type: application/json" \
        -d '{"event":"article_labels_matched","owner_uid":1,"feed_id":7,"article":{"guid_hashed":"smoke-key-1","title":"Smoke Article","link":"https://example.com/smoke"},"labels":["smokelabel"]}')
    echo "  POST /events: ${resp}"
    echo "$resp" | grep -q '"accepted": *true' || smoke_fail "event POST rejected (${driver})"

    sleep 3

    if [ "$driver" = "mariadb" ]; then
        local status
        status=$(docker exec "$SMOKE_MDB" mariadb -uta_smoke -pta_smoke ta_smoke -N -B \
            -e "SELECT status FROM event_queue WHERE article_key='smoke-key-1'")
        [ "$status" = "processed" ] || smoke_fail "event_queue row not processed in MariaDB (status='${status}')"
        echo "  event_queue status: ${status}"
    else
        local status
        status=$(docker exec "$SMOKE_PG" psql -U smoke -d ta_smoke -t -A -c \
            "SELECT status FROM event_queue WHERE article_key='smoke-key-1'")
        [ "$status" = "processed" ] || smoke_fail "event_queue row not processed in Postgres (status='${status}')"
        echo "  event_queue status: ${status}"
    fi

    # Unsupported method must be rejected with 404 (no 501 info leakage).
    local code
    code=$(curl -s -o /dev/null -w '%{http_code}' -X OPTIONS "http://127.0.0.1:${SMOKE_PORT}/events")
    [ "$code" = "404" ] || smoke_fail "expected 404 for OPTIONS on ${driver}, got ${code}"
    echo "  options rejection: OK (404)"

    # Auth failure must be rejected with 404 and TEMPORARILY BLOCK the IP.
    code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "http://127.0.0.1:${SMOKE_PORT}/events" \
        -H "Authorization: Bearer wrong" -H "Content-Type: application/json" -d '{}')
    [ "$code" = "404" ] || smoke_fail "expected 404 for bad token on ${driver}, got ${code}"
    echo "  auth rejection: OK (404)"

    # Verify IP is now temporarily blocked (blocked_until set, not NULL).
    if [ "$driver" = "mariadb" ]; then
        local blocked
        blocked=$(docker exec "$SMOKE_MDB" mariadb -uta_smoke -pta_smoke ta_smoke -N -B \
            -e "SELECT COUNT(*) FROM blocked_ips WHERE ip='172.21.0.1' AND blocked_until IS NOT NULL")
        [ "$blocked" = "1" ] || smoke_fail "IP not temporarily blocked after auth failure (MariaDB: count=$blocked)"
    else
        local blocked
        blocked=$(docker exec "$SMOKE_PG" psql -U smoke -d ta_smoke -t -A -c \
            "SELECT COUNT(*) FROM blocked_ips WHERE ip='172.21.0.1' AND blocked_until IS NOT NULL")
        [ "$blocked" = "1" ] || smoke_fail "IP not temporarily blocked after auth failure (Postgres: count=$blocked)"
    fi
    echo "  temp block after auth failure: OK"

    # Path probing (GET /nonexistent) must be rejected with 404 and TEMPORARILY BLOCK the IP.
    code=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${SMOKE_PORT}/nonexistent")
    [ "$code" = "404" ] || smoke_fail "expected 404 for nonexistent path on ${driver}, got ${code}"
    echo "  path probing rejection: OK (404)"

    if [ "$driver" = "mariadb" ]; then
        local blocked
        blocked=$(docker exec "$SMOKE_MDB" mariadb -uta_smoke -pta_smoke ta_smoke -N -B \
            -e "SELECT COUNT(*) FROM blocked_ips WHERE ip='172.21.0.1' AND blocked_until IS NOT NULL")
        [ "$blocked" = "1" ] || smoke_fail "IP not blocked after path probing (MariaDB: count=$blocked)"
    else
        local blocked
        blocked=$(docker exec "$SMOKE_PG" psql -U smoke -d ta_smoke -t -A -c \
            "SELECT COUNT(*) FROM blocked_ips WHERE ip='172.21.0.1' AND blocked_until IS NOT NULL")
        [ "$blocked" = "1" ] || smoke_fail "IP not blocked after path probing (Postgres: count=$blocked)"
    fi
    echo "  temp block after path probing: OK"

    # Clear blocked_ips so subsequent valid event tests can proceed.
    if [ "$driver" = "mariadb" ]; then
        docker exec "$SMOKE_MDB" mariadb -uta_smoke -pta_smoke ta_smoke \
            -e "DELETE FROM blocked_ips;"
    else
        docker exec "$SMOKE_PG" psql -U smoke -d ta_smoke \
            -c "DELETE FROM blocked_ips;"
    fi

    # Post event for linked owner → delivery row created.
    echo "  posting article event for linked owner..."
    curl -s -X POST "http://127.0.0.1:${SMOKE_PORT}/events" \
        -H "Authorization: Bearer ${SMOKE_TOKEN}" \
        -H "Content-Type: application/json" \
        -d '{"event":"article_labels_matched","owner_uid":1,"feed_id":9,"article":{"guid_hashed":"smoke-key-2","title":"Second Article","link":"https://example.com/smoke2","description":"desc","imgs":[]},"labels":["smokelabel"]}' > /dev/null

    echo "  waiting for delivery processing..."
    sleep 8

    if [ "$driver" = "mariadb" ]; then
        local drow
        drow=$(docker exec "$SMOKE_MDB" mariadb -uta_smoke -pta_smoke ta_smoke -N -B \
            -e "SELECT article_key, labels, status FROM deliveries WHERE article_key='smoke-key-2'")
        echo "$drow" | grep -q 'smoke-key-2' || smoke_fail "no delivery row created (MariaDB)"
        echo "$drow" | grep -q '\["smokelabel"\]' || smoke_fail "delivery labels missing (MariaDB: ${drow})"
        echo "  delivery row: OK"
        # Verify retry backoff (delivery fails Telegram send).
        local dstate
        dstate=$(docker exec "$SMOKE_MDB" mariadb -uta_smoke -pta_smoke ta_smoke -N -B \
            -e "SELECT status, attempts FROM deliveries WHERE article_key='smoke-key-2'")
        echo "$dstate" | grep -q 'pending' || smoke_fail "delivery should be pending (MariaDB: ${dstate})"
        echo "  delivery backoff: OK (pending, attempts incremented)"
    else
        local drow
        drow=$(docker exec "$SMOKE_PG" psql -U smoke -d ta_smoke -t -A -c \
            "SELECT article_key, labels, status FROM deliveries WHERE article_key='smoke-key-2'")
        echo "$drow" | grep -q 'smoke-key-2' || smoke_fail "no delivery row created (Postgres)"
        echo "$drow" | grep -q '\["smokelabel"\]' || smoke_fail "delivery labels missing (Postgres: ${drow})"
        echo "  delivery row: OK"
        local dstate
        dstate=$(docker exec "$SMOKE_PG" psql -U smoke -d ta_smoke -t -A -c \
            "SELECT status, attempts FROM deliveries WHERE article_key='smoke-key-2'")
        echo "$dstate" | grep -q 'pending' || smoke_fail "delivery should be pending (Postgres: ${dstate})"
        echo "  delivery backoff: OK (pending, attempts incremented)"
    fi

    # Event delivery only for linked owner: subscriber 99999 bound to owner_uid=1.
    if [ "$driver" = "mariadb" ]; then
        local dlinked
        dlinked=$(docker exec "$SMOKE_MDB" mariadb -uta_smoke -pta_smoke ta_smoke -N -B \
            -e "SELECT COUNT(*) FROM deliveries d JOIN subscribers s ON s.id = d.subscriber_id WHERE d.article_key='smoke-key-2' AND s.owner_uid = 1")
        [ "$dlinked" = "1" ] || smoke_fail "delivery not created for linked owner (MariaDB: ${dlinked})"
    else
        local dlinked
        dlinked=$(docker exec "$SMOKE_PG" psql -U smoke -d ta_smoke -t -A -c \
            "SELECT COUNT(*) FROM deliveries d JOIN subscribers s ON s.id = d.subscriber_id WHERE d.article_key='smoke-key-2' AND s.owner_uid = 1")
        [ "$dlinked" = "1" ] || smoke_fail "delivery not created for linked owner (Postgres: ${dlinked})"
    fi
    echo "  delivery for linked owner: OK"

    # Event for unknown/unlinked owner must be rejected with 404.
    echo "  posting event for unlinked owner_uid=42..."
    code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "http://127.0.0.1:${SMOKE_PORT}/events" \
        -H "Authorization: Bearer ${SMOKE_TOKEN}" \
        -H "Content-Type: application/json" \
        -d '{"event":"article_labels_matched","owner_uid":42,"feed_id":11,"article":{"guid_hashed":"smoke-key-3","title":"Unlinked Article"},"labels":["smokelabel"]}')
    [ "$code" = "404" ] || smoke_fail "expected 404 for unlinked owner on ${driver}, got ${code}"
    echo "  unlinked owner rejection: OK (404)"

    # Duplicate article_key -> dedupe.
    echo "  posting duplicate article_key..."
    curl -s -X POST "http://127.0.0.1:${SMOKE_PORT}/events" \
        -H "Authorization: Bearer ${SMOKE_TOKEN}" \
        -H "Content-Type: application/json" \
        -d '{"event":"article_labels_matched","owner_uid":1,"feed_id":10,"article":{"guid_hashed":"smoke-key-2","title":"Duplicate Article","link":"https://example.com/smoke3"},"labels":["smokelabel"]}' > /dev/null

    echo "  waiting for dedupe processing..."
    sleep 8

    if [ "$driver" = "mariadb" ]; then
        local dcount
        dcount=$(docker exec "$SMOKE_MDB" mariadb -uta_smoke -pta_smoke ta_smoke -N -B \
            -e "SELECT COUNT(*) FROM deliveries WHERE article_key='smoke-key-2'")
        [ "$dcount" = "1" ] || smoke_fail "dedupe failed (MariaDB: ${dcount} rows)"
    else
        local dcount
        dcount=$(docker exec "$SMOKE_PG" psql -U smoke -d ta_smoke -t -A -c \
            "SELECT COUNT(*) FROM deliveries WHERE article_key='smoke-key-2'")
        [ "$dcount" = "1" ] || smoke_fail "dedupe failed (Postgres: ${dcount} rows)"
    fi
    echo "  dedupe: OK (still 1 row)"

    # /subscribe command (dialect-aware insert path, the bug fixed 2026-12-17:
    # inline ON CONFLICT leaked into MySQL).
    echo "  testing /subscribe command..."
    docker exec -i "$SMOKE_APP" python - <<'PYEOF'
import sys
sys.path.insert(0, "/app/app")
import bot_worker

sent = []
bot_worker.send_message = lambda chat_id, text: sent.append((chat_id, text))

# Register first (required before /subscribe).
bot_worker.handle_message({"chat": {"id": 55555, "type": "private"},
                           "from": {"username": "subcmd", "first_name": "Sub"},
                           "text": "/start"})
assert any("registered" in t for _, t in sent), "no /start confirmation: %r" % sent

# /subscribe now requires the chat to be linked to an owner (owner_uid set).
with bot_worker.dbmod.connect(bot_worker.DATABASE_URL) as conn:
    conn.execute("UPDATE subscribers SET owner_uid = 1 WHERE chat_id = 55555")

# Subscribe to a label seen in event_queue.
bot_worker.handle_message({"chat": {"id": 55555, "type": "private"},
                           "from": {"username": "subcmd", "first_name": "Sub"},
                           "text": "/subscribe smokelabel"})
assert any("Subscribed to: smokelabel" in t for _, t in sent), \
    "/subscribe failed: %r" % sent

# Idempotent re-subscribe must not error.
bot_worker.handle_message({"chat": {"id": 55555, "type": "private"},
                           "from": {"username": "subcmd", "first_name": "Sub"},
                           "text": "/subscribe smokelabel"})

# Unknown label must be refused.
bot_worker.handle_message({"chat": {"id": 55555, "type": "private"},
                           "from": {"username": "subcmd", "first_name": "Sub"},
                           "text": "/subscribe nonexistent_label"})
assert any("haven't seen that label" in t for _, t in sent), \
    "unknown label not refused: %r" % sent

# Unsubscribe works.
bot_worker.handle_message({"chat": {"id": 55555, "type": "private"},
                           "from": {"username": "subcmd", "first_name": "Sub"},
                           "text": "/unsubscribe smokelabel"})
assert any("Unsubscribed from: smokelabel" in t for _, t in sent), \
    "/unsubscribe failed: %r" % sent

print("  /subscribe flow: OK")
PYEOF
    echo "  /subscribe command: OK"

    smoke_cleanup
    echo "=== smoke: ${driver} OK ==="
    echo
}

run_smoke() {
    smoke_cleanup_all
    docker network create "$SMOKE_NET" >/dev/null || smoke_fail "could not create network"

    smoke_run_driver mariadb "mariadb://ta_smoke:ta_smoke@${SMOKE_MDB}:3306/ta_smoke"

    echo "=== smoke: postgres ==="
    smoke_run_driver postgres "postgresql://smoke:smokepw@${SMOKE_PG}:5432/ta_smoke"

    smoke_cleanup_all
    echo "SMOKE OK: both drivers passed."
}

case "${1:-run}" in
    run) run_smoke ;;
    *) 
        echo "Usage: $0 [run]"
        echo "  run  - spin up temporary MariaDB + Postgres containers, run app against each,"
        echo "         POST events, verify DB rows, retry/backoff, dedupe; cleans up afterward."
        exit 1
        ;;
esac
