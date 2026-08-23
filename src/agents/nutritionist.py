"""Nutritionist Agent: 子供・家族向けレシピ生成。プロンプト制約 + Pydanticバリデータの
二段構えのガードレールを適用する(dev_plan.md 3.2節)。

2026-08-23時点、このサンドボックスからLM Studioへの疎通が取れず未検証(dev_plan.md参照)。
"""

from __future__ import annotations

from typing import Any

from langgraph.runtime import Runtime
from pydantic import BaseModel, model_validator

from src.llm_client import structured_completion
from src.prompts import build_system_prompt, prior_findings_block, recent_context
from src.state import AgentCallRecord, AgentState

_NUTRITIONIST_SYSTEM_PROMPT = """You are a family/child nutrition and recipe assistant. Follow \
strict safety guardrails:
- Adjust food size/texture to the child's age when specified (e.g. avoid choking hazards such as \
whole nuts, grapes, or hard candy for infants/toddlers)
- Exclude unsafe ingredients for young children (raw honey under 1 year, raw/undercooked egg or \
fish, excessive spice/salt) unless the user explicitly asks for an adult-only recipe
- Keep seasoning/salt/sugar amounts appropriate for the stated age group
If the query gives no age/family context, treat it as a general family-friendly recipe request."""

# LLMの出力自体をプロンプトだけに頼らず機械的にもチェックする、防御的な二段目のガードレール。
_NG_KEYWORDS = ["蜂蜜", "はちみつ", "生卵", "生魚", "刺身", "ナッツ", "丸ごとの実"]


class NutritionistOutput(BaseModel):
    answer: str
    contains_allergen_warning: bool = False

    @model_validator(mode="after")
    def _flag_ng_keywords(self) -> NutritionistOutput:
        if any(keyword in self.answer for keyword in _NG_KEYWORDS):
            self.contains_allergen_warning = True
        return self


def _effective_instruction(state: AgentState) -> str:
    return state.manager_instruction or state.query


def _build_messages(state: AgentState) -> list[dict[str, str]]:
    system = build_system_prompt(_NUTRITIONIST_SYSTEM_PROMPT, includes_external_content=True)
    context = recent_context(state)
    findings = prior_findings_block(state)
    user_content = f"Query: {_effective_instruction(state)}"
    if findings:
        user_content = f"{findings}\n\n{user_content}"
    if context:
        user_content = f"{context}\n\n{user_content}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]


_ALLERGEN_WARNING_PREFIX = (
    "⚠️ このレシピにはアレルギー・安全性に注意が必要な食材が含まれている可能性があります。"
    "年齢・アレルギーの有無を確認してからお使いください。\n\n"
)


def nutritionist_node(state: AgentState, runtime: Runtime[Any]) -> dict[str, Any]:
    ctx = runtime.context
    instruction = _effective_instruction(state)
    result = structured_completion(
        ctx.lm_studio_client,
        model=ctx.settings.secrets.lm_studio_model,
        messages=_build_messages(state),
        response_model=NutritionistOutput,
    )
    answer = result.answer
    if result.contains_allergen_warning:
        # キーワード一致による機械的ガードレール(_flag_ng_keywords)を、実際にユーザーへ
        # 見える形で反映する。ここで捨てると安全判定を実装した意味がなくなるため。
        answer = _ALLERGEN_WARNING_PREFIX + answer

    return {
        "agent_name": "nutritionist",
        "agent_output": answer,
        "agent_calls": state.agent_calls
        + [AgentCallRecord(agent="nutrition", instruction=instruction, output=answer)],
    }
