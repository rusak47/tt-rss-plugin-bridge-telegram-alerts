"""Tests for format_notification in bot_worker.py."""

from app.bot_worker import format_notification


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
