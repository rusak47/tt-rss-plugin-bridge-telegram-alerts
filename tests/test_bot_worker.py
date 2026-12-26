"""Tests for format_notification and process_one_event in bot_worker.py."""

from app.bot_worker import format_notification, process_one_event


class FakeCursor:
    """Minimal cursor stub that returns canned rows from fetchone/fetchall."""

    def __init__(self, rows=(), rowcount=0):
        self._rows = list(rows)
        self._idx = 0
        self.rowcount = rowcount

    def fetchone(self):
        if self._idx < len(self._rows):
            row = self._rows[self._idx]
            self._idx += 1
            return row
        return None

    def fetchall(self):
        return list(self._rows)


class FakeConn:
    """In-memory connection stub mirroring db.Database.execute().

    Used to exercise process_one_event without a real database.
    """

    _driver = "postgres"

    def __init__(self, event_row, subscriber_rows):
        self.event_row = event_row
        self.subscriber_rows = subscriber_rows
        self.executes = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def execute(self, sql, params=None):
        self.executes.append((sql, params))
        cur = FakeCursor()
        s = sql.upper()
        if "FROM EVENT_QUEUE" in s and "WHERE STATUS" in s:
            row = self.event_row
            self.event_row = None  # claim once
            cur._rows = [row] if row else []
            cur._idx = 0
            return cur
        if "FROM SUBSCRIBERS S" in s and "JOIN SUBSCRIPTIONS" in s:
            owner_uid = params[0] if params else None
            matches = [r for r in self.subscriber_rows if r[2] == owner_uid]
            # Return as (subscriber_id, labels) matching process_one_event's unpacking
            cur._rows = [(sid, labels) for sid, labels, _ in matches]
            cur._idx = 0
            return cur
        return cur


def test_process_one_event_delivers_only_to_bound_owner(monkeypatch):
    """Event for owner 7 must only deliver to subscribers bound to owner 7."""
    import app.bot_worker as bot_worker
    import json

    payload = json.dumps({
        "article": {"guid_hashed": "k1", "title": "T"},
        "labels": ["lbl1"],
    })
    conn = FakeConn(
        event_row=(1, 7, "k1", payload),
        subscriber_rows=[(101, ["lbl1"], 7), (202, ["lbl1"], 8)],
    )
    monkeypatch.setattr("app.bot_worker.dbmod.connect", lambda url: conn)

    assert process_one_event() is True

    inserts = [e for e in conn.executes if "INSERT INTO DELIVERIES" in e[0].upper()]
    assert len(inserts) == 1
    # Only the subscriber bound to owner 7 (subscriber_id=101) gets a delivery.
    assert inserts[0][1][0] == 101
    assert inserts[0][1][1] == "k1"
    # New shape: deliveries insert has no owner_uid column (4 params).
    assert len(inserts[0][1]) == 4


def test_process_one_event_no_cross_owner_delivery(monkeypatch):
    """Anti-hijack: event from owner 8 must not deliver to owner 7's subscriber."""
    import app.bot_worker as bot_worker
    import json

    payload = json.dumps({
        "article": {"guid_hashed": "k2", "title": "T"},
        "labels": ["lbl1"],
    })
    conn = FakeConn(
        event_row=(2, 8, "k2", payload),
        subscriber_rows=[(101, ["lbl1"], 7)],
    )
    monkeypatch.setattr("app.bot_worker.dbmod.connect", lambda url: conn)

    assert process_one_event() is True

    inserts = [e for e in conn.executes if "INSERT INTO DELIVERIES" in e[0].upper()]
    assert inserts == [], "Subscriber bound to owner 7 must not receive owner 8's event"
    # Event is still marked processed even with no deliveries.
    updates = [e for e in conn.executes if "SET STATUS" in e[0].upper()]
    assert updates


def test_deliveries_insert_has_no_owner_uid_column(monkeypatch):
    """New schema: deliveries insert omits owner_uid column."""
    import app.bot_worker as bot_worker
    import json

    payload = json.dumps({"article": {"guid_hashed": "k3", "title": "T"}, "labels": ["lbl1"]})
    conn = FakeConn(
        event_row=(3, 7, "k3", payload),
        subscriber_rows=[(101, ["lbl1"], 7)],
    )
    monkeypatch.setattr("app.bot_worker.dbmod.connect", lambda url: conn)

    assert process_one_event() is True
    inserts = [e for e in conn.executes if "INSERT INTO DELIVERIES" in e[0].upper()]
    assert len(inserts) == 1
    insert_sql = inserts[0][0]
    assert "owner_uid" not in insert_sql.lower()
    # (subscriber_id, article_key, labels, payload) — 4 params, no owner_uid
    assert inserts[0][1][0] == 101
    assert inserts[0][1][1] == "k3"


