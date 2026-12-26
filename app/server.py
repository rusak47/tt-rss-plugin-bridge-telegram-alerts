import hmac
import ipaddress
import json
import logging
import os
import socket
import socketserver
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import db as dbmod
import schema as schemamod

try:
    import psycopg  # noqa: F401  (bot_worker fallback shim)
except ImportError:
    import pgshim  # noqa: F401  (psycopg2 fallback: provides psycopg module)

from bot_worker import start_background_workers, send_message, COMMANDS_HELP


log = logging.getLogger("telegram-alerts")


HOST = "0.0.0.0"
PORT = int(os.getenv("PORT", "8080"))

# Ports that must be served over TLS (comma-separated).
TLS_PORTS = {
    int(p) for p in os.getenv("TLS_PORTS", "443,8443").split(",") if p.strip()
}
TLS_CERT_FILE = os.getenv("TLS_CERT_FILE", "/app/certs/fullchain.pem")
TLS_KEY_FILE = os.getenv("TLS_KEY_FILE", "/app/certs/privkey.pem")

DATABASE_URL = os.environ["DATABASE_URL"]
EVENT_TOKEN = os.environ["EVENT_TOKEN"]

MAX_FAILED_AUTH = int(os.getenv("MAX_FAILED_AUTH", "1"))  # reserved
EVENT_ALLOWED_CIDRS = os.getenv("EVENT_ALLOWED_CIDRS", "")
EVENT_PRIVATE_KEY = os.getenv("EVENT_PRIVATE_KEY", "")

try:
    ALLOWED_NETS = [
        ipaddress.ip_network(p.strip(), strict=False)
        for p in EVENT_ALLOWED_CIDRS.split(",") if p.strip()
    ]
except ValueError as exc:
    sys.exit("EVENT_ALLOWED_CIDRS is invalid: %s" % exc)

def build_ssl_context():
    """Return an SSLContext, or raise RuntimeError with a readable reason."""
    for label, path in (("certificate", TLS_CERT_FILE),
                        ("private key", TLS_KEY_FILE)):
        if not os.path.isfile(path):
            raise RuntimeError("%s not found: %s" % (label, path))
        if not os.access(path, os.R_OK):
            raise RuntimeError("%s not readable: %s" % (label, path))

    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.options |= ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1
    try:
        ctx.load_cert_chain(TLS_CERT_FILE, TLS_KEY_FILE)
    except (ssl.SSLError, OSError) as exc:
        raise RuntimeError(
            "cannot load certificate/key (%s, %s): %s"
            % (TLS_CERT_FILE, TLS_KEY_FILE, exc)
        )
    return ctx

def _is_whitelisted(client_ip):
    """Check if IP is in EVENT_ALLOWED_CIDRS."""
    if not ALLOWED_NETS:
        return False
    try:
        ip = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    return any(ip in net for net in ALLOWED_NETS)


def _block_ip_temp(conn, client_ip, seconds=3600):
    """Temporary block with expiry."""
    from datetime import datetime, timezone, timedelta
    if conn._driver == "postgres":
        blocked_until = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    else:
        blocked_until = datetime.utcnow() + timedelta(seconds=seconds)
    if conn._driver == "postgres":
        conn.execute(
            """
            INSERT INTO blocked_ips (ip, failed_attempts, blocked_until)
            VALUES (%s, 0, %s)
            ON CONFLICT (ip) DO UPDATE
                SET blocked_until = EXCLUDED.blocked_until
            """,
            (client_ip, blocked_until),
        )
    else:
        conn.execute(
            """
            INSERT INTO blocked_ips (ip, failed_attempts, blocked_until)
            VALUES (%s, 0, %s)
            ON DUPLICATE KEY UPDATE
                blocked_until = VALUES(blocked_until)
            """,
            (client_ip, blocked_until),
        )


def _is_blocked(conn, client_ip):
    """Row in blocked_ips = blocked.

    blocked_until NULL = blocked forever.
    blocked_until set = temporarily blocked until that time, then unblocked.
    """
    row = conn.execute(
        "SELECT blocked_until FROM blocked_ips WHERE ip=%s",
        (client_ip,),
    ).fetchone()
    if not row:
        return False
    blocked_until = row[0]
    if blocked_until is None:
        return True  # permanent
    from datetime import datetime, timezone
    if conn._driver == "postgres":
        now = datetime.now(timezone.utc)
    else:
        now = datetime.utcnow()
    if blocked_until > now:
        return True  # still within temporary block
    # Temp block expired: remove row
    conn.execute("DELETE FROM blocked_ips WHERE ip=%s", (client_ip,))
    conn.commit()
    return False


