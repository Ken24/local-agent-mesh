"""Researcher Agent: 検索キーワード最適化 → Serper検索 → スニペット要約・エビデンス抽出。

2026-08-23時点、このサンドボックスからLM Studioへの疎通が取れず未検証(dev_plan.md参照)。
"""

from __future__ import annotations

from typing import Any

from langgraph.runtime import Runtime
from pydantic import BaseModel

from src.llm_client import structured_completion
from src.prompts import build_system_prompt, prior_findings_block, recent_context
from src.state import AgentCallRecord, AgentState
from src.tools.serper import SerperSearchResult

_QUERY_PLAN_SYSTEM_PROMPT = """You generate an optimized web search query for a research assistant.
Given the user's question, produce a concise, effective search-engine query (not necessarily a
full sentence) that will surface the most relevant results."""

_SYNTHESIS_SYSTEM_PROMPT = """You are a research assistant. Given the user's query and a list of
web search results (each wrapped in <search_result> tags), synthesize a clear, accurate answer.
Only make claims that are supported by the search results provided."""


class SearchQueryPlan(BaseModel):
    query: str


class ResearchSynthesis(BaseModel):
    answer: str


def _effective_instruction(state: AgentState) -> str:
    return state.manager_instruction or state.query


def _build_query_plan_messages(state: AgentState) -> list[dict[str, str]]:
    system = build_system_prompt(_QUERY_PLAN_SYSTEM_PROMPT, includes_external_content=False)
    context = recent_context(state)
    user_content = f"{context}\n\nQuery: {_effective_instruction(state)}" if context else _effective_instruction(state)
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]


def _build_synthesis_messages(
    state: AgentState, results: list[SerperSearchResult]
) -> list[dict[str, str]]:
    system = build_system_prompt(_SYNTHESIS_SYSTEM_PROMPT, includes_external_content=True)
    context = recent_context(state)
    findings = prior_findings_block(state)
    results_block = "\n\n".join(
        f"[{i + 1}] {r.title} ({r.link})\n{r.snippet}" for i, r in enumerate(results)
    )
    user_content = f"Query: {_effective_instruction(state)}\n\nSearch results:\n{results_block}"
    if findings:
        user_content = f"{findings}\n\n{user_content}"
    if context:
        user_content = f"{context}\n\n{user_content}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]


def researcher_node(state: AgentState, runtime: Runtime[Any]) -> dict[str, Any]:
    ctx = runtime.context
    model = ctx.settings.secrets.lm_studio_model
    instruction = _effective_instruction(state)

    plan = structured_completion(
        ctx.lm_studio_client,
        model=model,
        messages=_build_query_plan_messages(state),
        response_model=SearchQueryPlan,
    )
    results = ctx.serper_client.search(plan.query)
    synthesis = structured_completion(
        ctx.lm_studio_client,
        model=model,
        messages=_build_synthesis_messages(state, results),
        response_model=ResearchSynthesis,
    )
    citations = [f"{r.title} — {r.link}" for r in results]

    return {
        "agent_name": "researcher",
        "agent_output": synthesis.answer,
        "citations": state.citations + citations,
        "agent_calls": state.agent_calls
        + [
            AgentCallRecord(
                agent="research", instruction=instruction, output=synthesis.answer, citations=citations
            )
        ],
    }
