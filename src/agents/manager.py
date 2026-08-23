"""Manager Agent: 専門エージェントへの分類・振り分けに加え、最大loopまでの
マルチエージェント協調ループを制御する(dev_plan.md 2.8節)。

旧router.pyの単純な4分類ロジックを拡張したもの。1周目は必ずいずれかの専門エージェントを
呼び、2周目以降は「これまでの調査結果を踏まえて追加のエージェントが必要か、十分か」を
Manager自身に判断させる(自己申告のみに頼らず、max_loops到達時はコード側で強制的に
finalizeへ倒す。nutritionist.pyの_flag_ng_keywordsと同種の防御的ガード)。

QA不合格時の「Manager finalize」(QAのフィードバックを踏まえた1回限りのローカル再生成)
もこのモジュールに置く(概念上Managerの行動であるため。dev_plan.md 2.8節)。
"""

from __future__ import annotations

from typing import Any, Literal

from langgraph.runtime import Runtime
from pydantic import BaseModel

from src.context import AppContext
from src.llm_client import structured_completion
from src.prompts import (
    build_system_prompt,
    citations_block,
    prior_findings_block,
    recent_context,
)
from src.state import AgentState, Route

_INITIAL_SYSTEM_PROMPT = """You are the orchestrating manager for a local research assistant.
Classify the user's query into exactly one of these specialist agents and give it a concrete
instruction to work on:
- "research": general web research, current events, factual lookups requiring web search
- "analyst": pure reasoning/analysis tasks that need no external data (comparisons, \
frameworks, business analysis drafts)
- "nutrition": recipes or nutrition questions, especially for children/families
- "map": questions about places, nearby spots, or location-based search

You must choose exactly one agent to call now (action="call_agent"). You cannot finalize yet
since no agent has run this turn."""

_LOOP_SYSTEM_PROMPT = """You are the orchestrating manager for a local research assistant,
coordinating multiple specialist agents on a single user query. You have already gathered some
findings this turn (shown below, each wrapped in <agent_result> tags).

Decide whether the findings so far are sufficient to answer the user's query, or whether another
specialist agent should be called with a specific follow-up instruction (e.g. a nutrition recipe
that needs facts a research agent should look up first, or a research answer that needs an
analyst's structured framing).

- If sufficient: action="finalize".
- If not: action="call_agent" with the specialist to call ("research"/"analyst"/"nutrition"/"map") \
and a concrete instruction for it, building on the findings already gathered."""

_FINALIZE_SYSTEM_PROMPT = """You are the orchestrating manager for a local research assistant.
A QA reviewer flagged concerns with the candidate answer below. Given the user's query, the
candidate answer, the QA reviewer's concerns, and any citations, produce one corrected,
high-quality final answer. Do not request further research; work only with what is provided."""


class ManagerDecision(BaseModel):
    action: Literal["call_agent", "finalize"]
    agent: Route | None = None
    instruction: str | None = None
    reasoning: str


class ManagerFinalizeOutput(BaseModel):
    answer: str


_RESET_FIELDS: dict[str, Any] = {
    "agent_name": None,
    "agent_output": None,
    "citations": [],
    "qa_evaluation": None,
    "cost_so_far_usd": 0.0,
    "cost_guard_blocked": False,
    "used_fallback": False,
    "degraded": False,
    "final_answer": None,
    "agent_calls": [],
    "manager_finalized": False,
}


def _build_initial_messages(state: AgentState) -> list[dict[str, str]]:
    system = build_system_prompt(_INITIAL_SYSTEM_PROMPT, includes_external_content=False)
    context = recent_context(state)
    user_content = f"{context}\n\nQuery: {state.query}" if context else f"Query: {state.query}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]


def _build_loop_messages(state: AgentState) -> list[dict[str, str]]:
    system = build_system_prompt(_LOOP_SYSTEM_PROMPT, includes_external_content=True)
    context = recent_context(state)
    findings = prior_findings_block(state)
    user_content = f"Query: {state.query}\n\n{findings}"
    if context:
        user_content = f"{context}\n\n{user_content}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]


def manager_node(state: AgentState, runtime: Runtime[AppContext]) -> dict[str, Any]:
    """毎ターンの実行冒頭(loop_count == 0を代理指標とする)で、conversation_history以外の
    一時フィールドを全てデフォルト値へリセットして返す(2.4節の契約をManagerループ向けに
    拡張したもの)。Managerはターン内で複数回呼ばれるため、旧router_nodeと違い
    無条件リセットはできない。"""
    ctx = runtime.context
    reset = dict(_RESET_FIELDS) if state.loop_count == 0 else {}

    max_loops = ctx.settings.tunable.manager.max_loops
    if state.loop_count >= max_loops:
        return {
            **reset,
            "manager_action": "finalize",
            "route_reasoning": f"max_loops={max_loops} reached; forcing finalize",
        }

    if state.loop_count == 0:
        decision = structured_completion(
            ctx.lm_studio_client,
            model=ctx.settings.secrets.lm_studio_model,
            messages=_build_initial_messages(state),
            response_model=ManagerDecision,
        )
        if decision.action != "call_agent" or decision.agent is None or decision.instruction is None:
            raise ValueError(
                f"Manager must call an agent on the first turn, got action={decision.action!r} "
                f"agent={decision.agent!r} instruction={decision.instruction!r}"
            )
    else:
        decision = structured_completion(
            ctx.lm_studio_client,
            model=ctx.settings.secrets.lm_studio_model,
            messages=_build_loop_messages(state),
            response_model=ManagerDecision,
        )

    if decision.action == "finalize":
        return {**reset, "manager_action": "finalize", "route_reasoning": decision.reasoning}

    if decision.action != "call_agent" or decision.agent is None:
        raise ValueError(f"unrecognized manager decision: {decision!r}")

    return {
        **reset,
        "manager_action": "call_agent",
        "route": decision.agent,
        "manager_instruction": decision.instruction,
        "route_reasoning": decision.reasoning,
        "loop_count": state.loop_count + 1,
    }


def manager_finalize_node(state: AgentState, runtime: Runtime[AppContext]) -> dict[str, Any]:
    """QAが不合格だった場合に一度だけ呼ばれる。QAの懸念を踏まえてローカルLLMで
    agent_outputを1回だけ再生成する(新規エージェント呼び出しはしない)。
    manager_finalized=Trueを返し、2回目のQA不合格時はCostGuard経由の既存安全網
    (Claude Fallback/Degraded)へ倒す(graph.pyのroute_after_qa参照)。"""
    ctx = runtime.context
    qa = state.qa_evaluation
    concerns = qa.reasoning if qa else "(no QA reasoning available)"

    system = build_system_prompt(_FINALIZE_SYSTEM_PROMPT, includes_external_content=True)
    user_content = (
        f"Query: {state.query}\n\n"
        f"Candidate answer:\n{state.agent_output}\n\n"
        f"QA concerns:\n{concerns}\n\n"
        f"Citations/context:\n{citations_block(state)}"
    )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]

    result = structured_completion(
        ctx.lm_studio_client,
        model=ctx.settings.secrets.lm_studio_model,
        messages=messages,
        response_model=ManagerFinalizeOutput,
    )
    return {"agent_output": result.answer, "manager_finalized": True}
