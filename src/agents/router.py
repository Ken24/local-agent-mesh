"""Router Agent: クエリを4種の専門エージェントのいずれかへ振り分ける。

LM Studio(Gemma 4 26B A4B)にresponse_format(JSON Schema)で構造化出力させ、
route + reasoningを得る。2026-08-23時点、このサンドボックスからLM Studioへの疎通が
取れず未検証(dev_plan.md参照)。
"""

from __future__ import annotations

from typing import Any

from langgraph.runtime import Runtime
from pydantic import BaseModel

from src.llm_client import structured_completion
from src.prompts import build_system_prompt, recent_context
from src.state import AgentState, Route

_ROUTER_SYSTEM_PROMPT = """You are the routing agent for a local research assistant.
Classify the user's query into exactly one of these categories:
- "research": general web research, current events, factual lookups requiring web search
- "analyst": pure reasoning/analysis tasks that need no external data (comparisons, \
frameworks, business analysis drafts)
- "nutrition": recipes or nutrition questions, especially for children/families
- "map": questions about places, nearby spots, or location-based search

Respond with your best single classification and a short reasoning."""


class RouterDecision(BaseModel):
    route: Route
    reasoning: str


def _build_messages(state: AgentState) -> list[dict[str, str]]:
    system = build_system_prompt(_ROUTER_SYSTEM_PROMPT, includes_external_content=False)
    context = recent_context(state)
    user_content = f"{context}\n\nQuery: {state.query}" if context else state.query
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]


def router_node(state: AgentState, runtime: Runtime[Any]) -> dict[str, Any]:
    """毎ターンの実行冒頭で、conversation_history以外の一時フィールドを全てデフォルト値へ
    リセットして返す(graph.pyのrouter_nodeスタブに記載していた契約)。checkpointerが前ターンの
    状態を保持したまま次のinvoke()にマージするため、これを怠ると前ターンの値が漏れる。"""
    ctx = runtime.context
    decision = structured_completion(
        ctx.lm_studio_client,
        model=ctx.settings.secrets.lm_studio_model,
        messages=_build_messages(state),
        response_model=RouterDecision,
    )

    return {
        "route": decision.route,
        "route_reasoning": decision.reasoning,
        "agent_name": None,
        "agent_output": None,
        "citations": [],
        "qa_evaluation": None,
        "cost_so_far_usd": 0.0,
        "cost_guard_blocked": False,
        "used_fallback": False,
        "degraded": False,
        "final_answer": None,
    }
