#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

APP_DIR="app"
ENV_FILE="$PWD/.env"
PID_FILE="$PWD/.ta.pid"
LOG_DIR="$PWD/.logs"
LOG_FILE="$LOG_DIR/server.log"
PYTHON="python3"

load_env() {
    if [ ! -f "$ENV_FILE" ]; then
        echo "Missing $ENV_FILE" >&2
        echo "Expected: DATABASE_URL, EVENT_TOKEN, TELEGRAM_BOT_TOKEN" >&2
        exit 1
    fi
    set -a
    source "$ENV_FILE"
    set +a
}

is_running() {
    [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null
}

start() {
    if is_running; then
        echo "Already running (pid $(cat "$PID_FILE"))."
        return 0
    fi

    load_env

    if ! "$PYTHON" -c "import db" 2>/dev/null; then
        if [ "${DATABASE_URL%%:*}" = "mariadb" ] || [ "${DATABASE_URL%%:*}" = "mysql" ]; then
            "$PYTHON" -c "import pymysql" 2>/dev/null || {
                echo "Installing pymysql..."
                "$PYTHON" -m pip install --user pymysql
            }
        else
            "$PYTHON" -c "import psycopg" 2>/dev/null || {
                echo "Installing psycopg..."
                "$PYTHON" -m pip install --user "psycopg[binary]"
            }
        fi
    fi

    mkdir -p "$LOG_DIR"
    # nohup: survive SSH session close by ignoring SIGHUP
    nohup "$PYTHON" -u "$APP_DIR/server.py" >>"$LOG_FILE" 2>&1 &
    local pid=$!
    disown "$pid"
    echo "$pid" >"$PID_FILE"

    for _ in $(seq 1 30); do
        if kill -0 "$pid" 2>/dev/null; then
            echo "Started (pid ${pid}). Logs: ${LOG_FILE}"
            return 0
        fi
        sleep 1
    done

    echo "Failed to start. Check ${LOG_FILE}" >&2
    tail -20 "$LOG_FILE" >&2
    rm -f "$PID_FILE"
    return 1
}

stop() {
    if is_running; then
        local pid
        pid="$(cat "$PID_FILE")"
        kill "$pid" 2>/dev/null || true
        for _ in $(seq 1 10); do
            kill -0 "$pid" 2>/dev/null || break
            sleep 1
        done
        kill -9 "$pid" 2>/dev/null || true
        rm -f "$PID_FILE"
        echo "Stopped (pid ${pid})."
    else
        echo "Not running."
    fi
}

restart() {
    stop
    start
}

status() {
    if is_running; then
        echo "Running (pid $(cat "$PID_FILE"))."
    else
        echo "Not running."
    fi
}

tail_log() {
    local lines="${1:-50}"
    if [ -f "$LOG_FILE" ]; then
        tail -n "$lines" "$LOG_FILE"
    else
        echo "No log file yet ($LOG_FILE)."
    fi
}

urldecode() {
    local s="$1" out="" c hex i=0
    while [ $i -lt ${#s} ]; do
        c="${s:$i:1}"
        if [ "$c" = "%" ] && [ $((i+2)) -lt ${#s} ]; then
            hex="${s:$((i+1)):2}"
            if [[ "$hex" =~ ^[0-9A-Fa-f]{2}$ ]]; then
                printf -v c "\\x$hex"
                out+="$c"
                i=$((i+3))
                continue
            fi
        fi
        out+="$c"
        i=$((i+1))
    done
    printf '%s' "$out"
}

_run_query() {
    local query="$1"
    local scheme="${DATABASE_URL%%:*}"
    local rest="${DATABASE_URL#*://}"
    local authority="${rest%%/*}"
    local pathpart="${rest#*/}"
    local userinfo="${authority%@*}"
    local hostport="${authority##*@}"
    local user="${userinfo%%:*}"
    local pass="${userinfo#*:}"
    local host="${hostport%%:*}"
    local port="3306"
    [[ "$hostport" == *:* ]] && port="${hostport##*:}"
    local dbname="$pathpart"
    pass="$(urldecode "$pass")"
    if [[ "$scheme" == "postgres" || "$scheme" == "postgresql" ]]; then
        if ! command -v psql >/dev/null 2>&1; then
            echo "psql not found." >&2
            exit 1
        fi
        psql "postgresql://${user}:${pass}@${host}:${port}/${dbname}" -c "$query"
    elif [[ "$scheme" == "mysql" || "$scheme" == "mariadb" ]]; then
        if ! command -v mariadb >/dev/null 2>&1 && ! command -v mysql >/dev/null 2>&1; then
            echo "Neither mariadb nor mysql client found." >&2
            exit 1
        fi
        cli="mysql"
        command -v mariadb >/dev/null 2>&1 && cli="mariadb"
        "$cli" -h "$host" -P "$port" -u "$user" -p"$pass" "$dbname" -e "$query"
    else
        echo "Unsupported DATABASE_URL scheme: $scheme" >&2
        exit 1
    fi
}

eventslog() {
    local status="${1:-}"
    local limit="${2:-}"
    load_env
    local json_labels
    if [[ "$DATABASE_URL" == postgres* ]]; then
        json_labels="payload->'labels' as labels"
    else
        json_labels="JSON_EXTRACT(payload, '$.labels') as labels"
    fi
    local query="SELECT id, event_type, $json_labels, owner_uid, feed_id, article_key, status, created_at FROM event_queue ORDER BY id DESC"
    if [[ -n "$status" && "$status" != "any" ]]; then
        query="SELECT id, event_type, $json_labels, owner_uid, feed_id, article_key, status, created_at FROM event_queue WHERE status = '${status}' ORDER BY id DESC"
    fi
    if [[ -n "$limit" ]]; then
        query="${query} LIMIT ${limit};"
    else
        query="${query};"
    fi
    _run_query "$query"
}

deliverlog() {
    local status="${1:-}"
    local limit="${2:-}"
    load_env
    local query="SELECT id, article_key, labels, status, attempts, next_attempt_at, last_error FROM deliveries ORDER BY id DESC"
    if [[ -n "$status" && "$status" != "any" ]]; then
        query="SELECT id, article_key, labels, status, attempts, next_attempt_at, last_error FROM deliveries WHERE status = '${status}' ORDER BY id DESC"
    fi
    if [[ -n "$limit" ]]; then
        query="${query} LIMIT ${limit};"
    else
        query="${query};"
    fi
    _run_query "$query"
}

securitylog() {
    load_env
    local query="SELECT ip, failed_attempts, blocked_until FROM blocked_ips ORDER BY failed_attempts DESC, ip;"
    _run_query "$query"
}

unblock() {
    local target="$1"
    if [[ -z "$target" ]]; then
        echo "Usage: $0 unblock <ip or cidr>" >&2
        exit 1
    fi
    load_env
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
    _run_query "$query"
    echo "Unblocked: $target"
}

listsubscribers(){
    load_env
    local query="Select * FROM subscribers;"
    _run_query "$query"
}

case "${1:-}" in
    start) start ;;
    stop) stop ;;
    restart) restart ;;
    status) status ;;
    log) tail_log "${2:-50}" ;;
    eventslog) eventslog "${2:-}" "${3:-}" ;;
    deliverlog) deliverlog "${2:-}" "${3:-}" ;;
    securitylog) securitylog ;;
    unblock) unblock "${2:-}" ;;
    listsubscribers) listsubscribers ;;
    *)
        echo "Usage: $0 {start|stop|restart|status|log|eventslog|deliverlog|securitylog|unblock <ip|cidr>}"
        echo "  start    - start app/server.py via Python (reads .env)"
        echo "  stop     - stop the running process"
        echo "  restart  - stop then start"
        echo "  status   - show running state / pid"
        echo "  log [n]  - tail the server log (default 50 lines)"
        echo "  eventslog [status] [limit] - event queue (calls psql or mariadb based on DATABASE_URL)"
        echo "  deliverlog [status] [limit] - deliveries (calls psql or mariadb based on DATABASE_URL)"
        echo "  securitylog - query blocked_ips table (calls psql or mariadb based on DATABASE_URL)"
        echo "  unblock <ip|cidr> - remove IP/CIDR from blocked_ips (pass ip or cidr explicitly)"
        exit 1
        ;;
esac
