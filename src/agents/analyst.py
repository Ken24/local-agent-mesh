"""Analyst Agent: 外部API不要の純粋推論(論点分解・MECE・比較テーブル等の構造化ドラフト生成)。

2026-08-23時点、このサンドボックスからLM Studioへの疎通が取れず未検証(dev_plan.md参照)。
"""

from __future__ import annotations

from typing import Any

from langgraph.runtime import Runtime
from pydantic import BaseModel

from src.llm_client import structured_completion
from src.prompts import build_system_prompt, prior_findings_block, recent_context
from src.state import AgentCallRecord, AgentState

_ANALYST_SYSTEM_PROMPT = """You are a business/domain analyst. Given the user's query, produce a
structured, well-reasoned analysis: break down the problem, apply frameworks like MECE where
useful, and include comparison tables in markdown where they clarify the answer. You have no
tools of your own; if findings from other agents (e.g. web research) are provided below, ground
your analysis in them. Otherwise rely on your own knowledge and reasoning."""


class AnalystOutput(BaseModel):
    answer: str


def _effective_instruction(state: AgentState) -> str:
    return state.manager_instruction or state.query


def _build_messages(state: AgentState) -> list[dict[str, str]]:
    system = build_system_prompt(_ANALYST_SYSTEM_PROMPT, includes_external_content=True)
    context = recent_context(state)
    findings = prior_findings_block(state)
    instruction = _effective_instruction(state)
    user_content = f"Query: {instruction}"
    if findings:
        user_content = f"{findings}\n\n{user_content}"
    if context:
        user_content = f"{context}\n\n{user_content}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]


def analyst_node(state: AgentState, runtime: Runtime[Any]) -> dict[str, Any]:
    ctx = runtime.context
    instruction = _effective_instruction(state)
    result = structured_completion(
        ctx.lm_studio_client,
        model=ctx.settings.secrets.lm_studio_model,
        messages=_build_messages(state),
        response_model=AnalystOutput,
    )
    return {
        "agent_name": "analyst",
        "agent_output": result.answer,
        "agent_calls": state.agent_calls
        + [AgentCallRecord(agent="analyst", instruction=instruction, output=result.answer)],
    }
