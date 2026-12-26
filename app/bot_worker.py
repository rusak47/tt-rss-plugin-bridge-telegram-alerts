
"""Telegram notification worker for TTRSS label-matched events.

The server exposes two background threads started by ``start_background_workers``:

* ``bot_loop``  — polls Telegram ``getUpdates`` and handles chat commands
* ``worker_loop`` — drains the ``event_queue`` and delivers notifications

Event processing flow
--------------------

1. TTRSS RSS-plugin publishes events into ``event_queue`` (status:
   ``pending``).
2. ``process_one_event`` claims the oldest ``pending`` event with
   ``FOR UPDATE SKIP LOCKED``. For each matching subscriber a row is
   inserted into ``deliveries`` (status: ``pending``) keyed by
   ``(subscriber_id, article_key)`` — duplicates are skipped
   via ``ON CONFLICT DO NOTHING``.
3. The event row is moved to ``processed`` status.

Delivery flow
-------------

1. ``deliver_one`` claims the oldest ``pending`` delivery whose
   ``next_attempt_at`` has elapsed.
2. The payload is formatted via ``format_notification`` and sent to the
   subscriber's chat. If the article carries an ``imgs`` array, a
   ``sendMediaGroup`` call bundles the photos (max 10) with the text as
   caption on the first image; otherwise a plain ``sendMessage`` is used.
3. Success → delivery status: ``sent``, ``sent_at`` set, ``last_error``
   cleared.
4. Failure → ``attempts`` incremented, ``next_attempt_at`` pushed back
   60 seconds, ``last_error`` recorded. The row stays ``pending`` and
   will be retried on the next pass.

Delivery statuses: ``pending`` → ``sent`` (terminal) or ``pending`` →
``pending`` (retried after backoff) on failure.
"""

import json
import logging
import os
import socket
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
import html
import re

import db as dbmod
import schema as schemamod

log = logging.getLogger("telegram-alerts")

DATABASE_URL = os.environ["DATABASE_URL"]
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]

BOT_API = f"https://api.telegram.org/bot{BOT_TOKEN}"


TG_RETRY_DELAY = 2  # seconds between retries
TG_MAX_RETRIES = 3


def get_distinct_labels(conn, owner_uid):
    """Fetch distinct label captions from cached_labels table."""
    return conn.execute(
        "SELECT caption FROM cached_labels WHERE owner_uid = %s ORDER BY caption",
        (owner_uid,),
    ).fetchall()


def telegram(method, data, retry_count=0):
    request = urllib.request.Request(
        f"{BOT_API}/{method}",
        data=json.dumps(data).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=35) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        if e.code == 429 and retry_count < TG_MAX_RETRIES:
            retry_after = 10  # safe default if body is unparseable
            try:
                resp = json.loads(body)
                retry_after = int(resp.get("parameters", {}).get("retry_after", retry_after))
            except (json.JSONDecodeError, KeyError, ValueError):
                pass
            log.warning("Telegram %s HTTP 429, retrying in %ds (attempt %d/%d)",
                        method, retry_after, retry_count + 1, TG_MAX_RETRIES)
            time.sleep(retry_after)
            return telegram(method, data, retry_count + 1)
        log.error("Telegram %s returned HTTP %d: %s", method, e.code, body[:500])
        raise RuntimeError(f"Telegram {method} HTTP {e.code}: {body[:500]}") from e
    except (urllib.error.URLError, socket.error, ConnectionResetError, OSError) as e:
        if retry_count < TG_MAX_RETRIES:
            log.warning("Telegram %s network error (attempt %d/%d): %s",
                        method, retry_count + 1, TG_MAX_RETRIES, e)
            time.sleep(TG_RETRY_DELAY)
            return telegram(method, data, retry_count + 1)
        log.error("Telegram %s failed after %d attempts: %s",
                  method, TG_MAX_RETRIES, e)
        raise

    if not result.get("ok"):
        raise RuntimeError(result.get("description", "Telegram API error"))

    return result["result"]


def send_message(chat_id, text):
    return telegram("sendMessage", {
        "chat_id": chat_id,
        "text": text[:4096],
        "disable_web_page_preview": False,
    })


