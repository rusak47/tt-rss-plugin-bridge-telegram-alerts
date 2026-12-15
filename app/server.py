import hmac
import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from bot_worker import start_background_workers

import psycopg
from psycopg.types.json import Jsonb


log = logging.getLogger("telegram-alerts")


HOST = "0.0.0.0"
PORT = int(os.getenv("PORT", "8080"))

DATABASE_URL = os.environ["DATABASE_URL"]
EVENT_TOKEN = os.environ["EVENT_TOKEN"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS event_queue (
    id BIGSERIAL PRIMARY KEY,
    event_type TEXT NOT NULL,
    owner_uid INTEGER NOT NULL,
    feed_id INTEGER NOT NULL,
    article_key TEXT NOT NULL,
    payload JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    processed_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS event_queue_pending_idx
    ON event_queue (status, created_at);

CREATE TABLE IF NOT EXISTS subscribers (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT UNIQUE NOT NULL,
    username TEXT,
    first_name TEXT,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS subscriptions (
    subscriber_id BIGINT NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
    owner_uid INTEGER NOT NULL,
    label TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (subscriber_id, owner_uid, label)
);

CREATE TABLE IF NOT EXISTS deliveries (
    id BIGSERIAL PRIMARY KEY,
    subscriber_id BIGINT NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
    owner_uid INTEGER NOT NULL,
    article_key TEXT NOT NULL,
    labels TEXT[] NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at TIMESTAMPTZ,
    UNIQUE (subscriber_id, owner_uid, article_key)
);
"""


def initialize_database():
    with psycopg.connect(DATABASE_URL) as conn:
        conn.execute(SCHEMA)
    log.info("Database schema is ready.")


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, body):
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            try:
                with psycopg.connect(DATABASE_URL) as conn:
                    conn.execute("SELECT 1")
                self.respond(200, {"status": "ok", "database": "ok"})
            except Exception:
                self.respond(503, {"status": "error", "database": "unavailable"})
            return

        self.respond(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/events":
            self.respond(404, {"error": "not found"})
            return

        supplied_token = self.headers.get("Authorization", "")
        expected_token = f"Bearer {EVENT_TOKEN}"

        if not hmac.compare_digest(supplied_token, expected_token):
            self.respond(401, {"error": "unauthorized"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 1_000_000:
                self.respond(413, {"error": "invalid payload size"})
                return

            payload = json.loads(self.rfile.read(length))
        except (ValueError, json.JSONDecodeError):
            self.respond(400, {"error": "invalid JSON"})
            return

        article = payload.get("article")
        labels = payload.get("labels")

        if payload.get("event") != "article_labels_matched":
            self.respond(400, {"error": "invalid event type"})
            return

        if not isinstance(article, dict):
            self.respond(400, {"error": "article must be an object"})
            return

        if not isinstance(labels, list):
            self.respond(400, {"error": "labels must be an array"})
            return

        if not labels:
            self.respond(400, {"error": "labels array is empty"})
            return

        try:
            owner_uid = int(payload["owner_uid"])
            feed_id = int(payload["feed_id"])
            article_key = article.get("guid_hashed") or article.get("guid")

            if not article_key:
                raise ValueError("article has no stable identifier")

            clean_labels = sorted({
                str(label).strip()
                for label in labels
                if str(label).strip()
            })

            if not clean_labels:
                raise ValueError("event has no valid labels")

            with psycopg.connect(DATABASE_URL) as conn:
                row = conn.execute(
                    """
                    INSERT INTO event_queue
                        (event_type, owner_uid, feed_id, article_key, payload)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        payload["event"],
                        owner_uid,
                        feed_id,
                        str(article_key),
                        Jsonb(payload),
                    ),
                ).fetchone()

            log.info("Event stored: id=%s labels=%s", row[0], clean_labels)
            self.respond(202, {"accepted": True, "event_id": row[0]})

        except (KeyError, TypeError, ValueError) as exc:
            self.respond(400, {"error": str(exc)})
        except Exception as exc:
            log.exception("Event storage failed: %s", exc)
            self.respond(500, {"error": "event storage failed"})

    def log_message(self, fmt, *args):
        log.info("%s - %s", self.address_string(), fmt % args)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    initialize_database()
    start_background_workers()

    log.info("Event receiver listening on port %s.", PORT)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()