"""Map Researcher Agent: 場所検索クエリ最適化 → Serper Places検索 → 回答合成。
設計はagents/researcher.pyと同一パターン。

2026-08-23時点、このサンドボックスからLM Studioへの疎通が取れず未検証(dev_plan.md参照)。
"""

from __future__ import annotations

from typing import Any

from langgraph.runtime import Runtime
from pydantic import BaseModel

from src.llm_client import structured_completion
from src.prompts import build_system_prompt, prior_findings_block, recent_context
from src.state import AgentCallRecord, AgentState
from src.tools.maps import SerperPlaceResult

_QUERY_PLAN_SYSTEM_PROMPT = """You generate an optimized place-search query for a research
assistant. Given the user's question about a location or nearby spot, produce a concise search
query naming the place type and area."""

_SYNTHESIS_SYSTEM_PROMPT = """You are a local-spot assistant. Given the user's query and a list of
places (each wrapped in <map_result> tags), synthesize a clear, accurate answer recommending
options with address/rating where relevant. Only make claims supported by the results provided."""


class PlaceQueryPlan(BaseModel):
    query: str


class MapSynthesis(BaseModel):
    answer: str


def _effective_instruction(state: AgentState) -> str:
    return state.manager_instruction or state.query


def _build_query_plan_messages(state: AgentState) -> list[dict[str, str]]:
    system = build_system_prompt(_QUERY_PLAN_SYSTEM_PROMPT, includes_external_content=False)
    context = recent_context(state)
    instruction = _effective_instruction(state)
    user_content = f"{context}\n\nQuery: {instruction}" if context else instruction
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]


def _build_synthesis_messages(
    state: AgentState, results: list[SerperPlaceResult]
) -> list[dict[str, str]]:
    system = build_system_prompt(_SYNTHESIS_SYSTEM_PROMPT, includes_external_content=True)
    context = recent_context(state)
    findings = prior_findings_block(state)
    results_block = "\n\n".join(
        f"[{i + 1}] {r.title} — {r.address} (rating: {r.rating})\n{r.description}"
        for i, r in enumerate(results)
    )
    user_content = f"Query: {_effective_instruction(state)}\n\nPlaces:\n{results_block}"
    if findings:
        user_content = f"{findings}\n\n{user_content}"
    if context:
        user_content = f"{context}\n\n{user_content}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]


def map_node(state: AgentState, runtime: Runtime[Any]) -> dict[str, Any]:
    ctx = runtime.context
    model = ctx.settings.secrets.lm_studio_model
    instruction = _effective_instruction(state)

    plan = structured_completion(
        ctx.lm_studio_client,
        model=model,
        messages=_build_query_plan_messages(state),
        response_model=PlaceQueryPlan,
    )
    results = ctx.maps_client.search_places(plan.query)
    synthesis = structured_completion(
        ctx.lm_studio_client,
        model=model,
        messages=_build_synthesis_messages(state, results),
        response_model=MapSynthesis,
    )
    citations = [f"{r.title} — {r.address}" for r in results]

    return {
        "agent_name": "map_agent",
        "agent_output": synthesis.answer,
        "citations": state.citations + citations,
        "agent_calls": state.agent_calls
        + [
            AgentCallRecord(
                agent="map", instruction=instruction, output=synthesis.answer, citations=citations
            )
        ],
    }
