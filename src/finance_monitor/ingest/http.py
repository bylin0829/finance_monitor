"""擷取共用的 HTTP 工具：限速與重試。

證交所對短時間大量請求會暫時封鎖 IP（回傳 HTML 而不是 JSON），所以每個來源都要限速，
遇到錯誤時等久一點再重試。
"""

import json
import logging
import time
from typing import Any

import httpx

log = logging.getLogger(__name__)

USER_AGENT = "finance-monitor/0.1 (personal research)"


class FetchError(RuntimeError):
    """重試後仍取不到可用的資料。"""


class NotFoundError(FetchError):
    """404：資源不存在（例：GDELT 偶爾缺某個 15 分鐘的檔案），不重試。"""


class ThrottledClient:
    """同一個來源的請求之間至少間隔 min_interval 秒；失敗時指數退避重試。"""

    def __init__(
        self,
        min_interval: float,
        *,
        retries: int = 3,
        backoff: float = 10.0,
        timeout: float = 60.0,
        user_agent: str | None = USER_AGENT,
        client: httpx.Client | None = None,
    ) -> None:
        self.min_interval = min_interval
        self.retries = retries
        self.backoff = backoff
        headers = {"User-Agent": user_agent} if user_agent else {}
        self._client = client or httpx.Client(
            timeout=timeout, headers=headers, follow_redirects=True
        )
        self._last_request = 0.0

    def _wait_turn(self) -> None:
        wait = self._last_request + self.min_interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.monotonic()

    def get_json(self, url: str, params: dict[str, str]) -> dict[str, Any]:
        return self._get(url, params, mode="json")

    def get_text(self, url: str, params: dict[str, str] | None = None) -> str:
        return self._get(url, params or {}, mode="text")

    def get_bytes(self, url: str, params: dict[str, str] | None = None) -> bytes:
        return self._get(url, params or {}, mode="bytes")

    def post_json(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        """POST JSON、回應也是 JSON 物件（例：期交所的即時行情介面）。"""
        return self._get(url, {}, mode="json", body=body)

    def _get(
        self, url: str, params: dict[str, str], *, mode: str, body: dict[str, Any] | None = None
    ) -> Any:
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            if attempt:
                delay = self.backoff * 3 ** (attempt - 1)
                log.warning("%s 失敗（%s），%.0f 秒後重試", url, last_error, delay)
                time.sleep(delay)
            self._wait_turn()
            try:
                # params 為空時不要傳：httpx 會用空的 params 取代網址裡原有的查詢字串
                if body is not None:
                    response = self._client.post(url, json=body)
                else:
                    response = self._client.get(url, params=params or None)
                if response.status_code == 404:
                    raise NotFoundError(f"{url} 不存在（404）")
                response.raise_for_status()
                if mode == "text":
                    return response.text
                if mode == "bytes":
                    return response.content
                payload = response.json()
            except (httpx.HTTPError, json.JSONDecodeError) as exc:
                last_error = exc
                continue
            if not isinstance(payload, dict):
                last_error = ValueError(f"預期 JSON 物件，收到 {type(payload).__name__}")
                continue
            return payload
        raise FetchError(f"{url} {params} 重試 {self.retries} 次仍失敗：{last_error}")

    def close(self) -> None:
        self._client.close()
