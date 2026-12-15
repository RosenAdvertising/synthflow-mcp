"""Shared offline fixtures: a recording mock vendor and the contract adapter."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import pytest
import requests
from mcp import Client

from synthflow_mcp import client as client_module
from synthflow_mcp import server

SYNTHETIC_KEY = "synthetic-contract-key"

# Synthetic inputs only. Each entry holds the required arguments of one write
# or delete tool, without `confirm`.
TOOL_SAMPLES: dict[str, dict[str, Any]] = {
    "create_agent": {
        "name": "Synthetic intake agent",
        "system_prompt": "Synthetic script.",
    },
    "update_agent": {"agent_id": "synthetic-agent", "name": "Synthetic rename"},
    "delete_agent": {"agent_id": "synthetic-agent"},
    "provision_phone_number": {},
    "assign_agent_to_number": {
        "number_id": "synthetic-number",
        "agent_id": "synthetic-agent",
    },
    "initiate_call": {"agent_id": "synthetic-agent", "to_number": "+15555550123"},
    "create_knowledge_base": {
        "name": "Synthetic intake notes",
        "content": "Synthetic content.",
    },
}

PROMPT_SAMPLES: dict[str, dict[str, str]] = {
    "setup_offhours_intake_agent": {"firm_name": "Sample Law Group"},
    "triage_recent_calls": {"agent_id": "synthetic-agent"},
    "review_agent_performance": {},
}


class MockVendor:
    """Stands in for the Synthflow API at the `requests` session boundary.

    `requests` is append-only: one entry per HTTP request the client attempted,
    reads included. A preview that sends nothing therefore leaves it unchanged.
    """

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, Any, Any]] = []
        self.succeed()

    def succeed(self) -> None:
        self.status = 200
        self.headers: dict[str, str] = {}
        self.body = b'{"id": "synthetic-id", "success": true}'
        self.raises: Exception | None = None

    def fail(
        self,
        status: int,
        body: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status, self.body, self.headers = status, body.encode(), headers or {}
        self.raises = None

    def request(self, method, url, **kwargs):
        path = str(url).removeprefix(client_module.BASE_URL)
        self.requests.append(
            (str(method).upper(), path, kwargs.get("params"), kwargs.get("json"))
        )
        if self.raises is not None:
            raise self.raises
        response = requests.Response()
        response.status_code = self.status
        response.headers.update(self.headers)
        response._content = self.body
        return response


@pytest.fixture
def mock_vendor(monkeypatch: pytest.MonkeyPatch) -> MockVendor:
    vendor = MockVendor()
    monkeypatch.setenv("SYNTHFLOW_API_KEY", SYNTHETIC_KEY)
    monkeypatch.setattr(
        requests.Session,
        "request",
        lambda _session, method, url, **kwargs: vendor.request(method, url, **kwargs),
    )
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)
    return vendor


def result_text(result: Any) -> str:
    return "\n".join(
        part.text for part in result.content if getattr(part, "text", None)
    )


class GoldApp:
    """What the shared contract test reads. See its module docstring."""

    stdio = "synthflow_mcp.server:main"
    stdio_env = {
        "SYNTHFLOW_API_KEY": SYNTHETIC_KEY,
        "SYNTHFLOW_MCP_USE_KEYRING": "0",
        "SYNTHFLOW_MCP_TRANSPORT": "stdio",
    }
    tool_samples = TOOL_SAMPLES
    prompt_samples = PROMPT_SAMPLES

    def __init__(self, session: Client, vendor: MockVendor) -> None:
        self.server = server.mcp
        self.client = session
        self.vendor = vendor
        self.mutations = vendor.requests
        # Groups and paging bounds come from the server constants, never from
        # the served capabilities document they are compared with.
        self.metadata = {
            name: {
                "group": group,
                "pagination": (
                    server.LIST_PAGINATION if name in server.LIST_TOOL_NAMES else None
                ),
            }
            for name, group in server.TOOL_GROUPS.items()
        }

    async def error_probe(self, code: str, marker: str) -> str:
        """Simulate one failure that carries `marker`, return the public text."""
        private = f'{{"detail": "{marker}", "token": "{marker}"}}'
        tool, arguments = "who_am_i", {}
        if code == "AUTH_FAILED":
            self.vendor.fail(401, private)
        elif code == "PERMISSION_DENIED":
            self.vendor.fail(403, private)
        elif code == "NOT_FOUND":
            self.vendor.fail(404, private)
            tool, arguments = "get_agent", {"agent_id": "synthetic-agent"}
        elif code == "VALIDATION_ERROR":
            tool, arguments = "get_call", {"call_id": f"{marker}/.."}
        elif code == "RATE_LIMITED":
            self.vendor.fail(429, private, {"Retry-After": "120"})
        elif code == "UPSTREAM_ERROR":
            self.vendor.fail(500, private)
        elif code == "TIMEOUT":
            self.vendor.raises = requests.Timeout(marker)
        elif code == "UNSUPPORTED":
            self.vendor.fail(501, private)
        else:
            raise AssertionError(f"no simulated failure for {code}")
        try:
            result = await self.client.call_tool(tool, arguments)
        finally:
            self.vendor.succeed()
        assert result.is_error is True, f"{code} probe did not fail"
        return result_text(result)


@pytest.fixture
def gold_adapter(mock_vendor: MockVendor):
    @asynccontextmanager
    async def factory(_contract: dict[str, Any]):
        async with Client(server.mcp, cache=None) as session:
            yield GoldApp(session, mock_vendor)

    return factory
