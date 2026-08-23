"""QA Agent: ローカルLLMによる構造化評価 + (不合格時)Claude Fallback / Degraded。

評価はホリスティックな1点数ではなく、複数の構造化チェックに分解する
(dev_plan.md 2.2節。自己贔屓バイアス・閾値の不安定さを避けるため)。
qa_node/fallback_nodeともに、2026-08-23時点このサンドボックスからLM Studioへの疎通が
取れず未検証(dev_plan.md参照)。fallback_nodeのClaude呼び出しのみ実APIで疎通確認済み。
"""

from __future__ import annotations

from typing import Any

from langgraph.runtime import Runtime

from src.llm_client import structured_completion
from src.prompts import build_system_prompt, recent_context
from src.state import AgentState, QAEvaluation
from src.telemetry import traced_call

_QA_SYSTEM_PROMPT = """You are a QA evaluator for answers produced by a local research assistant.
Given the user's query and the candidate answer (which may cite external search snippets),
judge the answer on four independent checks. Do not average them into a single score —
evaluate each independently and explain your reasoning.

- factual_grounding: are factual claims backed by the provided context/citations?
- constraint_satisfied: does the answer satisfy any explicit constraints in the query \
(e.g. age restrictions, dietary constraints, location)?
- hallucination_flag: true if the answer contains claims that contradict or are not \
supported by the provided context.
- citation_check: if citations/snippets were provided, does the answer align with them? \
If no external content was used (e.g. pure analysis), treat this as true.

Be strict: when in doubt, prefer flagging an issue over letting it pass, since a missed \
problem is worse than an unnecessary retry."""

_FALLBACK_SYSTEM_PROMPT = """You are a quality-assurance fallback for a local research assistant.
The local model's answer failed a QA check. Given the query, the original answer, the QA
evaluator's concerns, and any citations, produce a corrected, high-quality answer."""

# claude-sonnet-5の導入価格($2/$10)は2026-08-31まで。それ以降は$3/$15に更新すること(dev_plan.md 2.1節)。
_PRICING_USD_PER_MTOK: dict[str, dict[str, float]] = {
    "claude-sonnet-5": {"input": 2.00, "output": 10.00},
    "claude-haiku-4-5": {"input": 1.00, "output": 5.00},
}


def _compute_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    rates = _PRICING_USD_PER_MTOK.get(model)
    if rates is None:
        raise ValueError(f"no pricing configured for model={model!r} (see _PRICING_USD_PER_MTOK)")
    return (input_tokens * rates["input"] + output_tokens * rates["output"]) / 1_000_000


def _citations_block(state: AgentState) -> str:
    return "\n".join(state.citations) if state.citations else "(no citations)"


def _build_qa_messages(state: AgentState) -> list[dict[str, str]]:
    system = build_system_prompt(_QA_SYSTEM_PROMPT, includes_external_content=True)
    context = recent_context(state)
    user_content = (
        f"Query: {state.query}\n\n"
        f"Candidate answer:\n{state.agent_output}\n\n"
        f"Citations/context:\n{_citations_block(state)}"
    )
    if context:
        user_content = f"{context}\n\n{user_content}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]


def qa_node(state: AgentState, runtime: Runtime[Any]) -> dict[str, Any]:
    ctx = runtime.context
    evaluation = structured_completion(
        ctx.lm_studio_client,
        model=ctx.settings.secrets.lm_studio_model,
        messages=_build_qa_messages(state),
        response_model=QAEvaluation,
    )
    return {"qa_evaluation": evaluation}


def fallback_node(state: AgentState, runtime: Runtime[Any]) -> dict[str, Any]:
    """QAが不合格かつCostGuardが予算内の場合に呼ばれる。Claudeで回答を再生成し、
    agent_outputを上書きしてused_fallback=Trueを返す。"""
    ctx = runtime.context
    model = ctx.settings.tunable.claude.fallback_model
    qa = state.qa_evaluation
    concerns = qa.reasoning if qa else "(no QA reasoning available)"

    system = build_system_prompt(_FALLBACK_SYSTEM_PROMPT, includes_external_content=True)
    user_content = (
        f"Query: {state.query}\n\n"
        f"Original answer:\n{state.agent_output}\n\n"
        f"QA concerns:\n{concerns}\n\n"
        f"Citations/context:\n{_citations_block(state)}"
    )

    with traced_call(f"claude_fallback.{model}", as_type="generation", model=model) as obs:
        response = ctx.anthropic_client.messages.create(
            model=model,
            max_tokens=4096,
            system=system,
            thinking={"type": "adaptive"},
            messages=[{"role": "user", "content": user_content}],
        )
        answer = "".join(block.text for block in response.content if block.type == "text")
        cost_usd = _compute_cost_usd(
            model, response.usage.input_tokens, response.usage.output_tokens
        )
        obs.update(
            usage_details={
                "input": response.usage.input_tokens,
                "output": response.usage.output_tokens,
            },
            cost_details={"total": cost_usd},
            output=answer,
        )

    ctx.cost_guard.record_cost(
        source="claude_fallback", amount_usd=cost_usd, metadata={"model": model}
    )

    return {"agent_output": answer, "used_fallback": True}


def degraded_node(state: AgentState, runtime: Runtime[Any]) -> dict[str, Any]:
    """CostGuardがハードブロック中のため、ローカルLLMの回答をそのまま返す(品質未保証)。
    ユーザーへの明示はPhase 4のCLI側がdegradedフラグを見て行う(データと表示を分離する)。"""
    return {"degraded": True}
