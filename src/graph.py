"""StateGraphの配線(dev_plan.md 3.1/2.8節のmermaid図に対応)。

manager ⇄ {researcher|analyst|nutritionist|map_agent}  (Managerが自己判断でmax_loopsまで
    専門エージェントを呼び、finalizeと判断したらqaへ)
  → qa
    → (合格) finalize
    → (不合格、manager未finalize) manager_finalize → qa (QAへ差し戻し。2回目のQA判定)
    → (不合格、manager finalize済み) cost_guard_check → {fallback|degraded} → finalize → END

各ノード本体はagents/*.pyで実装済み。ここではグラフの形(ノード名・エッジ構成)と、
状態遷移だけで完結するcost_guard_check/finalizeの実装を確定させる。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime

from src.agents.analyst import analyst_node
from src.agents.manager import manager_finalize_node, manager_node
from src.agents.map_agent import map_node
from src.agents.nutritionist import nutritionist_node
from src.agents.qa import degraded_node, fallback_node, qa_node
from src.agents.researcher import researcher_node
from src.context import AppContext
from src.state import AgentState, ConversationTurn
from src.telemetry import traced_call

logger = logging.getLogger(__name__)

NODE_MANAGER = "manager"
NODE_RESEARCHER = "researcher"
NODE_ANALYST = "analyst"
NODE_NUTRITIONIST = "nutritionist"
NODE_MAP = "map_agent"
NODE_QA = "qa"
NODE_MANAGER_FINALIZE = "manager_finalize"
NODE_COST_GUARD = "cost_guard_check"
NODE_FALLBACK = "fallback"
NODE_DEGRADED = "degraded"
NODE_FINALIZE = "finalize"

_ROUTE_TO_NODE = {
    "research": NODE_RESEARCHER,
    "analyst": NODE_ANALYST,
    "nutrition": NODE_NUTRITIONIST,
    "map": NODE_MAP,
}

_FINAL_ANSWER_SUMMARY_MAX_CHARS = 1000


class GraphRoutingError(RuntimeError):
    """ノードが不正な状態(想定外のroute等)を返した場合に送出する。"""


# ノード本体は全てagents/*.pyで実装済み(router.py, researcher.py, analyst.py,
# nutritionist.py, map_agent.py, qa.py)。ここから先は状態遷移のみで完結するノード。


def cost_guard_check_node(state: AgentState, runtime: Runtime[AppContext]) -> dict[str, Any]:
    """CostGuardの期間累計を確認し、ハード上限到達時はLangfuseスパンを記録する。

    cost_so_far_usd(このクエリ単体のコスト)はここでは更新しない。
    CostGuardの期間累計とは別物であるため(state.py参照)。
    """
    status = runtime.context.cost_guard.check()
    if status.hard_blocked:
        with traced_call(
            "cost_guard.hard_block",
            as_type="span",
            metadata={"event": "cost_hard_limit_reached", "total_usd": status.total_usd},
        ):
            pass
        logger.warning("CostGuard hard limit reached: total_usd=%.2f", status.total_usd)
    elif status.warn_triggered:
        logger.warning("CostGuard warn threshold reached: total_usd=%.2f", status.total_usd)

    return {"cost_guard_blocked": status.hard_blocked}


def _append_references(answer: str, citations: list[str]) -> str:
    """引用をLLMの記述に任せず、コード側で確定的に本文末尾へ付与する
    (nutritionist.pyのNGキーワードガードレールと同種の、プロンプト任せにしない方式)。
    順序を保ったまま重複を除去する。"""
    unique = list(dict.fromkeys(citations))
    if not unique:
        return answer
    references = "\n".join(f"- {c}" for c in unique)
    return f"{answer}\n\n---\n参考:\n{references}"


def finalize_node(state: AgentState, runtime: Runtime[AppContext]) -> dict[str, Any]:
    """QA成功パス・Fallbackパス・Degradedパスの共通出口。
    agent_outputをfinal_answerとして確定し、蓄積済みcitationsを参考リンクとして本文末尾に
    付与した上で、conversation_historyへ1ターン分を追記する。"""
    final_answer = _append_references(state.agent_output or "", state.citations)
    summary = final_answer
    if len(summary) > _FINAL_ANSWER_SUMMARY_MAX_CHARS:
        summary = summary[:_FINAL_ANSWER_SUMMARY_MAX_CHARS] + "…"

    turn = ConversationTurn(
        query=state.query,
        final_answer_summary=summary,
        route=state.route,
        timestamp=datetime.now(UTC),
    )
    return {"final_answer": final_answer, "conversation_history": [turn]}


# --- 条件分岐 ---


def route_after_manager(state: AgentState, runtime: Runtime[AppContext]) -> str:
    if state.manager_action == "finalize":
        return NODE_QA
    if state.manager_action == "call_agent":
        if state.route is None or state.route not in _ROUTE_TO_NODE:
            raise GraphRoutingError(f"Manager produced unrecognized route={state.route!r}")
        return _ROUTE_TO_NODE[state.route]
    raise GraphRoutingError(f"Manager produced unrecognized manager_action={state.manager_action!r}")


def route_after_qa(state: AgentState, runtime: Runtime[AppContext]) -> str:
    qa = state.qa_evaluation
    if qa is None:
        raise GraphRoutingError("QA node did not populate qa_evaluation")

    qa_failed = qa.hallucination_flag or not (
        qa.factual_grounding and qa.constraint_satisfied and qa.citation_check
    )
    if not qa_failed:
        return NODE_FINALIZE
    if not state.manager_finalized:
        return NODE_MANAGER_FINALIZE
    return NODE_COST_GUARD


def route_after_cost_guard(state: AgentState, runtime: Runtime[AppContext]) -> str:
    return NODE_DEGRADED if state.cost_guard_blocked else NODE_FALLBACK


# --- グラフ構築 ---


def build_graph(checkpointer: SqliteSaver) -> CompiledStateGraph:
    g: StateGraph = StateGraph(AgentState, context_schema=AppContext)

    g.add_node(NODE_MANAGER, manager_node)
    g.add_node(NODE_RESEARCHER, researcher_node)
    g.add_node(NODE_ANALYST, analyst_node)
    g.add_node(NODE_NUTRITIONIST, nutritionist_node)
    g.add_node(NODE_MAP, map_node)
    g.add_node(NODE_QA, qa_node)
    g.add_node(NODE_MANAGER_FINALIZE, manager_finalize_node)
    g.add_node(NODE_COST_GUARD, cost_guard_check_node)
    g.add_node(NODE_FALLBACK, fallback_node)
    g.add_node(NODE_DEGRADED, degraded_node)
    g.add_node(NODE_FINALIZE, finalize_node)

    g.set_entry_point(NODE_MANAGER)
    g.add_conditional_edges(
        NODE_MANAGER,
        route_after_manager,
        [NODE_RESEARCHER, NODE_ANALYST, NODE_NUTRITIONIST, NODE_MAP, NODE_QA],
    )

    # 専門エージェントはQAへ直結せず、Managerへ戻す(自己判断でのループ継続/finalize判定のため)。
    for specialist in (NODE_RESEARCHER, NODE_ANALYST, NODE_NUTRITIONIST, NODE_MAP):
        g.add_edge(specialist, NODE_MANAGER)

    g.add_conditional_edges(
        NODE_QA, route_after_qa, [NODE_FINALIZE, NODE_MANAGER_FINALIZE, NODE_COST_GUARD]
    )
    g.add_edge(NODE_MANAGER_FINALIZE, NODE_QA)
    g.add_conditional_edges(
        NODE_COST_GUARD, route_after_cost_guard, [NODE_FALLBACK, NODE_DEGRADED]
    )
    g.add_edge(NODE_FALLBACK, NODE_FINALIZE)
    g.add_edge(NODE_DEGRADED, NODE_FINALIZE)
    g.add_edge(NODE_FINALIZE, END)

    return g.compile(checkpointer=checkpointer)
