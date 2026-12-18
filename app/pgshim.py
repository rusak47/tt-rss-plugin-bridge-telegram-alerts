"""Compatibility shim: psycopg (v3) API, with psycopg2 fallback.

Local/dev environments have psycopg v3 installed — this module then just
re-exports the native driver, so behavior is unchanged.

Hosts that only have psycopg2 (e.g. Python 3.6 + psycopg2-binary) get a thin
adapter that provides the subset of the psycopg v3 surface used by
server.py and bot_worker.py:

* ``connect(url)`` -> connection with ``execute()`` returning a cursor-like
  object (``fetchone()``/``fetchall()``/``rowcount``), usable as a context
  manager that commits on clean exit, rolls back on exception and closes.
* ``Jsonb(obj)`` -> JSONB adapter.
"""

try:
    import psycopg
    from psycopg.types.json import Jsonb

    connect = psycopg.connect

    HAVE_PSYCOPG3 = True

except ImportError:
    import psycopg2
    import psycopg2.extras

    HAVE_PSYCOPG3 = False

    class _CursorProxy(object):
        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, params=None):
            self._cur.execute(sql, params)
            return self

        @property
        def rowcount(self):
            return self._cur.rowcount

        def fetchone(self):
            return self._cur.fetchone()

        def fetchall(self):
            return self._cur.fetchall()

        def __iter__(self):
            return iter(self._cur.fetchall())

        def close(self):
            self._cur.close()

    class _ConnProxy(object):
        def __init__(self, conn):
            self._conn = conn

        def cursor(self):
            return _CursorProxy(self._conn.cursor())

        def execute(self, sql, params=None):
            return _CursorProxy(self._conn.cursor()).execute(sql, params)

        def commit(self):
            self._conn.commit()

        def rollback(self):
            self._conn.rollback()

        def close(self):
            self._conn.close()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            try:
                if exc_type is None:
                    self._conn.commit()
                else:
                    self._conn.rollback()
            finally:
                self._conn.close()
            return False

    def connect(dsn=None, **kwargs):
        return _ConnProxy(psycopg2.connect(dsn, **kwargs))

    def Jsonb(obj):
        return psycopg2.extras.Json(obj)


# Make ``import psycopg`` and ``from psycopg.types.json import Jsonb``
# resolve to this shim so server.py and bot_worker.py keep their original
# import lines unchanged.
import sys
import types

sys.modules["psycopg"] = sys.modules[__name__]

_json_stub = types.ModuleType("psycopg.types.json")
_json_stub.Jsonb = Jsonb
sys.modules["psycopg.types.json"] = _json_stub
