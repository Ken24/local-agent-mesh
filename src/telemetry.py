"""Langfuse計測ラッパーとCostGuard(コスト上限のハードブロック)。

Langfuseは必須(fail-fast)。外部の管理型Langfuseクラウドを利用する前提のため、
起動時に認証チェックを行い、失敗したら即エラーで停止する(dev_plan.md 2章の決定)。

実際にインストールされているのは langfuse==4.14.4 (OTelベースのv4)。
dev_plan.md 3.6節にあるv2系のAPI(langfuse_context.span()等)ではなく、
get_client().start_as_current_observation() + .update() を使う。
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Literal

from langfuse import Langfuse, get_client, propagate_attributes
from pydantic import BaseModel

from src.config import CostGuardConfig, Settings

logger = logging.getLogger(__name__)

CostSource = Literal["claude_qa", "claude_fallback", "serper", "google_maps"]
ObservationType = Literal["generation", "tool", "span"]


class TelemetryError(RuntimeError):
    """Langfuseの初期化・認証チェックに失敗した場合に送出する。"""


def init_telemetry(settings: Settings) -> None:
    """Langfuseクライアントを初期化し、認証チェックを行う。失敗したら起動時エラーにする。"""
    try:
        client = Langfuse(
            public_key=settings.secrets.langfuse_public_key.get_secret_value(),
            secret_key=settings.secrets.langfuse_secret_key.get_secret_value(),
            host=str(settings.secrets.langfuse_host),
        )
        authenticated = client.auth_check()
    except Exception as exc:
        raise TelemetryError(f"failed to initialize Langfuse client: {exc}") from exc

    if not authenticated:
        raise TelemetryError(
            f"Langfuse auth_check() failed for host={settings.secrets.langfuse_host} "
            "(check LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY / LANGFUSE_HOST in .env)"
        )

    logger.info("Langfuse connected: host=%s", settings.secrets.langfuse_host)


@contextmanager
def traced_call(
    name: str,
    as_type: ObservationType,
    *,
    model: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> Iterator[Any]:
    """LLM呼び出し・外部HTTP呼び出しをLangfuseの観測(observation)としてラップする。

    呼び出し側はブロック内でyieldされたobservationに対し、必要に応じて
    obs.update(usage_details=..., cost_details=..., output=...) を呼ぶこと。
    """
    client = get_client()
    with client.start_as_current_observation(
        name=name, as_type=as_type, model=model, metadata=metadata
    ) as obs:
        yield obs


@contextmanager
def traced_query(session_id: str) -> Iterator[None]:
    """1クエリ(graph.invoke())をLangfuseの1トップレベルtraceとして開始し、
    session_id(=thread_id)を配下の全observationに伝播する(dev_plan.md 2.10節)。

    これがないと、traced_call()の呼び出しがそれぞれ独立したtraceになってしまい、
    1クエリ内のManagerループ・各エージェント呼び出しがLangfuse上でバラバラに表示される。

    重要: この関数と、内側で呼ぶgraph.invoke()は同一の同期関数の中で呼ぶこと。
    Langfuseのコンテキスト伝播はスレッドローカルなcontextvarに依存するため、
    async/awaitの境界(例: cl.make_async())を挟んでtrace開始とinvoke()を分離すると
    正しくネストされない。
    """
    client = get_client()
    with (
        client.start_as_current_observation(name="query", as_type="span"),
        propagate_attributes(session_id=session_id, trace_name="query"),
    ):
        yield


class CostGuardStatus(BaseModel):
    total_usd: float
    warn_triggered: bool
    hard_blocked: bool


class CostGuard:
    """SQLiteのcost_eventsテーブルへのコスト記録・期間累計判定。

    累計は「イベント単位の行をSUMで読む」方式(ランニングトータル行の更新方式は不採用。
    期間の切り替わり処理が複雑になるため)。UTC日付でperiod(daily/monthly)をバケット化する。
    """

    def __init__(self, conn: sqlite3.Connection, cost_guard_config: CostGuardConfig) -> None:
        self._conn = conn
        self._config = cost_guard_config

    def record_cost(
        self,
        *,
        source: CostSource,
        amount_usd: float,
        query_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """コストイベントを1行INSERTする。API呼び出し自体はここでは行わない
        (呼び出し側が実測コストを計算してから呼ぶ)。"""
        import json

        self._conn.execute(
            "INSERT INTO cost_events (ts, source, amount_usd, query_id, metadata_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                datetime.now(UTC).isoformat(),
                source,
                amount_usd,
                query_id,
                json.dumps(metadata) if metadata else None,
            ),
        )
        self._conn.commit()

    def current_period_total(self) -> float:
        now = datetime.now(UTC)
        if self._config.period == "daily":
            period_start = now.strftime("%Y-%m-%dT00:00:00")
        else:
            period_start = now.strftime("%Y-%m-01T00:00:00")

        row = self._conn.execute(
            "SELECT COALESCE(SUM(amount_usd), 0.0) FROM cost_events WHERE ts >= ?",
            (period_start,),
        ).fetchone()
        return float(row[0])

    def check(self) -> CostGuardStatus:
        total = self.current_period_total()
        return CostGuardStatus(
            total_usd=total,
            warn_triggered=total >= self._config.warn_threshold_usd,
            hard_blocked=total >= self._config.hard_limit_usd,
        )