def test_subscriber_query_filters_on_subscribers_owner_uid(monkeypatch):
    """Subscriber selection filters on subscribers.owner_uid, not subscriptions.owner_uid."""
    import app.bot_worker as bot_worker
    import json

    payload = json.dumps({"article": {"guid_hashed": "k4", "title": "T"}, "labels": ["lbl1"]})
    conn = FakeConn(
        event_row=(4, 7, "k4", payload),
        subscriber_rows=[],
    )
    monkeypatch.setattr("app.bot_worker.dbmod.connect", lambda url: conn)

    assert process_one_event() is True
    select_sql = [e[0] for e in conn.executes if "JOIN SUBSCRIPTIONS" in e[0].upper()][0]
    assert "s.owner_uid = %s" in select_sql
    assert "sub.owner_uid" not in select_sql


def test_with_title_and_link():
    """When title exists, output starts with title followed by blank line."""
    payload = {
        "article": {
            "title": "Item Title",
            "link": "https://example.com/item",
        }
    }
    result = format_notification(payload, ["test-lbl2"])

    assert result.startswith("Item Title\n\n")
    assert "Matching labels: test-lbl2" in result
    assert "https://example.com/item" in result


def test_without_title_starts_with_matching_labels():
    """When title is empty, output starts directly with Matching labels."""
    payload = {
        "article": {
            "link": "https://example.com/item",
        }
    }
    result = format_notification(payload, ["test-lbl2"])

    assert result.startswith("Matching labels: test-lbl2\n\n")
    assert "https://example.com/item" in result


def test_empty_title_uses_none():
    """title=None also triggers the no-title path."""
    payload = {"article": {"title": None}}
    result = format_notification(payload, ["a"])

    assert result == "Matching labels: a"


def test_newlines_in_description_preserved():
    """Embedded newlines in description are preserved (not flattened)."""
    desc = (
        "Марка: Shimano\n"
        "Модель: 105 cs-r7101 1\n"
        "Цена: 18 €\n"
        "Фото:\n"
        "New product description"
    )
    payload = {"article": {"description": desc, "link": "https://example.com"}}
    result = format_notification(payload, ["lbl"])

    # Newlines in the description should survive
    assert "Марка: Shimano\nМодель: 105" in result


def test_multiple_newlines_collapsed_to_paragraph_break():
    """3+ consecutive newlines are collapsed to a single paragraph break."""
    desc = "First\n\n\n\n\nSecond"  # 4 newlines
    payload = {"article": {"description": desc}}
    result = format_notification(payload, [])

    assert "\n\n\n" not in result


def test_whitespace_within_lines_normalized():
    """Runs of spaces/tabs within a line are collapsed."""
    desc = "Item   with    spaces"
    payload = {"article": {"description": desc}}
    result = format_notification(payload, [])

    assert "Item with spaces" in result


def test_description_truncated_at_500_chars():
    """Description is limited to 500 characters."""
    long_desc = "x" * 600
    payload = {"article": {"description": long_desc}}
    result = format_notification(payload, [])

    assert len(result) < 700  # title/labels/link add ~200 chars max
    assert "x" * 498 in result


def test_html_entities_in_title():
    """Title HTML entities are unescaped."""
    payload = {"article": {"title": "&lt;special&gt;"}}
    result = format_notification(payload, [])

    assert "<special>" in result


def test_html_entities_in_description():
    """Description HTML entities are unescaped."""
    payload = {"article": {"description": "&gt;value&lt;"}}
    result = format_notification(payload, [])

    assert ">value<" in result


def test_html_tags_removed_from_description():
    """HTML tags are stripped from description."""
    payload = {"article": {"description": "<b>Bold</b> text"}}
    result = format_notification(payload, [])

    assert "<b>" not in result
    assert "Bold text" in result


def test_no_description():
    """When description is empty, output skips it."""
    payload = {"article": {"title": "T"}}
    result = format_notification(payload, [])

    assert "Matching labels:" in result
    # T\n\nMatching labels:
    assert result.count("\n\n") == 1


def test_no_link():
    """When link is empty, output skips it."""
    payload = {"article": {"title": "T", "description": "D"}}
    result = format_notification(payload, [])

    assert "Matching labels:" in result
    # T\n\nMatching labels:\n\nD
    assert result.count("\n\n") == 2


