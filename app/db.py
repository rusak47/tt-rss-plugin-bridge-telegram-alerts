"""Database abstraction layer supporting PostgreSQL and MariaDB/MySQL."""
import json
from urllib.parse import urlparse


class Database:
    def __init__(self, raw_conn, driver):
        self._raw = raw_conn
        self._driver = driver

    def execute(self, sql, params=None):
        cur = self._raw.cursor()
        cur.execute(sql, params or ())
        return cur

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()

    def close(self):
        self._raw.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        self.close()


def connect(dsn):
    """Create a driver-appropriate connection from a DATABASE_URL."""
    if dsn.startswith(('postgresql://', 'postgres://')):
        try:
            import psycopg
            from psycopg.types.json import Jsonb
            raw = psycopg.connect(dsn)
            return Database(raw, 'postgres')
        except ImportError:
            import psycopg2
            import psycopg2.extras
            raw = psycopg2.connect(dsn)
            return Database(raw, 'postgres')
    elif dsn.startswith(('mysql://', 'mariadb://')):
        import pymysql
        p = urlparse(dsn)
        try:
            raw = pymysql.connect(
                host=p.hostname or 'localhost',
                port=p.port or 3306,
                user=p.username or '',
                password=p.password or '',
                database=p.path[1:] if p.path else '',
                charset='utf8mb4',
                autocommit=False,
            )
            return Database(raw, 'mysql')
        except Exception as exc:
            raise RuntimeError("MySQL/MariaDB connection failed for %r: %s" % (dsn, exc)) from exc
    else:
        raise ValueError("Unsupported DATABASE_URL scheme: %r" % dsn)


def json_param(obj, driver):
    """Return the driver-appropriate JSON parameter."""
    if driver == 'postgres':
        try:
            import psycopg.types.json
            return psycopg.types.json.Jsonb(obj)
        except (ImportError, AttributeError):
            import psycopg2.extras
            return psycopg2.extras.Json(obj)
    else:
        return json.dumps(obj)
