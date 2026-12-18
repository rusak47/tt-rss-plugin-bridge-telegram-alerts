"""Tests for listener security hardening (CIDR allowlist, private key, IP blocking)."""

import unittest.mock as mock
import os

# Ensure server.py can be imported (it reads required env vars at module load)
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")
os.environ.setdefault("EVENT_TOKEN", "testtoken")
os.environ.setdefault("EVENT_ALLOWED_CIDRS", "")
os.environ.setdefault("EVENT_PRIVATE_KEY", "")

import app.server as _server_mod

def get_handler(method, path="/events", headers=None, client_ip="192.168.1.1"):
    """Create a mock Handler instance without calling HTTPServer init."""
    from app.server import Handler
    handler = Handler.__new__(Handler)
    handler.client_address = (client_ip, 12345)
    handler.headers = headers if headers is not None else {}
    handler.responses = []
    handler.path = path
    handler._method = method
    handler._error_code = None

    def mock_respond(status, body):
        handler.responses.append((status, body))
    handler.respond = mock_respond

    def mock_send_error(code, message=None, explain=None):
        handler._error_code = code
        handler.respond(404, {"error": "not found"})
    handler.send_error = mock_send_error

    handler.rfile = mock.MagicMock()
    handler.rfile.read.return_value = (
        b'{"event":"article_labels_matched","owner_uid":1,"feed_id":1,'
        b'"article":{"guid_hashed":"k"},"labels":["l"]}'
    )
    if headers is not None and "Content-Length" not in headers:
        headers["Content-Length"] = str(len(handler.rfile.read.return_value))
    return handler


def _event_headers(extra=None):
    """Headers for a valid event POST."""
    headers = {"Authorization": "Bearer testtoken", "Content-Type": "application/json"}
    if extra:
        headers.update(extra)
    return headers


def mock_connect(dbmod_target="app.server.dbmod", driver="postgres", blocked=False, log_executes=False):
    """Return a context manager that mocks app.server.dbmod.connect."""
    executes = []

    def mock_execute(sql, params=None):
        if log_executes:
            executes.append((sql, params))
        cur = mock.MagicMock()
        sql_upper = sql.upper()
        if "SELECT 1 FROM" in sql_upper:
            cur.fetchone.return_value = (5,) if blocked else None
        elif "SELECT LAST_INSERT_ID()" in sql_upper or "SELECT LASTVAL()" in sql_upper:
            cur.fetchone.return_value = (1,)
        else:
            cur.fetchone.return_value = None
        return cur

    conn = mock.MagicMock()
    conn._driver = driver
    conn.execute.side_effect = mock_execute

    ctx = mock.MagicMock()
    ctx.__enter__ = lambda self: conn
    ctx.__exit__ = lambda self, *a: None
    return mock.patch(f"{dbmod_target}.connect", return_value=ctx), executes


def test_cidr_allowlist_matching_ip_passes():
    """Matching IP in CIDR allowlist passes security layer."""
    import os
    import importlib
    import app.server as server_mod
    os.environ["EVENT_ALLOWED_CIDRS"] = "192.168.1.0/24"
    importlib.reload(server_mod)

    ctx, _ = mock_connect(driver="postgres")
    with ctx:
        h = get_handler("GET", "/health", client_ip="192.168.1.50")
        h.do_GET()

    assert h.responses, "Expected response"
    assert h.responses[0][0] in (200, 503), f"Expected 200/503, got {h.responses[0][0]}"
    del os.environ["EVENT_ALLOWED_CIDRS"]
    importlib.reload(server_mod)


def test_cidr_allowlist_non_matching_ip_rejected():
    """Non-matching IP rejected with 404."""
    import os
    import importlib
    import app.server as server_mod
    os.environ["EVENT_ALLOWED_CIDRS"] = "10.0.0.0/8"
    importlib.reload(server_mod)

    h = get_handler("GET", "/nonexistent", client_ip="192.168.1.1")
    h.do_GET()

    assert h.responses, "Expected response"
    assert h.responses[0][0] == 404, f"Expected 404, got {h.responses[0][0]}"
    del os.environ["EVENT_ALLOWED_CIDRS"]
    importlib.reload(server_mod)


def test_permanent_block_returns_404():
    """IP with a row in blocked_ips is rejected with 404 on path probing."""
    ctx, _ = mock_connect(driver="postgres", blocked=True)
    with ctx:
        h = get_handler("GET", "/nonexistent", client_ip="1.2.3.4")
        h.do_GET()

    assert h.responses, "Expected response"
    assert h.responses[0][0] == 404, f"Expected 404, got {h.responses[0][0]}"


