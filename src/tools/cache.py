"""検索・推論結果のSQLiteキャッシュ(search_cacheテーブル。スキーマはpersistence.pyで作成済み)。

キーは provider + query + params のハッシュ。TTLは呼び出し側がconfig.tunable.cache.ttl_hoursを
渡す(このモジュール自体はconfig.pyに依存しない)。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any


def _cache_key(provider: str, query: str, params: dict[str, Any]) -> str:
    payload = json.dumps({"provider": provider, "query": query, "params": params}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class SearchCache:
    def __init__(self, conn: sqlite3.Connection, *, ttl_hours: int) -> None:
        self._conn = conn
        self._ttl = timedelta(hours=ttl_hours)

    def get(self, provider: str, query: str, params: dict[str, Any]) -> Any | None:
        """有効期限内のキャッシュがあれば返す。無ければ/期限切れならNone。"""
        key = _cache_key(provider, query, params)
        row = self._conn.execute(
            "SELECT response_json FROM search_cache WHERE cache_key = ? AND expires_at > ?",
            (key, datetime.now(UTC).isoformat()),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def set(self, provider: str, query: str, params: dict[str, Any], response: Any) -> None:
        key = _cache_key(provider, query, params)
        now = datetime.now(UTC)
        expires_at = now + self._ttl
        self._conn.execute(
            "INSERT INTO search_cache (cache_key, provider, response_json, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(cache_key) DO UPDATE SET "
            "response_json = excluded.response_json, "
            "created_at = excluded.created_at, "
            "expires_at = excluded.expires_at",
            (key, provider, json.dumps(response), now.isoformat(), expires_at.isoformat()),
        )
        self._conn.commit()
