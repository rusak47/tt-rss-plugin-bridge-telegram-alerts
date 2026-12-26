"""Driver-specific schema SQL.

Each statement is a separate string so it can be executed individually
(pymysql does not support multi-statement executes).
"""
import logging

SCHEMA_VERSION = 3

SCHEMA_POSTGRES = [
    """
    CREATE TABLE IF NOT EXISTS schema_version (
        version INTEGER PRIMARY KEY
    )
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
        owner_uid INTEGER NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS subscriptions (
        subscriber_id BIGINT NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
        label TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (subscriber_id, label)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS deliveries (
        id BIGSERIAL PRIMARY KEY,
        subscriber_id BIGINT NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
        article_key TEXT NOT NULL,
        labels TEXT[] NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        sent_at TIMESTAMPTZ,
        UNIQUE (subscriber_id, article_key)
    )
    """,
]

SCHEMA_MYSQL = [
    """
    CREATE TABLE IF NOT EXISTS schema_version (
        version INT PRIMARY KEY
    )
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
        owner_uid INT NULL,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS subscriptions (
        subscriber_id BIGINT NOT NULL,
        label VARCHAR(255) NOT NULL,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (subscriber_id, label)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS deliveries (
        id BIGINT PRIMARY KEY AUTO_INCREMENT,
        subscriber_id BIGINT NOT NULL,
        article_key VARCHAR(255) NOT NULL,
        labels TEXT NOT NULL,
        status VARCHAR(32) NOT NULL DEFAULT 'pending',
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        sent_at TIMESTAMP NULL,
        UNIQUE (subscriber_id, article_key)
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


def _existing_columns(conn, driver, table):
    """Return the set of column names for a table in the current schema."""
    if driver == 'postgres':
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name=%s AND table_schema='public'",
            (table,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name=%s AND table_schema=DATABASE()",
            (table,),
        ).fetchall()
    return {r[0] for r in rows}


def migrate_schema(conn, driver):
    """Run schema migrations if current version < SCHEMA_VERSION.

    Uses information_schema to check column existence before issuing ALTER,
    avoiding aborted-transaction errors on fresh or partially-migrated DBs.
    """
    try:
        row = conn.execute("SELECT version FROM schema_version").fetchone()
        current = row[0] if row else 0
    except Exception:
        current = 0

    if current >= SCHEMA_VERSION:
        return

    # --- migration v2: cached_labels (owner_uid, label) -> (owner_uid, caption, label_id, fg_color, bg_color)
    cols = _existing_columns(conn, driver, 'cached_labels')
    log = logging.getLogger("telegram-alerts")

    if 'label' in cols and 'caption' not in cols:
        if driver == 'postgres':
            conn.execute("ALTER TABLE cached_labels RENAME COLUMN label TO caption")
        else:
            conn.execute("ALTER TABLE cached_labels CHANGE COLUMN label caption VARCHAR(255) NOT NULL")
        log.info("Renamed cached_labels.label -> caption")

    if 'label_id' not in cols:
        if driver == 'postgres':
            conn.execute("ALTER TABLE cached_labels ADD COLUMN IF NOT EXISTS label_id INTEGER")
        else:
            conn.execute("ALTER TABLE cached_labels ADD COLUMN label_id INT NULL")
        log.info("Added cached_labels.label_id")

    if 'fg_color' not in cols:
        if driver == 'postgres':
            conn.execute("ALTER TABLE cached_labels ADD COLUMN IF NOT EXISTS fg_color TEXT NOT NULL DEFAULT ''")
        else:
            conn.execute("ALTER TABLE cached_labels ADD COLUMN fg_color VARCHAR(15) NOT NULL DEFAULT ''")
        log.info("Added cached_labels.fg_color")

    if 'bg_color' not in cols:
        if driver == 'postgres':
            conn.execute("ALTER TABLE cached_labels ADD COLUMN IF NOT EXISTS bg_color TEXT NOT NULL DEFAULT ''")
        else:
            conn.execute("ALTER TABLE cached_labels ADD COLUMN bg_color VARCHAR(15) NOT NULL DEFAULT ''")
        log.info("Added cached_labels.bg_color")

    # --- migration v3: bind subscriber to owner via owner_uid on subscribers;
    #     drop owner_uid from subscriptions and deliveries; ensure labels is text[] in postgres
    cols = _existing_columns(conn, driver, 'subscribers')
    if 'owner_uid' not in cols:
        if driver == 'postgres':
            conn.execute("ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS owner_uid INTEGER")
        else:
            conn.execute("ALTER TABLE subscribers ADD COLUMN owner_uid INT NULL")
        log.info("Added subscribers.owner_uid")

    # subscriptions: drop owner_uid, change PK
    cols = _existing_columns(conn, driver, 'subscriptions')
    if 'owner_uid' in cols:
        if driver == 'postgres':
            conn.execute("ALTER TABLE subscriptions DROP CONSTRAINT IF EXISTS subscriptions_pkey")
            conn.execute("ALTER TABLE subscriptions DROP COLUMN owner_uid")
            conn.execute("ALTER TABLE subscriptions ADD PRIMARY KEY (subscriber_id, label)")
        else:
            conn.execute("ALTER TABLE subscriptions DROP PRIMARY KEY")
            conn.execute("ALTER TABLE subscriptions DROP COLUMN owner_uid")
            conn.execute("ALTER TABLE subscriptions ADD PRIMARY KEY (subscriber_id, label)")
        log.info("Migrated subscriptions PK")

    # deliveries: drop owner_uid, change unique; fix labels column type in postgres
    cols = _existing_columns(conn, driver, 'deliveries')
    if 'owner_uid' in cols:
        if driver == 'postgres':
            conn.execute("ALTER TABLE deliveries DROP CONSTRAINT IF EXISTS deliveries_subscriber_id_owner_uid_article_key_key")
            conn.execute("ALTER TABLE deliveries DROP COLUMN owner_uid")
            conn.execute("ALTER TABLE deliveries ADD UNIQUE (subscriber_id, article_key)")
        else:
            rows = conn.execute(
                "SELECT DISTINCT index_name FROM information_schema.statistics "
                "WHERE table_schema=DATABASE() AND table_name='deliveries' "
                "AND non_unique=0 AND column_name='owner_uid'"
            ).fetchall()
            for (idx_name,) in rows:
                if idx_name.upper() != 'PRIMARY':
                    conn.execute("ALTER TABLE deliveries DROP INDEX `%s`" % idx_name)
            conn.execute("ALTER TABLE deliveries DROP COLUMN owner_uid")
            conn.execute("ALTER TABLE deliveries ADD UNIQUE (subscriber_id, article_key)")
        log.info("Migrated deliveries unique")

    if driver == 'postgres' and 'labels' in cols:
        col_type = conn.execute(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_name='deliveries' AND column_name='labels'"
        ).fetchone()
        if col_type and col_type[0] != 'ARRAY':
            conn.execute("ALTER TABLE deliveries ALTER COLUMN labels TYPE TEXT[]")
            log.info("Fixed deliveries.labels to TEXT[]")

    conn.execute(
        ("INSERT INTO schema_version (version) VALUES (%s) ON CONFLICT (version) DO NOTHING"
         if driver == 'postgres' else
         "INSERT IGNORE INTO schema_version (version) VALUES (%s)"),
        (SCHEMA_VERSION,),
    )
    log.info("Schema migrated to version %d", SCHEMA_VERSION)
