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
        docker build -t "$IMAGE" .

        docker run -d \
            --name "$CONTAINER" \
            --restart unless-stopped \
            --network "$NETWORK" \
            --env-file "$PWD/.env" \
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
    docker exec -it ttrss-db psql -U telegram_alerts -d telegram_alerts_plugin \
        -c "SELECT id, event_type, owner_uid, feed_id, article_key, status, created_at FROM event_queue ORDER BY id DESC LIMIT 10;"
}

case "${1:-}" in
    start) start ;;
    stop) stop ;;
    eventslog) eventslog ;;
    restart)
        stop
        start
        ;;
    build)
        docker build -t "$IMAGE" .
        ;;
    *)
        echo "Usage: $0 {start|stop|restart|build}"
        exit 1
        ;;
esac

