"""LM StudioのOpenAI互換APIを呼ぶための共有ヘルパー。

response_format(JSON Schema)による構造化出力を使う。OpenAI SDKの
client.chat.completions.parse()がPydanticモデルを直接受け取り、レスポンスの
パース・バリデーションまで行う(2026-08-23時点、このサンドボックスからLM Studioへの
疎通が取れず未検証。dev_plan.md参照)。
"""

from __future__ import annotations

from collections.abc import Sequence

from openai import OpenAI
from openai.types.chat import ChatCompletionMessageParam
from pydantic import BaseModel

from src.config import Settings
from src.telemetry import traced_call


class LLMOutputError(RuntimeError):
    """LLMが要求した構造化出力を返さなかった場合(refusal等)に送出する。"""


def get_lm_studio_client(settings: Settings) -> OpenAI:
    """LM StudioはAPIキー認証を必要としないが、OpenAI SDKは必須引数として要求するためダミー値を渡す。"""
    return OpenAI(base_url=str(settings.secrets.lm_studio_base_url), api_key="lm-studio")


def structured_completion[T: BaseModel](
    client: OpenAI,
    *,
    model: str,
    messages: Sequence[ChatCompletionMessageParam],
    response_model: type[T],
    temperature: float = 0.0,
) -> T:
    """response_format(JSON Schema)を使い、response_model型で検証済みの構造化出力を得る。

    LM Studio(ローカル推論)は無料のためコストは記録しない。トークン数のみLangfuseのgenerationとして計測する。
    """
    with traced_call(
        f"lm_studio.{response_model.__name__}", as_type="generation", model=model
    ) as obs:
        completion = client.chat.completions.parse(
            model=model,
            messages=messages,
            response_format=response_model,
            temperature=temperature,
        )
        message = completion.choices[0].message
        if message.parsed is None:
            raise LLMOutputError(
                f"LM Studio returned no parsed {response_model.__name__} "
                f"(refusal={message.refusal!r})"
            )

        usage = completion.usage
        if usage is not None:
            obs.update(
                usage_details={"input": usage.prompt_tokens, "output": usage.completion_tokens},
                output=message.parsed.model_dump(),
            )

        return message.parsed
