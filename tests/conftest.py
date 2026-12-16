from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from mcp import ClientSession
from mcp.client._memory import InMemoryTransport

from lawmatics_mcp import server


@dataclass
class MockResponse:
    status_code: int = 200
    json_data: Any = field(default_factory=lambda: {"data": {"id": "ok"}})
    headers: dict[str, str] = field(default_factory=dict)
    text: str = "{}"

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 400

    def json(self) -> Any:
        return self.json_data


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.setenv("LAWMATICS_MCP_CONFIG_DIR", str(tmp_path / ".lawmatics-mcp"))
    monkeypatch.setenv("LAWMATICS_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("LAWMATICS_CLIENT_ID", "client-id")
    monkeypatch.setenv("LAWMATICS_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("LAWMATICS_REDIRECT_URI", "http://localhost:8124/callback")


@pytest.fixture
def mock_requests(monkeypatch: pytest.MonkeyPatch):
    calls: list[dict[str, Any]] = []
    responses: list[MockResponse] = []

    def enqueue(
        status_code: int = 200,
        json_data: Any | None = None,
        headers: dict[str, str] | None = None,
        text: str = "{}",
    ) -> None:
        responses.append(
            MockResponse(
                status_code=status_code,
                json_data={"data": {"id": "ok"}} if json_data is None else json_data,
                headers=headers or {},
                text=text,
            )
        )

    def fake_request(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> MockResponse:
        calls.append(
            {
                "method": method,
                "url": url,
                "params": params or {},
                "json": json,
                "headers": headers or {},
                "kwargs": kwargs,
            }
        )
        if responses:
            return responses.pop(0)
        return MockResponse()

    monkeypatch.setattr(requests.sessions.Session, "request", fake_request)
    return calls, enqueue


@pytest.fixture
def gold_adapter(monkeypatch):
    @asynccontextmanager
    async def factory(contract):
        mutations = []
        responses = []

        def vendor(session, method, url, **kwargs):
            if method != "GET":
                mutations.append((method, url))
            if responses:
                response = responses.pop()
                if isinstance(response, Exception):
                    raise response
                return response
            return MockResponse(json_data={"data": [{"id": "example-id"}]})

        monkeypatch.setattr(requests.Session, "request", vendor)
        tools = await server.mcp.list_tools()
        samples = {
            tool.name: {key: "example-id" for key in tool.input_schema.get("required", [])}
            for tool in tools
            if tool.annotations.read_only_hint
        }
        samples["find_matter"] = {"email": "intake@example.com"}
        statuses = {
            "AUTH_FAILED": 401,
            "PERMISSION_DENIED": 403,
            "NOT_FOUND": 404,
            "VALIDATION_ERROR": 422,
            "RATE_LIMITED": 429,
            "UPSTREAM_ERROR": 503,
            "UNSUPPORTED": 405,
        }

        async def error_probe(code, marker):
            if code == "TIMEOUT":
                responses.append(requests.Timeout(marker))
            else:
                responses.append(
                    MockResponse(
                        statuses[code],
                        json_data={"error": marker},
                        text=marker,
                        headers={"Retry-After": marker},
                    )
                )
            result = await client.call_tool("get_matter", {"matter_id": marker})
            assert result.is_error and not responses
            return result.content[0].text

        async with InMemoryTransport(server.mcp) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()
                yield SimpleNamespace(
                    server=server.mcp,
                    client=client,
                    metadata={
                        tool.name: server.tool_metadata(tool.name) for tool in tools
                    },
                    prompt_samples={
                        "review_pipeline_health": {"days_stale": "21"},
                        "sweep_stale_follow_ups": {"days_stale": "10"},
                        "web_form_lead_review": {"form_uuid": "example-form"},
                        "duplicate_prospect_check": {
                            "name": "Example Applicant",
                            "phone": "202-555-0101",
                            "email": "intake@example.com",
                        },
                    },
                    tool_samples=samples,
                    mutations=mutations,
                    error_probe=error_probe,
                    stdio_env={"LAWMATICS_ACCESS_TOKEN": "example-token"},
                )

    return factory
