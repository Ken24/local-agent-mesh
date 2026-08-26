"""Chainlitアプリケーション本体(dev_plan.md 2.9節)。CLIは採用しない。

モジュールレベルの初期化はプロセス起動時に1回だけ実行される(セッションごとに
作り直さない)。SQLite接続・httpxクライアント・LangGraphのcompiled graphは
全セッションで共有する。
"""

from __future__ import annotations

import logging

import chainlit as cl
from anthropic import Anthropic
from chainlit.data.sql_alchemy import SQLAlchemyDataLayer
from chainlit.types import ThreadDict

from src.config import get_settings, log_active_config
from src.context import AppContext
from src.graph import build_graph
from src.llm_client import get_lm_studio_client
from src.persistence import QueryHistoryStore, ensure_schema, get_checkpointer, get_connection
from src.state import AgentState
from src.telemetry import CostGuard, init_telemetry, traced_query
from src.tools.cache import SearchCache
from src.tools.maps import SerperMapsClient
from src.tools.serper import SerperClient

logger = logging.getLogger(__name__)

# --- モジュールレベル初期化(プロセスにつき1回) ---

settings = get_settings()
log_active_config(settings)
init_telemetry(settings)

conn = get_connection(settings.secrets.sqlite_db_path)
ensure_schema(conn)
cost_guard = CostGuard(conn, settings.tunable.cost_guard)
query_history = QueryHistoryStore(conn)

checkpointer = get_checkpointer(settings.secrets.sqlite_db_path)
compiled_graph = build_graph(checkpointer)

search_cache = SearchCache(conn, ttl_hours=settings.tunable.cache.ttl_hours)
app_context = AppContext(
    settings=settings,
    cost_guard=cost_guard,
    lm_studio_client=get_lm_studio_client(settings),
    serper_client=SerperClient(
        settings.secrets.serper_api_key.get_secret_value(), search_cache, cost_guard
    ),
    maps_client=SerperMapsClient(
        settings.secrets.serper_api_key.get_secret_value(), search_cache, cost_guard
    ),
    anthropic_client=Anthropic(api_key=settings.secrets.anthropic_api_key.get_secret_value()),
)


# --- 認証・データ永続化 ---


@cl.password_auth_callback
def auth_callback(username: str, password: str) -> cl.User | None:
    """個人利用の単一ユーザー向け最小実装。認証情報は.env経由(config.Secrets)。"""
    if (username, password) == (
        settings.secrets.app_username,
        settings.secrets.app_password.get_secret_value(),
    ):
        return cl.User(identifier=username)
    return None


@cl.data_layer
def get_data_layer() -> SQLAlchemyDataLayer:
    """スレッド履歴の永続化(dev_plan.md 2.9節)。PostgreSQL(docker-compose.yml)を使う。
    storage_providerは未使用(画像等のファイル要素を扱わないため)。"""
    return SQLAlchemyDataLayer(conninfo=settings.secrets.chainlit_database_url)


# --- チャットライフサイクル ---


@cl.on_chat_start
async def on_chat_start() -> None:
    cl.user_session.set("thread_id", cl.context.session.thread_id)
    await cl.Message(content="local-agent-mesh へようこそ。質問をどうぞ。").send()


@cl.on_chat_resume
async def on_chat_resume(thread: ThreadDict) -> None:
    cl.user_session.set("thread_id", thread["id"])


def _run_query(state: AgentState, context: AppContext) -> dict:
    """graph.invoke()を実行する同期関数。Langfuseのtrace開始とinvoke()を同一の同期呼び出しの
    中で行う必要があるため(telemetry.traced_query参照)、この関数ごとcl.make_async()で
    非同期化する。"""
    with traced_query(session_id=state.thread_id):
        return compiled_graph.invoke(
            state,
            config={"configurable": {"thread_id": state.thread_id}},
            context=context,
        )


@cl.on_message
async def on_message(message: cl.Message) -> None:
    thread_id = cl.user_session.get("thread_id")
    new_state = AgentState(query=message.content, thread_id=thread_id)

    try:
        result = await cl.make_async(_run_query)(new_state, app_context)
    except Exception:
        logger.exception("query failed: thread_id=%s", thread_id)
        await cl.Message(content="⚠️ エラーが発生しました。時間をおいて再度お試しください。").send()
        return

    final_answer: str = result["final_answer"]
    degraded: bool = result["degraded"]
    status = cost_guard.check()

    prefix = ""
    if degraded:
        prefix = "⚠️ コスト上限のため、今回はローカルLLMのみの回答です（品質未保証）。\n\n"
    elif status.warn_triggered:
        prefix = f"⚠️ 今月のコストが警告閾値に近づいています（${status.total_usd:.2f}）。\n\n"

    await cl.Message(content=prefix + final_answer).send()

    query_history.record(
        query=message.content,
        final_answer=final_answer,
        agents=[call.agent for call in result["agent_calls"]],
        cost_usd=result["cost_so_far_usd"],
        qa_evaluation=result["qa_evaluation"],
        degraded=degraded,
        used_fallback=result["used_fallback"],
        thread_id=thread_id,
    )