def test_send_media_group_fallback_when_curl_fails(monkeypatch):
    """Falls back to multipart upload when Telegram returns WEBPAGE_CURL_FAILED."""
    from app.bot_worker import send_media_group
    import json
    import urllib.request
    import io

    calls = []

    def mock_telegram(method, data):
        calls.append((method, data))
        if method == "sendMediaGroup":
            if "media" in data and isinstance(data["media"], str):
                # First call: by URL — simulate WEBPAGE_CURL_FAILED
                raise RuntimeError(
                    'Telegram sendMediaGroup HTTP 400: {"ok":false,'
                    '"error_code":400,"description":"Bad Request: failed to send '
                    'message #1 with the error message \\"WEBPAGE_CURL_FAILED\\""}'
                )
            else:
                # Second call: upload fallback
                return {"ok": True, "result": {"message_id": 123}}
        return {"ok": True, "result": {}}

    def mock_fetch_image(url):
        return b"fake_image_jpg"

    def mock_urlopen(req, timeout=None):
        if req.full_url.endswith("/sendMediaGroup"):
            # Simulate successful upload response
            response_body = json.dumps({"ok": True, "result": {"message_id": 123}}).encode()
            return io.BytesIO(response_body)
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    monkeypatch.setattr("app.bot_worker.telegram", mock_telegram)
    monkeypatch.setattr("app.bot_worker.fetch_image", mock_fetch_image)
    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    result = send_media_group(
        12345,
        ["https://example.com/photo1.jpg", "https://example.com/photo2.jpg"],
        caption="Test caption",
    )

    # send_media_group_upload returns result["result"] from the upload response
    assert "message_id" in result
    assert len(calls) == 1  # Only the first call goes through telegram(); upload uses urlopen directly
    # First call was sendMediaGroup with media as JSON string (URL mode)
    assert calls[0][0] == "sendMediaGroup"
    assert "media" in calls[0][1]
    assert isinstance(calls[0][1]["media"], str)


def test_process_one_event_labels_is_plain_list_not_string(monkeypatch):
    """Regression: deliveries.labels is a text[] column in postgres.

    Passing a JSON string or Jsonb wrapper to a text[] column causes:
    psycopg.errors.DatatypeMismatch: column "labels" is of type text[] but expression is of type jsonb
    The labels param must be a plain Python list (psycopg adapts it to text[]).
    """
    import app.bot_worker as bot_worker
    import json

    matching_labels = ["houses"]
    payload = json.dumps({"article": {"guid_hashed": "k_arr", "title": "T"}, "labels": ["houses"]})

    conn = FakeConn(
        event_row=(9, 42, "k_arr", payload),
        subscriber_rows=[(101, matching_labels, 42)],
    )
    conn._driver = "postgres"
    monkeypatch.setattr("app.bot_worker.dbmod.connect", lambda url: conn)

    assert process_one_event() is True

    inserts = [e for e in conn.executes if "INSERT INTO DELIVERIES" in e[0].upper()]
    assert len(inserts) == 1
    # labels is the 3rd parameter (after subscriber_id, article_key)
    labels_value = inserts[0][1][2]
    # Must be the plain list, not a JSON string and not a Jsonb wrapper —
    # both would fail DatatypeMismatch against a text[] column.
    assert labels_value == matching_labels, f"labels must be plain list, got {type(labels_value)}: {labels_value!r}"

def test_process_one_event_any_param_is_plain_list_not_jsonb(monkeypatch):
    """Regression: sub.label = ANY($2) requires a Postgres array, not JSONB.

    Passing dbmod.json_param(labels) (Jsonb wrapper) to ANY() causes:
    psycopg.errors.WrongObjectType: op ANY/ALL (array) requires array on right side
    The labels passed to ANY() must be a plain Python list.
    """
    import app.bot_worker as bot_worker
    import json

    payload = json.dumps({"article": {"guid_hashed": "k_any", "title": "T"}, "labels": ["lbl1", "lbl2"]})
    conn = FakeConn(
        event_row=(10, 7, "k_any", payload),
        subscriber_rows=[(101, ["lbl1"], 7)],
    )
    conn._driver = "postgres"
    monkeypatch.setattr("app.bot_worker.dbmod.connect", lambda url: conn)

    assert process_one_event() is True

    # Find the subscribers SELECT
    selects = [e for e in conn.executes if "JOIN SUBSCRIPTIONS" in e[0].upper()]
    assert selects, "Expected a subscribers SELECT"
    sql, params = selects[0]
    # ANY() param is the second param (owner_uid, labels)
    labels_param = params[1]
    assert isinstance(labels_param, list), f"labels param to ANY() must be list, got {type(labels_param)}"
    assert not (hasattr(labels_param, "obj") or hasattr(labels_param, "adapted")), \
        "labels param must not be a Jsonb/Json wrapper"
    # Verify it's the actual labels list
    assert labels_param == ["lbl1", "lbl2"]