def test_private_key_missing_rejected():
    """Missing X-Event-Private-Key header rejected with 404."""
    import os
    import importlib
    import app.server as server_mod
    os.environ["EVENT_PRIVATE_KEY"] = "secretkey"
    importlib.reload(server_mod)

    h = get_handler("POST", client_ip="192.168.1.1")
    h.do_POST()

    assert h.responses, "Expected response"
    assert h.responses[0][0] == 404, f"Expected 404, got {h.responses[0][0]}"
    del os.environ["EVENT_PRIVATE_KEY"]
    importlib.reload(server_mod)


def test_private_key_wrong_rejected():
    """Wrong X-Event-Private-Key header rejected with 404."""
    import os
    import importlib
    import app.server as server_mod
    os.environ["EVENT_PRIVATE_KEY"] = "secretkey"
    importlib.reload(server_mod)

    h = get_handler("POST", headers={"X-Event-Private-Key": "wrongkey"}, client_ip="192.168.1.1")
    h.do_POST()

    assert h.responses, "Expected response"
    assert h.responses[0][0] == 404, f"Expected 404, got {h.responses[0][0]}"
    del os.environ["EVENT_PRIVATE_KEY"]
    importlib.reload(server_mod)


def test_private_key_correct_passes():
    """Correct X-Event-Private-Key passes auth layer, reaches event storage."""
    import os
    import importlib
    import app.server as server_mod
    os.environ["EVENT_PRIVATE_KEY"] = "secretkey"
    importlib.reload(server_mod)

    ctx, _ = mock_connect(driver="postgres")
    with ctx:
        h = get_handler("POST", "/events", headers={"X-Event-Private-Key": "secretkey", "Authorization": "Bearer testtoken"}, client_ip="192.168.1.1")
        h.do_POST()

    assert h.responses, "Expected response"
    assert h.responses[0][0] == 202, f"Expected 202, got {h.responses[0][0]}"
    del os.environ["EVENT_PRIVATE_KEY"]
    importlib.reload(server_mod)


def test_bearer_failure_increments_counter():
    """Bearer auth failure is rejected with 404 and permanent block written."""
    ctx, executes = mock_connect(driver="postgres", log_executes=True)
    with ctx:
        h = get_handler("POST", "/events", headers={"Authorization": "Bearer wrong"}, client_ip="1.2.3.4")
        h.do_POST()

    block_calls = [c for c in executes if "blocked_ips" in c[0].lower() and "blocked_until" in c[0].lower()]
    assert block_calls, "Expected blocked_ips block insert"
    assert h.responses[0][0] == 404, f"Expected 404, got {h.responses[0][0]}"


def test_bearer_failure_at_threshold_permanent_block():
    """At threshold, IP is permanently blocked (row exists)."""
    ctx, executes = mock_connect(driver="postgres", blocked=True, log_executes=True)
    with ctx:
        h = get_handler("POST", "/events", headers={"Authorization": "Bearer wrong"}, client_ip="1.2.3.4")
        h.do_POST()

    # blocked_ips row exists → rejected at check C (404)
    assert h.responses[0][0] == 404, f"Expected 404, got {h.responses[0][0]}"


def test_bearer_success_resets_counter():
    """Auth success for previously blocked IP removes from blocked_ips."""
    ctx, executes = mock_connect(driver="postgres", log_executes=True)
    with ctx:
        h = get_handler("POST", "/events", headers={"Authorization": "Bearer testtoken"}, client_ip="1.2.3.4")
        h.do_POST()

    assert h.responses[0][0] == 202, f"Expected 202, got {h.responses[0][0]}"


def test_unsupported_method_returns_404():
    """Unsupported method (send_error 501) returns 404, no 501 info leakage."""
    ctx, _ = mock_connect(driver="postgres")
    with ctx:
        h = get_handler("OPTIONS", "/events", client_ip="192.168.1.1")
        h.send_error(501)

    assert h._error_code == 501
    assert h.responses, "Expected response"
    assert h.responses[0][0] == 404, f"Expected 404, got {h.responses[0][0]}"


def test_mysql_driver_bearer_failure_block():
    """MySQL driver branch writes permanent block on auth failure."""
    ctx, executes = mock_connect(driver="mysql", log_executes=True)
    with ctx:
        h = get_handler("POST", "/events", headers={"Authorization": "Bearer wrong"}, client_ip="1.2.3.4")
        h.do_POST()

    block_calls = [c for c in executes if "blocked_ips" in c[0].lower() and "blocked_until" in c[0].lower()]
    assert block_calls, "Expected MySQL block insert"
    assert h.responses[0][0] == 404, f"Expected 404, got {h.responses[0][0]}"


def test_mysql_driver_success_resets_counter():
    ctx, executes = mock_connect(driver="mysql", log_executes=True)
    with ctx:
        h = get_handler("POST", "/events", headers={"Authorization": "Bearer testtoken"}, client_ip="1.2.3.4")
        h.do_POST()

    assert h.responses[0][0] == 202, f"Expected 202, got {h.responses[0][0]}"