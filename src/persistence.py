"""SQLite永続化: アプリ管理テーブル(query_history / cost_events / search_cacheの器)と
LangGraphのcheckpointer(SqliteSaver)。

両者は同一のSQLiteファイルを使うが、接続とテーブルの所有権は分離する:
- アプリ管理テーブルは get_connection()/ensure_schema() が唯一の入り口
- checkpointer用テーブルは SqliteSaver.setup() が自分で作る(ここでは触らない)

これは「グラフの内部状態(機械可読)」と「人間が参照する実行履歴(監査用)」で関心事が
異なるため、意図的に分離している(dev_plan.md 2.4節/3.4節)。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver

from src.state import AgentCallRecord, AgentState, ConversationTurn, QAEvaluation

# AgentState内のカスタムPydantic型を明示的に許可リスト化する。指定しない場合、
# LangGraphは「全て許可(警告付き)」にフォールバックし、将来のバージョンでは
# デフォルトでブロックされる(実機確認済みの警告: "Deserializing unregistered type ...")。
_CHECKPOINT_SERDE = JsonPlusSerializer(
    allowed_msgpack_modules=[AgentState, ConversationTurn, QAEvaluation, AgentCallRecord]
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS query_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    query TEXT NOT NULL,
    final_answer TEXT NOT NULL,
    agents_json TEXT NOT NULL,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    qa_evaluation_json TEXT,
    degraded INTEGER NOT NULL DEFAULT 0,
    used_fallback INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_query_history_ts ON query_history(ts);
CREATE INDEX IF NOT EXISTS idx_query_history_thread ON query_history(thread_id);

CREATE TABLE IF NOT EXISTS cost_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    source TEXT NOT NULL,
    amount_usd REAL NOT NULL,
    query_id TEXT,
    metadata_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_cost_events_ts ON cost_events(ts);

-- Phase 2の tools/cache.py が使うテーブル。DDLはここに集約する。
CREATE TABLE IF NOT EXISTS search_cache (
    cache_key TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_search_cache_expires ON search_cache(expires_at);
"""


def get_connection(db_path: Path) -> sqlite3.Connection:
    """アプリ管理テーブル用の接続を開く。checkpointer用の接続とは別インスタンスにする。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    """アプリ管理テーブルを冪等に作成する。checkpointer用テーブルはここでは扱わない。"""
    conn.executescript(_SCHEMA)
    conn.commit()


def get_checkpointer(db_path: Path) -> SqliteSaver:
    """LangGraph用のcheckpointerを構築する。アプリ管理テーブルとは別の接続を使う。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    saver = SqliteSaver(conn, serde=_CHECKPOINT_SERDE)
    saver.setup()
    return saver


@dataclass
class QueryHistoryRecord:
    id: int
    ts: str
    thread_id: str
    query: str
    final_answer: str
    agents: list[str]
    cost_usd: float
    qa_evaluation: QAEvaluation | None
    degraded: bool
    used_fallback: bool


class QueryHistoryStore:
    """人間が参照する実行履歴(監査ログ)。CLIのhistory/showサブコマンドから読む想定。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def record(
        self,
        *,
        query: str,
        final_answer: str,
        agents: list[str],
        cost_usd: float,
        qa_evaluation: QAEvaluation | None,
        degraded: bool,
        used_fallback: bool,
        thread_id: str,
    ) -> int:
        cursor = self._conn.execute(
            "INSERT INTO query_history "
            "(ts, thread_id, query, final_answer, agents_json, cost_usd, "
            " qa_evaluation_json, degraded, used_fallback) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                datetime.now(UTC).isoformat(),
                thread_id,
                query,
                final_answer,
                json.dumps(agents),
                cost_usd,
                qa_evaluation.model_dump_json() if qa_evaluation else None,
                int(degraded),
                int(used_fallback),
            ),
        )
        self._conn.commit()
        return int(cursor.lastrowid)

    def get(self, id: int) -> QueryHistoryRecord | None:
        row = self._conn.execute(
            "SELECT id, ts, thread_id, query, final_answer, agents_json, cost_usd, "
            "qa_evaluation_json, degraded, used_fallback FROM query_history WHERE id = ?",
            (id,),
        ).fetchone()
        return self._row_to_record(row) if row else None

    def list_recent(self, limit: int = 20) -> list[QueryHistoryRecord]:
        rows = self._conn.execute(
            "SELECT id, ts, thread_id, query, final_answer, agents_json, cost_usd, "
            "qa_evaluation_json, degraded, used_fallback FROM query_history "
            "ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [self._row_to_record(row) for row in rows]

    @staticmethod
    def _row_to_record(row: tuple) -> QueryHistoryRecord:
        (id_, ts, thread_id, query, final_answer, agents_json, cost_usd,
         qa_evaluation_json, degraded, used_fallback) = row
        return QueryHistoryRecord(
            id=id_,
            ts=ts,
            thread_id=thread_id,
            query=query,
            final_answer=final_answer,
            agents=json.loads(agents_json),
            cost_usd=cost_usd,
            qa_evaluation=QAEvaluation.model_validate_json(qa_evaluation_json)
            if qa_evaluation_json
            else None,
            degraded=bool(degraded),
            used_fallback=bool(used_fallback),
        )
