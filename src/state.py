"""LangGraphのStateGraphに渡すAgentStateの定義。

Pydantic BaseModelを採用する(TypedDictではなく)。理由:
- Phase 2で書かれるノード本体が不正な部分更新を返しても実行時バリデーションで検知できる
- QAEvaluation等、このプロジェクトの他の構造化出力と規約を揃えられる

conversation_history以外のフィールドにreducerは付けない。このグラフは単一経路(fan-outなし)
のため、各ターンではノードが値を上書きするだけで十分。
"""

from __future__ import annotations

import operator
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field

Route = Literal["research", "analyst", "nutrition", "map"]


class QAEvaluation(BaseModel):
    """QA Agentの構造化評価結果(dev_plan.md 3.2)。ホリスティックな1点数ではなく、
    個別チェック+根拠に分解する(自己贔屓バイアス・閾値の不安定さを避けるため)。

    ここ(state.py)で定義するのは、AgentStateがこの型に依存するため。
    実際にこれを生成するagents/qa.py(Phase 2)はここからimportする。
    """

    factual_grounding: bool
    constraint_satisfied: bool
    hallucination_flag: bool
    citation_check: bool
    reasoning: str


class ConversationTurn(BaseModel):
    """会話継続(真のフォローアップ質問対応)用に、1ターン分を要約して記録する。"""

    query: str
    final_answer_summary: str
    route: Route | None
    timestamp: datetime


class AgentCallRecord(BaseModel):
    """Managerループ内で1つの専門エージェントを呼んだ記録(dev_plan.md 2.8節)。

    このターン内でのみ意味を持つ一時データ。agent_calls/citationsと同様、
    operator.addリデューサは付けない(次ターン開始時に空へ上書きリセットする必要があるため)。
    """

    agent: Route
    instruction: str
    output: str
    citations: list[str] = Field(default_factory=list)


class AgentState(BaseModel):
    query: str
    thread_id: str

    # 複数ターンにまたがって蓄積される唯一のフィールド。
    conversation_history: Annotated[list[ConversationTurn], operator.add] = Field(default_factory=list)

    # 以下はターンごとの一時フィールド。Managerノードが「新しいターンの開始」時
    # (loop_count == 0を代理指標とする。manager.py参照)に明示的にリセットする。
    # checkpointerが前ターンの状態を保持したまま次のinvoke()にマージするため、
    # リセットを怠ると前ターンのqa_evaluation/degraded等が新しいターンに漏れる。
    route: Route | None = None
    route_reasoning: str | None = None
    agent_name: str | None = None
    agent_output: str | None = None
    # 上書きではなく、このターン内でエージェントを呼ぶたびに累積する(manager.py/dev_plan.md 2.8節)。
    citations: list[str] = Field(default_factory=list)
    qa_evaluation: QAEvaluation | None = None

    # Manager主導のループ制御用の一時フィールド(dev_plan.md 2.8節)。
    manager_action: Literal["call_agent", "finalize"] | None = None
    manager_instruction: str | None = None
    loop_count: int = 0
    agent_calls: list[AgentCallRecord] = Field(default_factory=list)
    manager_finalized: bool = False

    # このクエリ1回分のコストのみ。CostGuardのハード上限判定はSQLite側の期間累計を見るため、
    # このフィールドは判定には使わない(query_history記録用)。
    cost_so_far_usd: float = 0.0
    cost_guard_blocked: bool = False

    used_fallback: bool = False
    degraded: bool = False
    final_answer: str | None = None
