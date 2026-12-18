"""Pytest conftest: set up sys.path and required env vars for test imports."""
import os
import sys

# Ensure /app/app is on sys.path so `import db`, `import schema`, etc. work
sys.path.insert(0, "/app/app")

# Set required env vars so app.server can be imported
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")
os.environ.setdefault("EVENT_TOKEN", "testtoken")
os.environ.setdefault("EVENT_ALLOWED_CIDRS", "")
os.environ.setdefault("EVENT_PRIVATE_KEY", "")
os.environ.setdefault("MAX_FAILED_AUTH", "5")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test")
