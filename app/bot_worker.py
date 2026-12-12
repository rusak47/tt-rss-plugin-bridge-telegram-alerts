
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import html
import re

import psycopg
from psycopg.types.json import Jsonb


log = logging.getLogger("telegram-alerts")

DATABASE_URL = os.environ["DATABASE_URL"]
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
OWNER_UID = int(os.getenv("TTRSS_OWNER_UID", "1"))

BOT_API = f"https://api.telegram.org/bot{BOT_TOKEN}"


def telegram(method, data):
    request = urllib.request.Request(
        f"{BOT_API}/{method}",
        data=json.dumps(data).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    with urllib.request.urlopen(request, timeout=35) as response:
        result = json.loads(response.read().decode("utf-8"))

    if not result.get("ok"):
        raise RuntimeError(result.get("description", "Telegram API error"))

    return result["result"]


def send_message(chat_id, text):
    return telegram("sendMessage", {
        "chat_id": chat_id,
        "text": text[:4096],
        "disable_web_page_preview": False,
    })


def initialize_bot_schema():
    with psycopg.connect(DATABASE_URL) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                update_offset BIGINT NOT NULL DEFAULT 0
            );

            INSERT INTO bot_state (id, update_offset)
            VALUES (1, 0)
            ON CONFLICT (id) DO NOTHING;

            ALTER TABLE deliveries
                ADD COLUMN IF NOT EXISTS payload JSONB;

            ALTER TABLE deliveries
                ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0;

            ALTER TABLE deliveries
                ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ
                NOT NULL DEFAULT now();

            ALTER TABLE deliveries
                ADD COLUMN IF NOT EXISTS last_error TEXT;
        """)
    log.info("Bot and delivery schema is ready.")


def get_subscriber(chat_id):
    with psycopg.connect(DATABASE_URL) as conn:
        return conn.execute(
            "SELECT id FROM subscribers WHERE chat_id = %s AND active",
            (chat_id,),
        ).fetchone()


def handle_message(message):
    chat = message.get("chat", {})
    sender = message.get("from", {})
    chat_id = chat.get("id")

    if not chat_id or chat.get("type") != "private":
        return

    text = (message.get("text") or "").strip()
    if not text:
        return

    parts = text.split(maxsplit=1)
    command = parts[0].split("@")[0].lower()
    argument = parts[1].strip() if len(parts) > 1 else ""

    if command == "/start":
        with psycopg.connect(DATABASE_URL) as conn:
            conn.execute("""
                INSERT INTO subscribers (chat_id, username, first_name, active)
                VALUES (%s, %s, %s, TRUE)
                ON CONFLICT (chat_id) DO UPDATE SET
                    username = EXCLUDED.username,
                    first_name = EXCLUDED.first_name,
                    active = TRUE
            """, (
                chat_id,
                sender.get("username"),
                sender.get("first_name"),
            ))

        send_message(
            chat_id,
            "You're registered for TTRSS notifications.\n\n"
            "Commands:\n"
            "/labels - available labels\n"
            "/subscribe LABEL - subscribe to a label\n"
            "/unsubscribe LABEL - unsubscribe from a label\n"
            "/subscriptions - show your subscriptions\n"
            "/test - send a test message",
        )
        return

    subscriber = get_subscriber(chat_id)
    if not subscriber:
        send_message(chat_id, "Please send /start first.")
        return

    subscriber_id = subscriber[0]

    if command == "/labels":
        with psycopg.connect(DATABASE_URL) as conn:
            rows = conn.execute("""
                SELECT DISTINCT l.label
                FROM event_queue e
                CROSS JOIN LATERAL
                    jsonb_array_elements_text(e.payload->'labels') AS l(label)
                WHERE e.owner_uid = %s
                ORDER BY l.label
            """, (OWNER_UID,)).fetchall()

        if not rows:
            send_message(chat_id, "No labels have arrived from TTRSS yet.")
        else:
            send_message(
                chat_id,
                "Available labels:\n" + "\n".join(row[0] for row in rows),
            )
        return

    if command in ("/subscribe", "/unsubscribe"):
        if not argument:
            send_message(chat_id, f"Usage: {command} LABEL")
            return

        with psycopg.connect(DATABASE_URL) as conn:
            exists = conn.execute("""
                SELECT EXISTS (
                    SELECT 1
                    FROM event_queue e
                    CROSS JOIN LATERAL
                        jsonb_array_elements_text(e.payload->'labels') AS l(label)
                    WHERE e.owner_uid = %s AND l.label = %s
                )
            """, (OWNER_UID, argument)).fetchone()[0]

            if not exists:
                send_message(
                    chat_id,
                    "I haven't seen that label in TTRSS yet. "
                    "Use /labels to see available labels.",
                )
                return

            if command == "/subscribe":
                conn.execute("""
                    INSERT INTO subscriptions (subscriber_id, owner_uid, label)
                    VALUES (%s, %s, %s)
                    ON CONFLICT DO NOTHING
                """, (subscriber_id, OWNER_UID, argument))
                response = f"Subscribed to: {argument}"
            else:
                result = conn.execute("""
                    DELETE FROM subscriptions
                    WHERE subscriber_id = %s
                      AND owner_uid = %s
                      AND label = %s
                """, (subscriber_id, OWNER_UID, argument))
                response = (
                    f"Unsubscribed from: {argument}"
                    if result.rowcount
                    else f"You weren't subscribed to: {argument}"
                )

        send_message(chat_id, response)
        return

    if command == "/subscriptions":
        with psycopg.connect(DATABASE_URL) as conn:
            rows = conn.execute("""
                SELECT label
                FROM subscriptions
                WHERE subscriber_id = %s AND owner_uid = %s
                ORDER BY label
            """, (subscriber_id, OWNER_UID)).fetchall()

        send_message(
            chat_id,
            "Your subscriptions:\n" + "\n".join(row[0] for row in rows)
            if rows else "You haven't subscribed to any labels yet.",
        )
        return

    if command == "/test":
        send_message(chat_id, "Test message: Telegram delivery is working.")
        return

    send_message(chat_id, "Unknown command. Send /start to see the commands.")


def get_update_offset():
    with psycopg.connect(DATABASE_URL) as conn:
        return conn.execute(
            "SELECT update_offset FROM bot_state WHERE id = 1"
        ).fetchone()[0]


def save_update_offset(offset):
    with psycopg.connect(DATABASE_URL) as conn:
        conn.execute(
            "UPDATE bot_state SET update_offset = %s WHERE id = 1",
            (offset,),
        )


def bot_loop():
    offset = get_update_offset()
    log.info("Telegram bot polling started.")

    while True:
        try:
            updates = telegram("getUpdates", {
                "offset": offset,
                "timeout": 25,
                "allowed_updates": ["message"],
            })

            for update in updates:
                try:
                    message = update.get("message")
                    if message:
                        handle_message(message)
                except Exception:
                    log.exception("Failed to process Telegram update.")

                offset = update["update_id"] + 1
                save_update_offset(offset)

        except Exception:
            log.exception("Telegram polling failed.")
            time.sleep(5)


def process_one_event():
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute("""
            SELECT id, owner_uid, article_key, payload
            FROM event_queue
            WHERE status = 'pending'
            ORDER BY id
            LIMIT 1
            FOR UPDATE SKIP LOCKED
        """).fetchone()

        if not row:
            return False

        event_id, owner_uid, article_key, payload = row
        labels = sorted(set(
            str(label).strip()
            for label in payload.get("labels", [])
            if str(label).strip()
        ))

        if labels:
            subscribers = conn.execute("""
                SELECT s.id, array_agg(sub.label ORDER BY sub.label)
                FROM subscribers s
                JOIN subscriptions sub ON sub.subscriber_id = s.id
                WHERE s.active
                  AND sub.owner_uid = %s
                  AND sub.label = ANY(%s)
                GROUP BY s.id
            """, (owner_uid, labels)).fetchall()

            for subscriber_id, matching_labels in subscribers:
                conn.execute("""
                    INSERT INTO deliveries
                        (subscriber_id, owner_uid, article_key,
                         labels, payload)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (subscriber_id, owner_uid, article_key)
                    DO NOTHING
                """, (
                    subscriber_id,
                    owner_uid,
                    article_key,
                    matching_labels,
                    Jsonb(payload),
                ))

        conn.execute("""
            UPDATE event_queue
            SET status = 'processed', processed_at = now()
            WHERE id = %s
        """, (event_id,))

    log.info("Processed event %s.", event_id)
    return True



def format_notification(payload, labels):
    article = payload.get("article") or {}

    title = html.unescape(
        (article.get("title") or "").strip()
    )

    description = html.unescape(
        article.get("description") or ""
    )

    # Remove HTML tags if any remain.
    description = re.sub(r"<[^>]*>", " ", description)

    # Normalize whitespace and remove encoded line breaks.
    description = " ".join(description.split())[:500]

    link = (article.get("link") or "").strip()

    lines = []

    if title:
        lines.append(title)
        lines.append("")

    lines.append("Matching labels: " + ", ".join(labels))

    if description:
        lines.extend(["", description])

    if link:
        lines.extend(["", link])

    return "\n".join(lines)



def deliver_one():
    with psycopg.connect(DATABASE_URL) as conn:
        row = conn.execute("""
            SELECT d.id, s.chat_id, d.labels, d.payload
            FROM (
                SELECT id, subscriber_id, labels, payload
                FROM deliveries
                WHERE status = 'pending'
                  AND next_attempt_at <= now()
                ORDER BY id
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            ) d
            JOIN subscribers s ON s.id = d.subscriber_id
            WHERE s.active
        """).fetchone()

        if not row:
            return False

        delivery_id, chat_id, labels, payload = row

    try:
        send_message(
            chat_id,
            format_notification(payload, labels),
        )

        with psycopg.connect(DATABASE_URL) as conn:
            conn.execute("""
                UPDATE deliveries
                SET status = 'sent',
                    sent_at = now(),
                    last_error = NULL
                WHERE id = %s
            """, (delivery_id,))

        log.info("Delivered notification %s.", delivery_id)

    except Exception as exc:
        log.exception("Delivery %s failed.", delivery_id)

        with psycopg.connect(DATABASE_URL) as conn:
            conn.execute("""
                UPDATE deliveries
                SET attempts = attempts + 1,
                    next_attempt_at = now() + interval '60 seconds',
                    last_error = %s
                WHERE id = %s
            """, (str(exc)[:1000], delivery_id))

    return True


def worker_loop():
    log.info("Notification worker started.")

    while True:
        try:
            worked = process_one_event()
            worked = deliver_one() or worked

            if not worked:
                time.sleep(2)

        except Exception:
            log.exception("Notification worker error.")
            time.sleep(5)


def start_background_workers():
    initialize_bot_schema()

    import threading

    threading.Thread(target=bot_loop, daemon=True).start()
    threading.Thread(target=worker_loop, daemon=True).start()
