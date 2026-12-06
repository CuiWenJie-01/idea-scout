import json
import re
import time
from collections import Counter
from collections.abc import Callable
from datetime import date

import httpx

from .config import DEFAULT_LLM_CALLS_PER_DAY, PROJECT_ROOT

RETRY_DELAYS = (2, 4, 8)
BILLABLE_TOKEN_FIELDS = (
    "prompt_cache_hit_tokens",
    "prompt_cache_miss_tokens",
    "completion_tokens",
)


class LLMError(Exception):
    pass


class LLMBudgetError(LLMError):
    pass


class DeepSeekClient:
    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        max_calls_per_day: int | None = DEFAULT_LLM_CALLS_PER_DAY,
        timeout: float = 60.0,
        *,
        transport: httpx.BaseTransport | None = None,
        thinking: bool | None = None,
    ):
        if not api_key.strip() and transport is None:
            raise LLMError("请配置 DEEPSEEK_API_KEY")
        self._client = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"} if api_key else None,
            timeout=timeout,
            trust_env=False,
            transport=transport,
        )
        self._model = model
        self._thinking = thinking
        self._max_calls = max_calls_per_day
        self._day = date.today()
        self._calls = 0
        self._tokens = 0
        self._token_breakdown: Counter[str] = Counter()
        self._on_usage: Callable[[date, int, int], None] | None = None

    def close(self) -> None:
        self._client.close()

    def _rollover(self) -> None:
        today = date.today()
        if today != self._day:
            self._day, self._calls, self._tokens = today, 0, 0

    def restore_usage(
        self,
        day: date,
        calls: int,
        tokens: int,
        on_usage: Callable[[date, int, int], None],
    ) -> None:
        self._day, self._calls, self._tokens = day, calls, tokens
        self._on_usage = on_usage
        self._rollover()

    def _save_usage(self) -> None:
        if self._on_usage is not None:
            self._on_usage(self._day, self._calls, self._tokens)

    @property
    def calls_today(self) -> int:
        self._rollover()
        return self._calls

    @property
    def tokens_today(self) -> int:
        self._rollover()
        return self._tokens

    @property
    def token_breakdown(self) -> dict[str, int]:
        return dict(self._token_breakdown)

    def _request(
        self,
        method: str,
        path: str,
        *,
        decode: Callable[[dict], dict],
        body: dict | None = None,
    ) -> dict:
        for delay in (*RETRY_DELAYS, None):
            if body is not None:
                calls_today = self.calls_today
                if self._max_calls is not None and calls_today >= self._max_calls:
                    raise LLMBudgetError("DeepSeek 已达到每日调用上限")
                self._calls += 1
                self._save_usage()
            try:
                response = self._client.request(method, path, json=body)
            except httpx.TransportError as exc:
                problem = f"DeepSeek 网络请求失败：{type(exc).__name__}"
            else:
                status = response.status_code
                if 200 <= status < 300:
                    try:
                        data = response.json()
                        if not isinstance(data, dict):
                            raise TypeError("应为 JSON 对象")
                        return decode(data)
                    except (ValueError, TypeError, KeyError, IndexError):
                        problem = "DeepSeek 返回无效 JSON"
                else:
                    problem = f"DeepSeek 返回 HTTP {status}"
                    if status not in (408, 429) and status < 500:
                        raise LLMError(problem)
            if delay is None:
                raise LLMError(problem)
            time.sleep(delay)
        raise AssertionError("重试循环已结束")

    def health(self) -> dict:
        return self._request("GET", "/models", decode=lambda data: data)

    def _decode_chat(self, data: dict) -> dict:
        usage = data.get("usage")
        if isinstance(usage, dict):
            breakdown = {key: usage.get(key) for key in BILLABLE_TOKEN_FIELDS}
            if all(type(value) is int and value >= 0 for value in breakdown.values()):
                self._token_breakdown.update(breakdown)
                self._token_breakdown["responses_with_breakdown"] += 1
            tokens = usage.get("total_tokens")
            if isinstance(tokens, int) and tokens >= 0:
                self._tokens += tokens
                self._save_usage()
        result = json.loads(data["choices"][0]["message"]["content"])
        if not isinstance(result, dict):
            raise TypeError("应为 JSON 对象")
        return result

    def chat_json(self, prompt: str, max_tokens: int = 1200) -> dict:
        body = {
            "model": self._model,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
            "max_tokens": max_tokens,
        }
        if self._thinking is not None:
            body["thinking"] = {"type": "enabled" if self._thinking else "disabled"}
        return self._request(
            "POST",
            "/chat/completions",
            decode=self._decode_chat,
            body=body,
        )


def load_prompt(name: str) -> str:
    return (PROJECT_ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8")


def render_prompt(name: str, **values: object) -> str:
    return re.sub(
        r"\{([a-z_]+)\}",
        lambda match: str(values.get(match[1], match[0])),
        load_prompt(name),
    )
