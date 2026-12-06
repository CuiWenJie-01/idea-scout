import httpx
import pytest


@pytest.fixture(autouse=True)
def block_real_http(monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("测试须使用 mock 或 fixture")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reject)
