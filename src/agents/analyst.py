"""Analyst Agent: 外部API不要の純粋推論(論点分解・MECE・比較テーブル等の構造化ドラフト生成)。

2026-08-23時点、このサンドボックスからLM Studioへの疎通が取れず未検証(dev_plan.md参照)。
"""

from __future__ import annotations

from typing import Any

from langgraph.runtime import Runtime
from pydantic import BaseModel

from src.llm_client import structured_completion
from src.prompts import build_system_prompt, recent_context
from src.state import AgentState

_ANALYST_SYSTEM_PROMPT = """You are a business/domain analyst. Given the user's query, produce a
structured, well-reasoned analysis: break down the problem, apply frameworks like MECE where
useful, and include comparison tables in markdown where they clarify the answer. No external
data is available; rely on your own knowledge and reasoning."""


class AnalystOutput(BaseModel):
    answer: str


def _build_messages(state: AgentState) -> list[dict[str, str]]:
    system = build_system_prompt(_ANALYST_SYSTEM_PROMPT, includes_external_content=False)
    context = recent_context(state)
    user_content = f"{context}\n\nQuery: {state.query}" if context else state.query
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]


def analyst_node(state: AgentState, runtime: Runtime[Any]) -> dict[str, Any]:
    ctx = runtime.context
    result = structured_completion(
        ctx.lm_studio_client,
        model=ctx.settings.secrets.lm_studio_model,
        messages=_build_messages(state),
        response_model=AnalystOutput,
    )
    return {"agent_name": "analyst", "agent_output": result.answer, "citations": []}
