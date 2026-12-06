import json
import re
from contextlib import closing
from datetime import date

import httpx
import pytest

from ideascout import llm
from ideascout.config import PROJECT_ROOT, Settings
from ideascout.llm import DeepSeekClient, LLMBudgetError, LLMError, load_prompt


@pytest.fixture
def mock_client(monkeypatch):
    delays = []
    monkeypatch.setattr(llm.time, "sleep", delays.append)

    def create(handler, budget=300):
        client = DeepSeekClient(
            "fixture", "https://test.local", "deepseek-chat", budget
        )
        client.close()
        client._client = httpx.Client(
            base_url="https://test.local",
            transport=httpx.MockTransport(handler),
        )
        return client, delays

    return create


def completion(content='{"relevant": true}', tokens=17):
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": content}}],
            "usage": {"total_tokens": tokens},
        },
    )


def test_json_mode_and_statistics(mock_client):
    def handle(request):
        assert request.url.path == "/chat/completions"
        assert json.loads(request.content) == {
            "model": "deepseek-chat",
            "messages": [{"role": "user", "content": "请输出 JSON"}],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
            "max_tokens": 800,
        }
        return completion()

    client, _ = mock_client(handle, budget=1)
    assert client.chat_json("请输出 JSON", 800) == {"relevant": True}
    assert client.calls_today == 1
    assert client.tokens_today == 17
    with pytest.raises(LLMBudgetError, match="每日调用上限"):
        client.chat_json("请输出 JSON", 800)


def test_malformed_json_retries_count_towards_usage(mock_client):
    results = iter([completion("invalid"), completion("[]"), completion()])
    client, delays = mock_client(lambda _: next(results))
    assert client.chat_json("JSON") == {"relevant": True}
    assert delays == [2, 4]
    assert (client.calls_today, client.tokens_today) == (3, 51)


def test_billing_token_breakdown_includes_a_response_with_bad_json(mock_client):
    def handle(_):
        response = completion("invalid" if not seen else '{"relevant":true}')
        seen.append(response)
        body = response.json()
        body["usage"].update(
            prompt_cache_hit_tokens=3, prompt_cache_miss_tokens=10, completion_tokens=4
        )
        return httpx.Response(200, json=body)

    seen = []
    client, _ = mock_client(handle)
    assert client.chat_json("JSON") == {"relevant": True}
    assert client.token_breakdown == {
        "prompt_cache_hit_tokens": 6,
        "prompt_cache_miss_tokens": 20,
        "completion_tokens": 8,
        "responses_with_breakdown": 2,
    }


def test_default_llm_quota_stops_at_five_hundred():
    assert Settings.model_fields["max_llm_calls_per_day"].default == 500
    transport = httpx.MockTransport(lambda _: completion())
    with closing(
        DeepSeekClient("", "https://test.local", "deepseek-chat", transport=transport)
    ) as client:
        writes = []
        today = date.today()
        client.restore_usage(today, 499, 12, lambda *args: writes.append(args))
        assert client.chat_json("JSON") == {"relevant": True}
        with pytest.raises(LLMBudgetError, match="每日调用上限"):
            client.chat_json("JSON")
        assert writes == [(today, 500, 12), (today, 500, 29)]


def test_transport_and_5xx_retries_then_error(mock_client):
    seen = []

    def handle(request):
        seen.append(request)
        if len(seen) == 1:
            raise httpx.ConnectError("模拟")
        return httpx.Response(503)

    client, delays = mock_client(handle)
    with pytest.raises(LLMError, match="503"):
        client.chat_json("JSON")
    assert len(seen) == client.calls_today == 4
    assert delays == [2, 4, 8]


def test_restore_daily_usage_and_no_retry_for_bad_credentials(mock_client):
    client, delays = mock_client(lambda _: httpx.Response(401), budget=3)
    writes = []
    day = date.today()
    client.restore_usage(day, 1, 12, lambda *args: writes.append(args))
    with pytest.raises(LLMError, match="401"):
        client.chat_json("JSON")
    assert writes == [(day, 2, 12)]
    assert not delays


def test_prompt_files_match_document_byte_for_byte():
    source = (PROJECT_ROOT / "docs/02-AI分析层.md").read_bytes()
    bodies = re.findall(rb"```markdown\n(.*?)```", source, re.DOTALL)
    names = ("01-classify", "02-normalize-tags", "03-score")
    assert len(bodies) == len(names)
    for name, body in zip(names, bodies, strict=True):
        prompt = load_prompt(name).encode()
        body = re.sub(rb"^<!--[^\n]*-->\n", b"", body, count=1)
        prompt_body = prompt.split(b"\n", 1)[1]
        assert prompt_body == body
        assert prompt.startswith(b"<!-- v")
    with pytest.raises(FileNotFoundError):
        load_prompt("missing")