def _block_ip_permanent(conn, client_ip):
    """Permanent block: row with blocked_until=NULL = forever."""
    if conn._driver == "postgres":
        conn.execute(
            """
            INSERT INTO blocked_ips (ip, failed_attempts, blocked_until)
            VALUES (%s, 0, NULL)
            ON CONFLICT (ip) DO UPDATE
                SET blocked_until = NULL
            """,
            (client_ip,),
        )
    else:
        conn.execute(
            """
            INSERT INTO blocked_ips (ip, failed_attempts, blocked_until)
            VALUES (%s, 0, NULL)
            ON DUPLICATE KEY UPDATE
                blocked_until = NULL
            """,
            (client_ip,),
        )


def initialize_database():
    with dbmod.connect(DATABASE_URL) as conn:
        stmts = schemamod.schema_for(conn._driver)[0]
        for sql in stmts:
            conn.execute(sql)
        schemamod.migrate_schema(conn, conn._driver)
    log.info("Database schema is ready (version=%s).", schemamod.SCHEMA_VERSION)

def _eq(a, b):
    return hmac.compare_digest(a.encode("utf-8", "replace"), b.encode("utf-8", "replace"))

class Handler(BaseHTTPRequestHandler):
    timeout = 10  # per-operation timeout (slow-client guard)
    CONNECTION_DEADLINE = 15  # total seconds: handshake + headers + body + response

    def setup(self):
        self._timer = threading.Timer(self.CONNECTION_DEADLINE, self._abort)
        self._timer.daemon = True
        self._timer.start()
        try:
            if isinstance(self.request, ssl.SSLSocket):
                self.request.settimeout(self.timeout)
                try:
                    self.request.do_handshake()
                except OSError as exc:
                    raise ConnectionAbortedError(
                        "TLS handshake failed: %s" % exc)
            super().setup()
        except BaseException:
            self._timer.cancel()       # finish() is not called if setup() raises
            raise

    def finish(self):
        try:
            super().finish()
        finally:
            self._timer.cancel()

    def _abort(self):
        try:
            # Plain socket shutdown. SSLSocket.shutdown() would also discard
            # the TLS object while another thread is still reading from it.
            socket.socket.shutdown(self.request, socket.SHUT_RDWR)
        except OSError:
            pass

    def _allowlisted_or_404(self):
        # Fail fast, Without touching database and spamming log.
        if not EVENT_ALLOWED_CIDRS or _is_whitelisted(self.client_address[0]):
            return True
        self.respond(404, {"error": "not found"}) 
        return False

    def send_error(self, code, message=None, explain=None):
        self.respond(404, {"error": "not found"})

    # Cloak server identity
    def version_string(self):
        return "Dummy Server"
    
    def respond(self, status, body):
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        client_ip = self.client_address[0]
        if not self._allowlisted_or_404():
            return

        if self.path == "/health":
            try:
                conn = dbmod.connect(DATABASE_URL)
                try:
                    conn.execute("SELECT 1")
                finally:
                    conn.close()
                self.respond(200, {"status": "ok", "database": "ok"})
            except Exception:
                self.respond(503, {"status": "error", "database": "unavailable"})
            return

        # Any other GET path: 404, no blocking (allowlist + token gate keep us safe).
        self.respond(404, {"error": "not found"})

    def _enforce_security(self):
        client_ip = self.client_address[0]

        # B. Private key header
        if EVENT_PRIVATE_KEY:
            supplied_key = self.headers.get("X-Event-Private-Key", "")
            if not _eq(supplied_key, EVENT_PRIVATE_KEY):
                self.respond(404, {"error": "not found"})
                return False

        # C. Blocked IP check
        try:
            with dbmod.connect(DATABASE_URL) as conn:
                if _is_blocked(conn, client_ip):
                    self.respond(404, {"error": "not found"})
                    return False
        except Exception as exc:
            log.warning("Could not check blocked IPs: %s", exc)
            self.respond(404, {"error": "not found"})
            return False

        return True

    def do_POST(self):
        client_ip = self.client_address[0]
        if not self._allowlisted_or_404():
            return

        if self.path != "/events":
            self.respond(404, {"error": "not found"})
            return

        if not self._enforce_security():
            return

        supplied_token = self.headers.get("Authorization", "")
        expected_token = f"Bearer {EVENT_TOKEN}"
        client_ip = self.client_address[0]

        if not _eq(supplied_token, expected_token):
            try:
                with dbmod.connect(DATABASE_URL) as conn:
                    if _is_blocked(conn, client_ip):
                        self.respond(404, {"error": "not found"})
                        return
                    # Temp block on auth failure for all allowlisted senders;
                    # permanent blocks only hurt your own sender (fail-closed).
                    _block_ip_temp(conn, client_ip, seconds=3600)
            except Exception as exc:
                log.warning("Could not record temp block: %s", exc)
            self.respond(404, {"error": "not found"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 1_000_000:
                self.respond(413, {"error": "invalid payload size"})
                return

            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                self.respond(400, {"error": "payload must be a JSON object"})
                return
        except (ValueError, RecursionError):
            self.respond(400, {"error": "invalid JSON"})
            return

        event_type = payload.get("event")

        if event_type == "link":
            self._handle_link(payload)
            return

        if event_type == "labels_sync":
            self._handle_labels_sync(payload)
            return

        article = payload.get("article")
        labels = payload.get("labels")

        if event_type != "article_labels_matched":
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

            with dbmod.connect(DATABASE_URL) as conn:
                sub = conn.execute(
                    "SELECT 1 FROM subscribers WHERE owner_uid = %s LIMIT 1", (owner_uid,)).fetchone()
                if not sub:
                    self.respond(404, {"error": "not found"})
                    return
                conn.execute(
                    """
                    INSERT INTO event_queue
                        (event_type, owner_uid, feed_id, article_key, payload)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (
                        payload["event"],
                        owner_uid,
                        feed_id,
                        str(article_key),
                        dbmod.json_param(payload, conn._driver),
                    ),
                )
                event_id = conn.execute("SELECT LAST_INSERT_ID()").fetchone()[0] \
                    if conn._driver == 'mysql' else conn.execute(
                        "SELECT LASTVAL()").fetchone()[0]

            log.info("Event stored: id=%s labels=%s", event_id, clean_labels)
            self.respond(202, {"accepted": True, "event_id": event_id})

        except (KeyError, TypeError, ValueError) as exc:
            self.respond(400, {"error": str(exc)})
        except Exception as exc:
            log.exception("Event storage failed: %s", exc)
            self.respond(500, {"error": "event storage failed"})

    def _handle_link(self, payload):
        if not isinstance(payload, dict):
            self.respond(400, {"error": "payload must be a JSON object"})
            return
        if "chat_id" not in payload or "owner_uid" not in payload:
            self.respond(400, {"error": "link requires chat_id and owner_uid"})
            return
        try:
            chat_id = int(payload["chat_id"])
            owner_uid = int(payload["owner_uid"])
        except (TypeError, ValueError):
            self.respond(400, {"error": "chat_id and owner_uid must be integers"})
            return

        with dbmod.connect(DATABASE_URL) as conn:
            row = conn.execute(
                "SELECT owner_uid FROM subscribers WHERE chat_id = %s AND active",
                (chat_id,),
            ).fetchone()
            if not row:
                self.respond(404, {"error": "not found"})
                return
            if row[0] is not None:
                self.respond(409, {"error": "already linked"})
                return
            cur = conn.execute(
                "UPDATE subscribers SET owner_uid = %s WHERE chat_id = %s AND owner_uid IS NULL",
                (owner_uid, chat_id),
            )
            if cur.rowcount == 0:
                self.respond(409, {"error": "already linked"})
                return
            conn.commit()

        try:
            send_message(
                chat_id,
                "Congrats, TTRSS account is successfully linked!\n\n"
                "Commands:\n" + COMMANDS_HELP,
            )
        except Exception:
            log.exception("Failed to send link confirmation to %s", chat_id)

        self.respond(202, {"accepted": True})

    def _handle_labels_sync(self, payload):
        """Handle labels_sync event directly — no queue."""
        if "owner_uid" not in payload:
            self.respond(400, {"error": "labels_sync requires owner_uid"})
            return
        if "available_labels" not in payload:
            self.respond(400, {"error": "labels_sync requires available_labels"})
            return
        available_labels = payload["available_labels"]
        if not isinstance(available_labels, list):
            self.respond(400, {"error": "available_labels must be an array"})
            return
        try:
            owner_uid = int(payload["owner_uid"])
            import re
            with dbmod.connect(DATABASE_URL) as conn:
                sub = conn.execute(
                    "SELECT 1 FROM subscribers WHERE owner_uid = %s LIMIT 1", (owner_uid,)).fetchone()
                if not sub:
                    self.respond(404, {"error": "not found"})
                    return
                conn.execute("DELETE FROM cached_labels WHERE owner_uid = %s", (owner_uid,))
                for item in available_labels:
                    item = str(item).strip()
                    if not item:
                        continue
                    label_id = re.search(r"'id':\s*(\d+)", item)
                    caption = re.search(r"'caption':\s*'([^']*)'", item)
                    fg_color = re.search(r"'fg_color':\s*'([^']*)'", item)
                    bg_color = re.search(r"'bg_color':\s*'([^']*)'", item)
                    if label_id and caption:
                        conn.execute(
                            """
                            INSERT INTO cached_labels (owner_uid, label_id, caption, fg_color, bg_color)
                            VALUES (%s, %s, %s, %s, %s)
                            """,
                            (owner_uid, int(label_id.group(1)), caption.group(1),
                             fg_color.group(1) if fg_color else '',
                             bg_color.group(1) if bg_color else ''),
                        )
            log.info("labels_sync: owner_uid=%s, labels=%d", owner_uid, len(available_labels))
            self.respond(202, {"accepted": True})
        except (KeyError, TypeError, ValueError) as exc:
            self.respond(400, {"error": str(exc)})
        except Exception as exc:
            log.exception("labels_sync failed: %s", exc)
            self.respond(500, {"error": "labels sync failed"})

    def log_message(self, fmt, *args):
        msg = fmt % args
        msg = "".join(c if c.isprintable() else "\\x%02x" % ord(c) for c in msg)
        log.info("%s - %s", self.address_string(), msg)


class ThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    max_connections = 64
    max_per_ip = 8

    def __init__(self, server_address, handler_class, ssl_context=None):
        self.ssl_context = ssl_context
        self._slots = threading.BoundedSemaphore(self.max_connections)
        self._lock = threading.Lock()
        self._per_ip = {}
        super().__init__(server_address, handler_class)

    def process_request(self, request, client_address):
        ip = client_address[0]
        # Drop non-allowlisted IPs before any thread, TLS handshake, or DB work.
        if EVENT_ALLOWED_CIDRS and not _is_whitelisted(ip):
            self.shutdown_request(request)
            return
        # Per-IP cap: stop a single slow client from holding all slots.
        with self._lock:
            count = self._per_ip.get(ip, 0)
            if count >= self.max_per_ip:
                log.warning("Connection from %s dropped: per-IP cap reached", ip)
                self.shutdown_request(request)
                return
            self._per_ip[ip] = count + 1
        if not self._slots.acquire(False):
            with self._lock:
                self._per_ip[ip] -= 1
                if self._per_ip[ip] <= 0:
                    del self._per_ip[ip]
            log.warning("Connection from %s dropped: global cap reached", ip)
            self.shutdown_request(request)   # full: drop instead of queueing
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            # Thread start failed; release the slot and per-IP counter.
            self._slots.release()
            with self._lock:
                self._per_ip[ip] -= 1
                if self._per_ip[ip] <= 0:
                    del self._per_ip[ip]
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()
            with self._lock:
                ip = client_address[0]
                self._per_ip[ip] -= 1
                if self._per_ip[ip] <= 0:
                    del self._per_ip[ip]

    def get_request(self):
        sock, addr = super().get_request()
        if self.ssl_context is not None:
            # Handshake is deferred to Handler.setup() (worker thread), so a
            # slow or silent client can't block the accept loop.
            sock = self.ssl_context.wrap_socket(
                sock, server_side=True, do_handshake_on_connect=False)
        return sock, addr

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ssl.SSLError, ConnectionError, socket.timeout)):
            log.info("Connection from %s dropped: %s", client_address[0], exc)
        else:
            super().handle_error(request, client_address)


def validate_config():
    problems = []
    if len(EVENT_TOKEN) < 32:
        problems.append("EVENT_TOKEN must be at least 32 characters")
    if not EVENT_ALLOWED_CIDRS.strip() and os.getenv("ALLOW_OPEN_ACCESS") != "1":
        problems.append("EVENT_ALLOWED_CIDRS is empty (set ALLOW_OPEN_ACCESS=1 to override)")
    if EVENT_PRIVATE_KEY and len(EVENT_PRIVATE_KEY) < 32:
        problems.append("EVENT_PRIVATE_KEY is shorter than 32 characters")
    for p in problems:
        log.error("Config: %s", p)
    if problems:
        sys.exit(1)

if __name__ == "__main__":
    import signal

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    validate_config()

    ssl_ctx = None
    if PORT in TLS_PORTS:
        try:
            ssl_ctx = build_ssl_context()
        except RuntimeError as exc:
            log.error("Port %s is configured as a TLS port, but %s", PORT, exc)
            sys.exit(1)

    initialize_database()
    start_background_workers()

    server = ThreadingHTTPServer((HOST, PORT), Handler, ssl_context=ssl_ctx)
    if ssl_ctx is not None:
        def _reload_tls(signum, frame):
            try:
                server.ssl_context = build_ssl_context()
                log.warning("TLS certificate reloaded.")
            except RuntimeError as exc:
                log.error("TLS reload failed, keeping old certificate: %s", exc)
        signal.signal(signal.SIGHUP, _reload_tls)

    log.info("Event receiver listening on port %s (%s).", PORT, "TLS" if ssl_ctx else "plain HTTP")
    server.serve_forever()