def fetch_image(url, timeout=35):
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "Mozilla/5.0 (compatible; Telegram-Bot)")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def send_media_group(chat_id, photo_urls, caption=""):
    try:
        media = [{"type": "photo", "media": url} for url in photo_urls[:10]]
        if caption:
            media[0]["caption"] = caption[:1024]
        return telegram("sendMediaGroup", {
            "chat_id": chat_id,
            "media": json.dumps(media),
        })
    except RuntimeError as exc:
        if "WEBPAGE_CURL_FAILED" not in str(exc):
            raise

        # Telegram could not fetch the images itself. Fall back to
        # downloading them here and uploading as multipart files so
        # Telegram does not need outbound access to the image host.
        log.warning("sendMediaGroup by URL failed with WEBPAGE_CURL_FAILED, "
                    "falling back to upload for %d photos", len(photo_urls))
        return send_media_group_upload(chat_id, photo_urls, caption)


def send_media_group_upload(chat_id, photo_urls, caption=""):
    boundary = uuid.uuid4().hex
    parts = []

    media = []
    for i, url in enumerate(photo_urls[:10]):
        field = f"file{i}"
        data = fetch_image(url)
        media.append({"type": "photo", "media": f"attach://{field}"})
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field}"; filename="photo{i}.jpg"\r\n'
            f"Content-Type: image/jpeg\r\n\r\n".encode() + data + b"\r\n"
        )

    if caption:
        media[0]["caption"] = caption[:1024]

    media_field = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="chat_id"\r\n\r\n'
        + str(chat_id) + "\r\n"
    )
    parts.insert(0, media_field.encode())

    media_field = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="media"\r\n\r\n'
        + json.dumps(media) + "\r\n"
    )
    parts.insert(1, media_field.encode())
    parts.append(f"--{boundary}--\r\n".encode())

    body = b"".join(parts)
    req = urllib.request.Request(
        f"{BOT_API}/sendMediaGroup",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        log.error("sendMediaGroup (upload) returned HTTP %d: %s", e.code, body[:500])
        raise

    if not result.get("ok"):
        raise RuntimeError(result.get("description", "Telegram API error"))

    return result["result"]


def initialize_bot_schema():
    with dbmod.connect(DATABASE_URL) as conn:
        stmts = schemamod.schema_for(conn._driver)[1]
        for sql in stmts:
            conn.execute(sql)
    log.info("Bot and delivery schema is ready.")


def get_subscriber(chat_id):
    with dbmod.connect(DATABASE_URL) as conn:
        return conn.execute(
            "SELECT id FROM subscribers WHERE chat_id = %s AND active",
            (chat_id,),
        ).fetchone()


def get_bound_owner(subscriber_id):
    with dbmod.connect(DATABASE_URL) as conn:
        row = conn.execute(
            "SELECT owner_uid FROM subscribers WHERE id = %s",
            (subscriber_id,),
        ).fetchone()
    return row[0] if row else None


def link_required_msg(chat_id):
    return (
        "Please, link to bot from TTRSS settings first "
        "using your chat id: %s." % chat_id
    )

COMMANDS_HELP = (
    "/labels - available labels\n"
    "/subscribe LABEL - subscribe to a label\n"
    "/subscribe all - subscribe to all labels\n"
    "/unsubscribe LABEL - unsubscribe from a label\n"
    "/unsubscribe all - unsubscribe from all labels\n"
    "/subscriptions - show your subscriptions\n"
    "/unlink - unlink this chat from your TTRSS account\n"
    "/test - send a test message"
)

UNLINK_PENDING = {}  # subscriber_id -> chat_id


def handle_unlink_confirmation(message, subscriber_id):
    chat_id = message.get("chat", {}).get("id")
    text = (message.get("text") or "").strip().lower()

    if text == "yes":
        UNLINK_PENDING.pop(subscriber_id, None)
        owner_uid = get_bound_owner(subscriber_id)
        with dbmod.connect(DATABASE_URL) as conn:
            conn.execute("DELETE FROM subscribers WHERE id = %s", (subscriber_id,))
            if owner_uid is not None:
                conn.execute("DELETE FROM cached_labels WHERE owner_uid = %s", (owner_uid,))
            conn.commit()
        send_message(chat_id, "Unlinked. All your data has been removed. Send /start to register again.")
        return

    if text == "no":
        UNLINK_PENDING.pop(subscriber_id, None)
        send_message(chat_id, "Unlink cancelled.")
        return

    send_message(chat_id, "Please reply 'yes' to confirm unlink or 'no' to cancel.")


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
        for k in [k for k, v in UNLINK_PENDING.items() if v == chat_id]:
            del UNLINK_PENDING[k]

        subscriber = get_subscriber(chat_id)
        if not subscriber:
            with dbmod.connect(DATABASE_URL) as conn:
                if conn._driver == "postgres":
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
                else:
                    conn.execute("""
                        INSERT INTO subscribers (chat_id, username, first_name, active)
                        VALUES (%s, %s, %s, TRUE)
                        ON DUPLICATE KEY UPDATE
                            username = VALUES(username),
                            first_name = VALUES(first_name),
                            active = TRUE
                    """, (
                        chat_id,
                        sender.get("username"),
                        sender.get("first_name"),
                    ))
            subscriber = get_subscriber(chat_id)

        owner_uid = get_bound_owner(subscriber[0]) if subscriber else None
        first_name = sender.get("first_name") or sender.get("username") or "there"

        if owner_uid is not None:
            send_message(
                chat_id,
                "Hi, %s! You're already linked to TTRSS.\n\n%s" % (first_name, COMMANDS_HELP),
            )
        else:
            send_message(
                chat_id,
                "Hi, %s! You're registered for TTRSS notifications.\n\n%s" % (first_name, link_required_msg(chat_id)),
            )
        return

    subscriber = get_subscriber(chat_id)
    if not subscriber:
        send_message(chat_id, "Please send /start first.")
        return

    subscriber_id = subscriber[0]

    if subscriber_id in UNLINK_PENDING and UNLINK_PENDING[subscriber_id] == chat_id:
        handle_unlink_confirmation(message, subscriber_id)
        return

    if command == "/unlink":
        owner_uid = get_bound_owner(subscriber_id)
        if owner_uid is None:
            send_message(chat_id, link_required_msg(chat_id))
            return
        UNLINK_PENDING[subscriber_id] = chat_id
        send_message(
            chat_id,
            "WARNING: All your linked data will be wiped "
            "(subscriptions, deliveries, label bindings, owner link).\n"
            "Are you sure? Reply with 'yes' to confirm or 'no' to cancel.",
        )
        return

    if command == "/labels":
        owner_uid = get_bound_owner(subscriber_id)
        if owner_uid is None:
            send_message(chat_id, link_required_msg(chat_id))
            return

        with dbmod.connect(DATABASE_URL) as conn:
            rows = get_distinct_labels(conn, owner_uid)

        if not rows:
            send_message(chat_id, "No labels have arrived from TTRSS yet.")
        else:
            send_message(
                chat_id,
                "Available labels:\n" + "\n".join(row[0] for row in rows),
            )
        return

    if command in ("/subscribe", "/unsubscribe"):
        owner_uid = get_bound_owner(subscriber_id)
        if owner_uid is None:
            send_message(chat_id, link_required_msg(chat_id))
            return

        if argument.lower() == "all":
            if command == "/subscribe":
                with dbmod.connect(DATABASE_URL) as conn:
                    rows = get_distinct_labels(conn, owner_uid)
                    labels = [row[0] for row in rows]
                    for lbl in labels:
                        if conn._driver == "postgres":
                            conn.execute("""
                                INSERT INTO subscriptions (subscriber_id, label)
                                VALUES (%s, %s)
                                ON CONFLICT DO NOTHING
                            """, (subscriber_id, lbl))
                        else:
                            conn.execute("""
                                INSERT IGNORE INTO subscriptions (subscriber_id, label)
                                VALUES (%s, %s)
                            """, (subscriber_id, lbl))

                send_message(
                    chat_id,
                    f"Subscribed to all {len(labels)} labels:\n"
                    + "\n".join(labels) if labels
                    else "No labels available from TTRSS yet.",
                )
            else:
                with dbmod.connect(DATABASE_URL) as conn:
                    result = conn.execute("""
                        DELETE FROM subscriptions
                        WHERE subscriber_id = %s
                    """, (subscriber_id,))
                    count = result.rowcount

                send_message(
                    chat_id,
                    f"Unsubscribed from all {count} labels."
                    if count else "You weren't subscribed to any labels.",
                )
            return

        if not argument:
            send_message(chat_id, f"Usage: {command} LABEL or {command} all")
            return

        with dbmod.connect(DATABASE_URL) as conn:
            exists = get_distinct_labels(conn, owner_uid)
            exists = any(row[0] == argument for row in exists)

        if not exists:
            send_message(
                chat_id,
                "I haven't seen that label in TTRSS yet. "
                "Use /labels to see available labels.",
            )
            return

        with dbmod.connect(DATABASE_URL) as conn:
            if command == "/subscribe":
                if conn._driver == "postgres":
                    conn.execute("""
                        INSERT INTO subscriptions (subscriber_id, label)
                        VALUES (%s, %s)
                        ON CONFLICT DO NOTHING
                    """, (subscriber_id, argument))
                else:
                    conn.execute("""
                        INSERT IGNORE INTO subscriptions (subscriber_id, label)
                        VALUES (%s, %s)
                    """, (subscriber_id, argument))
                response = f"Subscribed to: {argument}"
            else:
                cur = conn.execute("""
                    DELETE FROM subscriptions
                    WHERE subscriber_id = %s
                      AND label = %s
                """, (subscriber_id, argument))
                response = (
                    f"Unsubscribed from: {argument}"
                    if cur.rowcount
                    else f"You weren't subscribed to: {argument}"
                )

        send_message(chat_id, response)
        return

    if command == "/subscriptions" or command == "/me":
        owner_uid = get_bound_owner(subscriber_id)
        if owner_uid is None:
            send_message(chat_id, link_required_msg(chat_id))
            return
        with dbmod.connect(DATABASE_URL) as conn:
            rows = conn.execute("""
                SELECT label
                FROM subscriptions
                WHERE subscriber_id = %s
                ORDER BY label
            """, (subscriber_id,)).fetchall()

        send_message(
            chat_id,
            "Your subscriptions:\n" + "\n".join(row[0] for row in rows)
            if rows else "You haven't subscribed to any labels yet.",
        )
        return

    if command == "/test":
        sample_images = [
            "https://picsum.photos/seed/telegram-alerts-1/800",
            "https://picsum.photos/seed/telegram-alerts-2/800",
        ]
        send_media_group(
            chat_id,
            sample_images,
            caption="Test message: Telegram delivery is working.\nhttps://example.com/item",
        )
        return

    send_message(chat_id, "Unknown command. Send /start to see the commands.")


def get_update_offset():
    with dbmod.connect(DATABASE_URL) as conn:
        return conn.execute(
            "SELECT update_offset FROM bot_state WHERE id = 1"
        ).fetchone()[0]


def save_update_offset(offset):
    with dbmod.connect(DATABASE_URL) as conn:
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
    with dbmod.connect(DATABASE_URL) as conn:
        if conn._driver == 'postgres':
            row = conn.execute("""
                SELECT id, owner_uid, article_key, payload
                FROM event_queue
                WHERE status = 'pending'
                ORDER BY id
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            """).fetchone()
        else:
            row = conn.execute("""
                SELECT id, owner_uid, article_key, payload
                FROM event_queue
                WHERE status = 'pending'
                ORDER BY id
                LIMIT 1
            """).fetchone()

        if not row:
            return False

        event_id, owner_uid, article_key, payload = row
        if isinstance(payload, str):
            payload = json.loads(payload)
        labels = sorted(set(
            str(label).strip()
            for label in payload.get("labels", [])
            if str(label).strip()
        ))

        for label in labels:
            if conn._driver == 'postgres':
                conn.execute(
                    """
                    INSERT INTO cached_labels (owner_uid, caption)
                    VALUES (%s, %s)
                    ON CONFLICT (owner_uid, caption) DO NOTHING
                    """,
                    (owner_uid, label),
                )
            else:
                conn.execute(
                    """
                    INSERT IGNORE INTO cached_labels (owner_uid, caption)
                    VALUES (%s, %s)
                    """,
                    (owner_uid, label),
                )

        if labels:
            if conn._driver == 'postgres':
                subscribers = conn.execute("""
                    SELECT s.id, array_agg(sub.label ORDER BY sub.label)
                    FROM subscribers s
                    JOIN subscriptions sub ON sub.subscriber_id = s.id
                    WHERE s.active
                      AND s.owner_uid = %s
                      AND sub.label = ANY(%s)
                    GROUP BY s.id
                """, (owner_uid, labels)).fetchall()
            else:
                subscribers = conn.execute("""
                    SELECT s.id, GROUP_CONCAT(sub.label ORDER BY sub.label SEPARATOR ',')
                    FROM subscribers s
                    JOIN subscriptions sub ON sub.subscriber_id = s.id
                    WHERE s.active
                      AND s.owner_uid = %s
                      AND sub.label IN ({})
                    GROUP BY s.id
                """.format(",".join(["%s"] * len(labels))),
                    (owner_uid, *labels)).fetchall()
                subscribers = [
                    (sub_id, [l for l in (ml or "").split(",") if l])
                    for sub_id, ml in subscribers
                ]

            for subscriber_id, matching_labels in subscribers:
                if conn._driver == 'postgres':
                    conn.execute("""
                        INSERT INTO deliveries
                            (subscriber_id, article_key,
                             labels, payload)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (subscriber_id, article_key)
                        DO NOTHING
                    """, (
                        subscriber_id,
                        article_key,
                        matching_labels,
                        dbmod.json_param(payload, conn._driver),
                    ))
                else:
                    conn.execute("""
                        INSERT INTO deliveries
                            (subscriber_id, article_key,
                             labels, payload)
                        VALUES (%s, %s, %s, %s)
                        ON DUPLICATE KEY UPDATE
                            labels = VALUES(labels)
                    """, (
                        subscriber_id,
                        article_key,
                        dbmod.json_param(matching_labels, conn._driver),
                        json.dumps(payload),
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

    # Normalize whitespace but preserve newlines.
    description = re.sub(r"[ \t]+", " ", description)
    description = re.sub(r"\n{3,}", "\n\n", description)[:500]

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
    with dbmod.connect(DATABASE_URL) as conn:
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
        if isinstance(payload, str):
            payload = json.loads(payload)
        if isinstance(labels, str):
            labels = json.loads(labels)

    try:
        text = format_notification(payload, labels)
        imgs = payload.get("article", {}).get("imgs") or []
        if imgs:
            send_media_group(chat_id, imgs, caption=text)
        else:
            send_message(chat_id, text)

        with dbmod.connect(DATABASE_URL) as conn:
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

        with dbmod.connect(DATABASE_URL) as conn:
            if conn._driver == 'postgres':
                conn.execute("""
                    UPDATE deliveries
                    SET attempts = attempts + 1,
                        next_attempt_at = now() + interval '60 seconds',
                        last_error = %s
                    WHERE id = %s
                """, (str(exc)[:1000], delivery_id))
            else:
                conn.execute("""
                    UPDATE deliveries
                    SET attempts = attempts + 1,
                        next_attempt_at = DATE_ADD(NOW(), INTERVAL 60 SECOND),
                        last_error = %s
                    WHERE id = %s
                """, (str(exc)[:1000], delivery_id))

    return True


def worker_loop():
    log.info("Notification worker started.")
    last_sent = 0.0

    while True:
        try:
            worked = process_one_event()
            worked = deliver_one() or worked

            if worked:
                # Telegram: 1 msg/sec per chat. Random 2-10s gap keeps well
                # under that while spreading sends so a backlogged queue
                # doesn't burst into a 429 storm.
                import random
                delay = random.uniform(2.0, 10.0)
                elapsed = time.monotonic() - last_sent
                if elapsed < delay:
                    time.sleep(delay - elapsed)
                last_sent = time.monotonic()
            else:
                time.sleep(2)

        except Exception:
            log.exception("Notification worker error.")
            time.sleep(5)


def start_background_workers():
    initialize_bot_schema()

    import threading

    threading.Thread(target=bot_loop, daemon=True).start()
    threading.Thread(target=worker_loop, daemon=True).start()
