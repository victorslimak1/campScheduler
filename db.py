"""Thin database wrapper.

Everything else talks to the database through these four methods, so the loader and the
worker can be tested with a fake database (see tests/) and psycopg is only needed when
you really connect.
"""
from __future__ import annotations

import contextlib
import json


def json_param(obj):
    """Wrap a Python object so psycopg stores it as jsonb."""
    clean = json.loads(json.dumps(obj, default=float))  # turns numpy numbers etc. into plain JSON
    try:
        from psycopg.types.json import Jsonb
    except ImportError:  # fake database in tests
        return clean
    return Jsonb(clean)


class DB:
    def __init__(self, url: str):
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as e:
            raise SystemExit("psycopg is not installed. Run: pip install -r requirements.txt") from e
        # autocommit: each statement is its own transaction unless wrapped in transaction()
        self.conn = psycopg.connect(url, autocommit=True, row_factory=dict_row)

    def fetch(self, sql, params=()):
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else []

    def execute(self, sql, params=()):
        with self.conn.cursor() as cur:
            cur.execute(sql, params)

    def executemany(self, sql, seq):
        with self.conn.cursor() as cur:
            cur.executemany(sql, seq)

    @contextlib.contextmanager
    def transaction(self):
        with self.conn.transaction():
            yield

    def close(self):
        self.conn.close()
