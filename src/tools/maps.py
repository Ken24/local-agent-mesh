"""Serper Places API クライアント。設計はtools/serper.pyと同一パターン
(4xxはリトライしない、キャッシュヒット時は無課金、CostGuardへ実測コストを記録、
返すテキストはprompts.wrap_external_contentでラップ)。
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

SERPER_PLACES_URL = "https://google.serper.dev/places"
SERPER_COST_USD = 0.001
_PROVIDER = "serper_places"


class SerperPlaceResult(BaseModel):
    title: str
    address: str
    rating: float | None
    description: str  # wrap_external_content適用済み


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return False


class SerperMapsClient:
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

    def search_places(
        self, query: str, *, gl: str | None = None, hl: str | None = None
    ) -> list[SerperPlaceResult]:
        """周辺・位置情報の検索を実行する。キャッシュヒット時は課金・HTTPリクエストなしで返す。"""
        params: dict = {"gl": gl, "hl": hl}

        cached = self._cache.get(_PROVIDER, query, params)
        if cached is not None:
            logger.debug("serper places cache hit: query=%r", query)
            return [SerperPlaceResult.model_validate(item) for item in cached]

        body: dict = {"q": query}
        if gl:
            body["gl"] = gl
        if hl:
            body["hl"] = hl

        with traced_call(
            "serper.places", as_type="tool", metadata={"provider": "serper_places", "query": query}
        ) as obs:
            raw = self._post(SERPER_PLACES_URL, body)
            obs.update(output=raw, cost_details={"total": SERPER_COST_USD})

        self._cost_guard.record_cost(
            source="serper", amount_usd=SERPER_COST_USD, metadata={"query": query, "type": "places"}
        )

        results = [
            SerperPlaceResult(
                title=item.get("title", ""),
                address=item.get("address", ""),
                rating=item.get("rating"),
                description=wrap_external_content(
                    item.get("description", "") or item.get("category", ""), source="map_result"
                ),
            )
            for item in raw.get("places", [])
        ]
        self._cache.set(_PROVIDER, query, params, [r.model_dump() for r in results])
        return results

    def close(self) -> None:
        self._client.close()
