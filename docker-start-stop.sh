#!/usr/bin/env bash
set -euo pipefail

CONTAINER="telegram-alerts"
IMAGE="telegram-alerts:local"
NETWORK="ttrss-network"

cd "$(dirname "$0")"

start() {
    if docker ps -a --format '{{.Names}}' | grep -qx "$CONTAINER"; then
        if [ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER")" = "true" ]; then
            echo "$CONTAINER is already running."
        else
            docker start "$CONTAINER"
            echo "$CONTAINER started."
        fi
    else
        run_tests
        docker build -t "$IMAGE" .

        docker run -d \
            --name "$CONTAINER" \
            --restart unless-stopped \
            --network "$NETWORK" \
            --env-file "$PWD/.env" \
            -v "$PWD/app:/app/app" \
            "$IMAGE"

        echo "$CONTAINER created and started."
    fi
}

stop() {
    if docker ps -q --filter "name=^/${CONTAINER}$" | grep -q .; then
        docker stop "$CONTAINER"
        echo "$CONTAINER stopped."
    else
        echo "$CONTAINER is not running."
    fi
}

eventslog() {
    local status="${1:-}"
    local limit="${2:-}"
    # Build the query with WHERE clause
    local query="SELECT id, event_type, payload->'labels' as labels, owner_uid, feed_id, article_key, status, created_at FROM event_queue"

    # If status not provided, show possible values (static - known from schema)
    if [[ -z "$status" ]]; then
        echo "Possible status values:"
        echo "  processed "
        echo "  ???"
        echo ""
        echo "Usage: $0 eventslog <status> [limit: when not provided, pagination is enabled]"
        echo "Examples: $0 eventslog processed"
        echo "          $0 eventslog processed 20"
        return 0
    elif [[ "${status}" != "any" ]]; then
        # Build the query with WHERE clause
        query="${query} WHERE status = '${status}'"
    fi

    if [[ -n "$limit" ]]; then
        query="${query} ORDER BY id DESC LIMIT ${limit};"
    else
        query="${query} ORDER BY id DESC;"
    fi

    docker exec -it ttrss-db psql -U telegram_alerts -d telegram_alerts_plugin -c "$query"
}
deliverlog() {
    local status="${1:-}"
    local limit="${2:-}"
    # Build the query with WHERE clause
    local query="SELECT id, article_key, labels, status, attempts, next_attempt_at, last_error FROM deliveries"

    # If status not provided, show possible values (static - known from schema)
    if [[ -z "$status" ]]; then
        echo "Possible status values:"
        echo "  pending  - awaiting delivery (or retry)"
        echo "  sent     - delivered successfully (terminal)"
        echo ""
        echo "Usage: $0 deliverlog <status> [limit: when not provided, pagination is enabled]"
        echo "Examples: $0 deliverlog pending"
        echo "          $0 deliverlog sent 20"
        return 0
    elif [[ "${status}" != "any" ]]; then
        # Build the query with WHERE clause
        query="${query} WHERE status = '${status}'"
    fi

    if [[ -n "$limit" ]]; then
        query="${query} ORDER BY id DESC LIMIT ${limit};"
    else
        query="${query} ORDER BY id DESC;"
    fi

    docker exec -it ttrss-db psql -U telegram_alerts -d telegram_alerts_plugin -c "$query"
}

listsubscribers(){
    local query="Select * FROM subscribers;"
    docker exec -it ttrss-db psql -U telegram_alerts -d telegram_alerts_plugin -c "$query"
    #docker exec -it ttrss-db psql -U telegram_alerts -d telegram_alerts_plugin -c "update subscribers set owner_uid=NULL;"
}

securitylog() {
    local query="SELECT ip, failed_attempts, blocked_until FROM blocked_ips ORDER BY failed_attempts DESC, ip;"
    docker exec -it ttrss-db psql -U telegram_alerts -d telegram_alerts_plugin -c  "$query"
}

unblock() {
    local target="$1"
    if [[ -z "$target" ]]; then
        echo "Usage: $0 unblock <ip or cidr>" >&2
        exit 1
    fi
    
    local query
    if [[ "$target" == */* ]]; then
        # CIDR: unblock all IPs in range
        query="DELETE FROM blocked_ips WHERE ip >> inet_aton(split_part('${target}', '/', 1))::bit(32)::int
               AND ip << inet_aton(split_part('${target}', '/', 1))::bit(32)::int
               AND split_part(ip, '/', 1)::int BETWEEN
                   (split_part('${target}', '/', 1)::int) << (32 - split_part('${target}', '/', 2))
                   AND ((split_part('${target}', '/', 1)::int) >> (32 - split_part('${target}', '/', 2))) << (32 - split_part('${target}', '/', 2))
               AND ((split_part('${target}', '/', 1)::int) >> (32 - split_part('${target}', '/', 2))) << (32 - split_part('${target}', '/', 2)) + ((1 << split_part('${target}', '/', 2)) - 1) <=
                   (split_part(ip, '/', 1)::int);"
        # Fallback: simpler path for Postgres inet CIDR, MariaDB needs manual
        # For reliability, unblock by explicit list is not portable; just delete exact IP.
        echo "CIDR targets need exact IPs; use unblock <ip> per address." >&2
        exit 1
    fi
    # Exact IP: delete the row (unblock)
    query="DELETE FROM blocked_ips WHERE ip = '${target}';"
    docker exec -it ttrss-db psql -U telegram_alerts -d telegram_alerts_plugin -c  "$query"
    echo "Unblocked: $target"
}

run_tests() {
    docker run --rm \
        -e DATABASE_URL=postgresql://test/test \
        -e TELEGRAM_BOT_TOKEN=test \
        -v "$PWD/app:/app/app" \
        -v "$PWD/tests:/app/tests" \
        -w /app \
        python:3.12-slim bash -c "pip install psycopg[binary]==3.2.9 pymysql pytest -q 2>/dev/null && python -m pytest tests/test_bot_worker.py tests/test_security_blacklist.py -v"
}

run_smoke() {
    ./smoke-test.sh run
}

case "${1:-}" in
    start) start ;;
    stop) stop ;;
    eventslog) eventslog "${2:-}" "${3:-}" ;;
    deliverlog) deliverlog "${2:-}" "${3:-}" ;;
    listsubscribers) listsubscribers ;;
    securitylog) securitylog ;;
    unblock) unblock "${2:-}";;
    tests) run_tests ;;
    smoke) run_smoke ;;
    restart)
        stop
        start
        ;;
    build)
        run_tests
        docker build -t "$IMAGE" .
        ;;
    *) 
        echo "Usage: $0 {start|stop|restart|build|tests|smoke|eventslog|deliverlog}"
        echo "  smoke                        - run smoke-test.sh (MariaDB + Postgres end-to-end)"
        echo "  deliverlog [status] [limit]  - show deliveries filtered by status"
        echo "    Without args: lists possible status values"
        echo "    Examples:"
        echo "      $0 deliverlog sent"
        echo "      $0 deliverlog failed 10"
        exit 1
        ;;
esac

