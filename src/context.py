"""StateGraphのcontext_schema。graph.pyとagents/*.pyの両方から参照されるため、
循環importを避けて独立モジュールに置く。

lm_studio_client/serper_clientはmain.py(Phase 4)で1度だけ構築してここに渡す想定
(ノードごとに使い捨てで作らない。SQLite接続やhttpxのコネクションプールを再利用するため)。
"""

from __future__ import annotations

from dataclasses import dataclass

from anthropic import Anthropic
from openai import OpenAI

from src.config import Settings
from src.telemetry import CostGuard
from src.tools.maps import SerperMapsClient
from src.tools.serper import SerperClient


@dataclass
class AppContext:
    settings: Settings
    cost_guard: CostGuard
    lm_studio_client: OpenAI
    serper_client: SerperClient
    maps_client: SerperMapsClient
    anthropic_client: Anthropic
