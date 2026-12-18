"""Driver-specific schema SQL.

Each statement is a separate string so it can be executed individually
(pymysql does not support multi-statement executes).
"""

SCHEMA_POSTGRES = [
    # cached_labels is a disposable cache; drop + recreate guarantees the
    # current schema without manual migration.
    """
    DROP TABLE IF EXISTS cached_labels
    """,
    """
    CREATE TABLE IF NOT EXISTS cached_labels (
        owner_uid INTEGER NOT NULL,
        caption TEXT NOT NULL,
        label_id INTEGER,
        fg_color TEXT NOT NULL DEFAULT '',
        bg_color TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (owner_uid, caption)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS blocked_ips (
        ip TEXT PRIMARY KEY,
        failed_attempts INTEGER NOT NULL DEFAULT 0,
        blocked_until TIMESTAMPTZ NULL
    )
    """,
    """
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
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS event_queue_pending_idx
        ON event_queue (status, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS subscribers (
        id BIGSERIAL PRIMARY KEY,
        chat_id BIGINT UNIQUE NOT NULL,
        username TEXT,
        first_name TEXT,
        active BOOLEAN NOT NULL DEFAULT TRUE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS subscriptions (
        subscriber_id BIGINT NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
        owner_uid INTEGER NOT NULL,
        label TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (subscriber_id, owner_uid, label)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS deliveries (
        id BIGSERIAL PRIMARY KEY,
        subscriber_id BIGINT NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
        owner_uid INTEGER NOT NULL,
        article_key TEXT NOT NULL,
        labels TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        sent_at TIMESTAMPTZ,
        UNIQUE (subscriber_id, owner_uid, article_key)
    )
    """,
]

SCHEMA_MYSQL = [
    """
    DROP TABLE IF EXISTS cached_labels
    """,
    """
    CREATE TABLE IF NOT EXISTS cached_labels (
        owner_uid INT NOT NULL,
        caption VARCHAR(255) NOT NULL,
        label_id INT NULL,
        fg_color VARCHAR(15) NOT NULL DEFAULT '',
        bg_color VARCHAR(15) NOT NULL DEFAULT '',
        PRIMARY KEY (owner_uid, caption)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS blocked_ips (
        ip VARCHAR(255) PRIMARY KEY,
        failed_attempts INTEGER NOT NULL DEFAULT 0,
        blocked_until TIMESTAMP NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_queue (
        id BIGINT PRIMARY KEY AUTO_INCREMENT,
        event_type TEXT NOT NULL,
        owner_uid INTEGER NOT NULL,
        feed_id INTEGER NOT NULL,
        article_key TEXT NOT NULL,
        payload JSON NOT NULL,
        status VARCHAR(32) NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        processed_at TIMESTAMP NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS event_queue_pending_idx
        ON event_queue (status, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS subscribers (
        id BIGINT PRIMARY KEY AUTO_INCREMENT,
        chat_id BIGINT UNIQUE NOT NULL,
        username TEXT,
        first_name TEXT,
        active BOOLEAN NOT NULL DEFAULT TRUE,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS subscriptions (
        subscriber_id BIGINT NOT NULL,
        owner_uid INTEGER NOT NULL,
        label VARCHAR(255) NOT NULL,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (subscriber_id, owner_uid, label)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS deliveries (
        id BIGINT PRIMARY KEY AUTO_INCREMENT,
        subscriber_id BIGINT NOT NULL,
        owner_uid INTEGER NOT NULL,
        article_key VARCHAR(255) NOT NULL,
        labels TEXT NOT NULL,
        status VARCHAR(32) NOT NULL DEFAULT 'pending',
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        sent_at TIMESTAMP NULL,
        UNIQUE (subscriber_id, owner_uid, article_key)
    )
    """,
]

SCHEMA_BOT_POSTGRES = [
    """
    CREATE TABLE IF NOT EXISTS bot_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        update_offset BIGINT NOT NULL DEFAULT 0
    )
    """,
    """
    INSERT INTO bot_state (id, update_offset)
    VALUES (1, 0)
    ON CONFLICT (id) DO NOTHING
    """,
    """
    ALTER TABLE deliveries
        ADD COLUMN IF NOT EXISTS payload JSONB
    """,
    """
    ALTER TABLE deliveries
        ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0
    """,
    """
    ALTER TABLE deliveries
        ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ
        NOT NULL DEFAULT now()
    """,
    """
    ALTER TABLE deliveries
        ADD COLUMN IF NOT EXISTS last_error TEXT
    """,
]

SCHEMA_BOT_MYSQL = [
    """
    CREATE TABLE IF NOT EXISTS bot_state (
        id INTEGER PRIMARY KEY,
        update_offset BIGINT NOT NULL DEFAULT 0
    )
    """,
    """
    INSERT IGNORE INTO bot_state (id, update_offset)
    VALUES (1, 0)
    """,
    """
    ALTER TABLE deliveries
        ADD COLUMN IF NOT EXISTS payload JSON
    """,
    """
    ALTER TABLE deliveries
        ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0
    """,
    """
    ALTER TABLE deliveries
        ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMP
        NOT NULL DEFAULT CURRENT_TIMESTAMP
    """,
    """
    ALTER TABLE deliveries
        ADD COLUMN IF NOT EXISTS last_error TEXT
    """,
]


def schema_for(driver):
    if driver == 'postgres':
        return SCHEMA_POSTGRES, SCHEMA_BOT_POSTGRES
    else:
        return SCHEMA_MYSQL, SCHEMA_BOT_MYSQL
