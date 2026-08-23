"""Map Researcher Agent: 場所検索クエリ最適化 → Serper Places検索 → 回答合成。
設計はagents/researcher.pyと同一パターン。

2026-08-23時点、このサンドボックスからLM Studioへの疎通が取れず未検証(dev_plan.md参照)。
"""

from __future__ import annotations

from typing import Any

from langgraph.runtime import Runtime
from pydantic import BaseModel

from src.llm_client import structured_completion
from src.prompts import build_system_prompt, recent_context
from src.state import AgentState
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


def _build_query_plan_messages(state: AgentState) -> list[dict[str, str]]:
    system = build_system_prompt(_QUERY_PLAN_SYSTEM_PROMPT, includes_external_content=False)
    context = recent_context(state)
    user_content = f"{context}\n\nQuery: {state.query}" if context else state.query
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]


def _build_synthesis_messages(
    state: AgentState, results: list[SerperPlaceResult]
) -> list[dict[str, str]]:
    system = build_system_prompt(_SYNTHESIS_SYSTEM_PROMPT, includes_external_content=True)
    context = recent_context(state)
    results_block = "\n\n".join(
        f"[{i + 1}] {r.title} — {r.address} (rating: {r.rating})\n{r.description}"
        for i, r in enumerate(results)
    )
    user_content = f"Query: {state.query}\n\nPlaces:\n{results_block}"
    if context:
        user_content = f"{context}\n\n{user_content}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]


def map_node(state: AgentState, runtime: Runtime[Any]) -> dict[str, Any]:
    ctx = runtime.context
    model = ctx.settings.secrets.lm_studio_model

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

    return {
        "agent_name": "map_agent",
        "agent_output": synthesis.answer,
        "citations": [r.description for r in results],
    }
