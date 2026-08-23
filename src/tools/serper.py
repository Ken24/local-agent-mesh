"""Serper API (Google Search) クライアント。

- 4xx(認証エラー・不正リクエスト)はリトライしない。5xx・接続エラーのみ指数バックオフでリトライする
  (Serperは有料API課金のあるサービスのため、無駄なリトライで課金を増やさない)
- キャッシュヒット時はHTTPリクエストを行わず、CostGuardへの記録もスキップする
- 実際にAPIを叩いた場合のみ CostGuard.record_cost で実測コスト($0.001/req)を記録する
- 返すスニペットは prompts.wrap_external_content でデリミタラップ済み
  (プロンプトインジェクション対策。dev_plan.md 3.5節)
"""

from __future__ import annotations

import logging

import httpx
from pydantic import BaseModel
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from src.prompts import wrap_external_content
from src.telemetry import CostGuard, traced_call
from src.tools.cache import SearchCache

logger = logging.getLogger(__name__)

SERPER_SEARCH_URL = "https://google.serper.dev/search"
SERPER_COST_USD = 0.001
_PROVIDER = "serper_search"


class SerperSearchResult(BaseModel):
    title: str
    link: str
    snippet: str  # wrap_external_content適用済み


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return False


class SerperClient:
    def __init__(
        self,
        api_key: str,
        cache: SearchCache,
        cost_guard: CostGuard,
        *,
        timeout: float = 10.0,
    ) -> None:
        self._api_key = api_key
        self._cache = cache
        self._cost_guard = cost_guard
        self._client = httpx.Client(timeout=timeout)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        retry=retry_if_exception(_is_retryable),
        reraise=True,
    )
    def _post(self, url: str, json_body: dict) -> dict:
        response = self._client.post(
            url,
            json=json_body,
            headers={"X-API-KEY": self._api_key, "Content-Type": "application/json"},
        )
        response.raise_for_status()
        return response.json()

    def search(
        self,
        query: str,
        *,
        num: int = 10,
        gl: str | None = None,
        hl: str | None = None,
    ) -> list[SerperSearchResult]:
        """Web検索を実行する。キャッシュヒット時は課金・HTTPリクエストなしで即座に返す。"""
        params: dict = {"num": num, "gl": gl, "hl": hl}

        cached = self._cache.get(_PROVIDER, query, params)
        if cached is not None:
            logger.debug("serper cache hit: query=%r", query)
            return [SerperSearchResult.model_validate(item) for item in cached]

        body: dict = {"q": query, "num": num}
        if gl:
            body["gl"] = gl
        if hl:
            body["hl"] = hl

        with traced_call(
            "serper.search", as_type="tool", metadata={"provider": "serper", "query": query}
        ) as obs:
            raw = self._post(SERPER_SEARCH_URL, body)
            obs.update(output=raw, cost_details={"total": SERPER_COST_USD})

        self._cost_guard.record_cost(
            source="serper", amount_usd=SERPER_COST_USD, metadata={"query": query}
        )

        results = [
            SerperSearchResult(
                title=item.get("title", ""),
                link=item.get("link", ""),
                snippet=wrap_external_content(item.get("snippet", "")),
            )
            for item in raw.get("organic", [])
        ]
        self._cache.set(_PROVIDER, query, params, [r.model_dump() for r in results])
        return results

    def close(self) -> None:
        self._client.close()
