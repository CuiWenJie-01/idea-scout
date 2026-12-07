import time
from urllib.parse import quote

import httpx

RETRY_DELAYS = (2, 4, 8)
POLL_TIMEOUT = 20 * 60


class GateCrawlerError(Exception):
    pass


class NeedLoginError(GateCrawlerError):
    def __init__(self, platform: str):
        self.platform = platform
        super().__init__(f"平台 {platform} 需要登录")


class RateLimitedError(GateCrawlerError):
    def __init__(self, platform: str, blocked_until: str | None):
        self.platform = platform
        self.blocked_until = blocked_until
        super().__init__(f"平台 {platform} 熔断至 {blocked_until or '未知'}")


class GateCrawlerClient:
    def __init__(
        self,
        base_url: str,
        timeout: float = 30.0,
        *,
        transport: httpx.BaseTransport | None = None,
    ):
        self._timeout = timeout
        self._client = httpx.Client(
            base_url=base_url,
            timeout=timeout,
            trust_env=False,
            transport=transport,
        )
        self.last_job_id: str | None = None

    def close(self) -> None:
        self._client.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        deadline: float | None = None,
        **kwargs,
    ) -> httpx.Response:
        for delay in (*RETRY_DELAYS, None):
            timeout = self._timeout
            if deadline is not None:
                timeout = min(timeout, deadline - time.monotonic())
                if timeout <= 0:
                    raise GateCrawlerError("任务轮询超过 20 分钟")
            try:
                response = self._client.request(method, path, timeout=timeout, **kwargs)
                if response.status_code < 500 or delay is None:
                    return response
            except httpx.TransportError as exc:
                if delay is None:
                    raise GateCrawlerError(
                        f"GateCrawler 网络请求失败：{type(exc).__name__}"
                    ) from exc
            if deadline is not None and time.monotonic() + delay >= deadline:
                raise GateCrawlerError("任务轮询超过 20 分钟")
            time.sleep(delay)
        raise AssertionError("重试循环已结束")

    @staticmethod
    def _object(response: httpx.Response, expected: int = 200) -> dict:
        if response.status_code != expected:
            raise GateCrawlerError(f"GateCrawler 返回 HTTP {response.status_code}")
        try:
            data = response.json()
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
        raise GateCrawlerError("GateCrawler 返回无效 JSON 对象")

    def health(self) -> dict:
        return self._object(self._request("GET", "/healthz"))

    def auth_status(self) -> dict:
        return self._object(self._request("GET", "/api/v1/auth/status"))

    def platforms(self) -> dict:
        return self._object(self._request("GET", "/api/v1/platforms"))

    def scrape(
        self,
        platform: str,
        keyword: str,
        count: int,
        max_comments: int = 10,
        page: int = 1,
    ) -> list[dict]:
        self.last_job_id = None
        response = self._request(
            "POST",
            "/api/v1/scrape",
            json={
                "platform": platform,
                "task": "search",
                "params": {
                    "keyword": keyword,
                    "count": count,
                    "page": page,
                    "max_comments": max_comments,
                    "get_comments": True,
                },
                "options": {"auth": "auto"},
            },
        )
        if response.status_code == 429:
            try:
                blocked_until = self.platforms()["platforms"][platform].get(
                    "blocked_until"
                )
            except (GateCrawlerError, KeyError, AttributeError, TypeError):
                blocked_until = None
            raise RateLimitedError(platform, blocked_until)
        if response.status_code == 422:
            raise GateCrawlerError("GateCrawler 返回 HTTP 422：请检查参数或平台")
        job_id = self._object(response, expected=202).get("job_id")
        if not isinstance(job_id, str) or not job_id:
            raise GateCrawlerError("GateCrawler 未返回 job_id")
        self.last_job_id = job_id
        return self._poll(job_id, platform)

    def _poll(self, job_id: str, platform: str) -> list[dict]:
        deadline = time.monotonic() + POLL_TIMEOUT
        delay = 3
        while time.monotonic() + delay < deadline:
            time.sleep(delay)
            path = f"/api/v1/jobs/{quote(job_id, safe='')}"
            job = self._object(self._request("GET", path, deadline=deadline))
            if time.monotonic() >= deadline:
                break
            status = job.get("status")
            if status == "need_login":
                raise NeedLoginError(platform)
            if status == "failed":
                raise GateCrawlerError(
                    f"采集任务失败：{job.get('error') or '没有错误详情'}"
                )
            if status == "success":
                result = job.get("result")
                if isinstance(result, list):
                    return result
                raise GateCrawlerError("采集结果缺少 Item 列表")
            if status not in ("queued", "running"):
                raise GateCrawlerError("采集任务返回未知状态")
            delay = min(delay + 2, 30)
        raise GateCrawlerError("任务轮询超过 20 分钟")
