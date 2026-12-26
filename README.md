# Telegram Alerts — TTRSS Backend

This is the backend/bridge for [ttrss-telegram-alerts](https://github.com/rusak47/ttrss-telegram-alerts).

The companion TTRSS plugin (linked above) is installed inside Tiny Tiny RSS and, whenever a feed entry or label event matches the user's rules, it pushes an HTTP event to this service. This repository provides:

- the HTTP event receiver (token-gated, IP allowlisted)
- the Telegram bot worker that actually delivers messages to chats
- the database layer, versioned schema, and migrations

## How it works

```
TTRSS plugin
   │  POST /events (Authorization: Bearer EVENT_TOKEN)
   ▼
Event receiver (app/server.py)
   │  IP allowlist + token check, stores row in event_queue
   ▼
event_queue table (Postgres or MariaDB)
   │  worker_loop claims pending rows with FOR UPDATE SKIP LOCKED
   ▼
Telegram bot worker (app/bot_worker.py)
   │  formats notification, retries with backoff on failure
   ▼
sendMessage / sendMediaGroup → the linked chat
```

Each Telegram chat is bound to exactly one TTRSS owner (`subscribers.owner_uid`). Binding happens through a `link` event that the plugin posts when the user completes the setup. Events for an owner that has no linked subscriber are rejected with `404`. The bot also exposes chat commands for managing subscriptions (`/labels`, `/subscribe [LABEL|all]`, `/unsubscribe [LABEL|all]`, `/subscriptions`, `/unlink`, `/test`, `/start`).

## Components

| File | Role |
|------|------|
| `app/server.py` | HTTP event receiver; TLS + allowlist + token gate; enqueues events |
| `app/bot_worker.py` | Telegram poller (chat commands) and delivery worker (`worker_loop`) |
| `app/schema.py` | Driver-specific schema DDL and the migration runner (`SCHEMA_VERSION = 3`) |
| `app/db.py` | `Database` wrapper over `psycopg` / `psycopg2` / `pymysql` |
| `app/pgshim.py` | `psycopg` v3-compatible shim used when only `psycopg2` is installed |
| `start-stop.sh` | Foreground process manager (reads `.env`, runs `python app/server.py`) |
| `docker-start-stop.sh` | Docker build/run wrapper, plus query helpers (`eventslog`, `deliverlog`, …) |
| `smoke-test.sh` | End-to-end smoke test that spins up MariaDB and Postgres containers and exercises the pipeline against each |
| `tests/` | `pytest` suite (`test_bot_worker.py`, `test_security_blacklist.py`) |
| `requirements.txt` | `psycopg[binary]==3.2.9`, `pymysql==1.1.2` |
| `Dockerfile` | `python:3.12-slim` image, installs `requirements.txt`, runs `app/server.py` on port `8080` |

## Configuration

The code reads only the following from the environment:

| Variable | Required | Used by | Purpose |
|---|---|---|---|
| `DATABASE_URL` | yes | `app/db.py`, `app/server.py`, `app/bot_worker.py` | DSN for Postgres (`postgresql://` / `postgres://`) or MariaDB/MySQL (`mysql://` / `mariadb://`) |
| `EVENT_TOKEN` | yes | `app/server.py` | Bearer token for `POST /events`; must be at least 32 chars |
| `TELEGRAM_BOT_TOKEN` | yes | `app/bot_worker.py` | Telegram Bot API token |
| `EVENT_ALLOWED_CIDRS` | yes unless `ALLOW_OPEN_ACCESS=1` | `app/server.py` | Comma-separated CIDRs of the plugin's source IPs; anything else is 404'd before hitting the DB |
| `EVENT_PRIVATE_KEY` | optional | `app/server.py` | If set (≥32 chars), the client must send it in `X-Event-Private-Key` |
| `ALLOW_OPEN_ACCESS` | optional | `app/server.py` | Setting it to `1` skips the "no allowlist" fail-closed check |
| `MAX_FAILED_AUTH` | optional (reserved) | `app/server.py` | Reserved; current default `1` |
| `PORT` | optional, default `8080` | `app/server.py` | Listener port |
| `TLS_PORTS` | optional, default `443,8443` | `app/server.py` | Comma-separated ports that must serve over TLS |
| `TLS_CERT_FILE` | optional, default `/app/certs/fullchain.pem` | `app/server.py` | Certificate path when `PORT ∈ TLS_PORTS` |
| `TLS_KEY_FILE` | optional, default `/app/certs/privkey.pem` | `app/server.py` | Private key path when `PORT ∈ TLS_PORTS` |

On startup the app validates that `EVENT_TOKEN` is long enough and that `EVENT_ALLOWED_CIDRS` is non-empty (or `ALLOW_OPEN_ACCESS=1`), and exits otherwise.

## Database

Postgres and MariaDB are both supported; the driver is inferred from the `DATABASE_URL` scheme (`psycopg`/`psycopg2` for Postgres, `pymysql` for MariaDB/MySQL).

On startup the service:

1. Creates every table with `CREATE TABLE IF NOT EXISTS` — safe on both fresh databases and existing ones.
2. Runs `migrate_schema` (`app/schema.py`) which is a no-op when the stored version is already ≥ `SCHEMA_VERSION` (3) and only applies column additions/renames when columns are actually missing (checked via `information_schema`), so re-running on a migrated database is safe.

## Running

### host Python

```
./start-stop.sh start | stop | restart | status | log [n]
./start-stop.sh eventslog [status] [limit]   # inspect event_queue
./start-stop.sh deliverlog [status] [limit]  # inspect deliveries
./start-stop.sh securitylog                 # inspect blocked_ips
./start-stop.sh unblock <ip>
./start-stop.sh listsubscribers
```

The script loads `.env` from the repo root (expects at minimum `DATABASE_URL`, `EVENT_TOKEN`, `TELEGRAM_BOT_TOKEN`), auto-installs the right driver, and runs `python3 -u app/server.py` under `nohup`.

### Docker

```
./docker-start-stop.sh start | stop | restart | build
./docker-start-stop.sh tests   # runs pytest in a throwaway python:3.12-slim container
./docker-start-stop.sh smoke   # runs ./smoke-test.sh
```

`start` builds `telegram-alerts:local` and runs it on the `ttrss-network` Docker network (the one your TTRSS instance is on), injecting `.env` via `--env-file`.

## Tests

- Unit/integration suite: `python -m pytest tests/` (or `./docker-start-stop.sh tests`).
- End-to-end smoke test: `./smoke-test.sh` — spins up throwaway MariaDB and Postgres containers, runs the server against each, drives the link/event/delivery path and the security checks (auth failure → 404 + IP block, path probing → 404 + block, dedup on `article_key`), then cleans up.

## Security

- **Token gate**: `POST /events` requires `Authorization: Bearer <EVENT_TOKEN>`; the comparison is `hmac.compare_digest`.
- **IP allowlist**: with `EVENT_ALLOWED_CIDRS` set, requests from outside the allowlist are 404'd before touching the database.
- **Fail-closed config**: the service refuses to start with an empty allowlist unless `ALLOW_OPEN_ACCESS=1`.
- **IP blocking**: a bad token or an unknown path inserts a 1-hour entry into `blocked_ips` (with optional permanent blocks via `blocked_until = NULL`); blocked IPs get 404 and are dropped.
- **One owner per chat**: `link` binds a chat to a TTRSS owner, and re-linking the same chat to a different owner is refused with `409` — there is no silent rebinding.
- **Per-IP and global connection caps**: the threaded HTTP server enforces `max_per_ip = 8` and `max_connections = 64` to prevent one client from monopolizing workers.

## Companion plugin

The TTRSS side of the bridge lives here: <https://github.com/rusak47/ttrss-telegram-alerts>
