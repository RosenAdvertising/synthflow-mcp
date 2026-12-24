"""Annotations, request mapping and input checks for every write and delete tool.

Each write or delete tool is called once through the in-memory client and must
send exactly one request to the mock vendor. Annotations are the only safety
metadata: no tool takes an approval argument, and a blank required argument or
an invalid ID is refused with VALIDATION_ERROR before any request is built.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import Mock

import pytest
from mcp import Client
from mcp.server.context import ServerRequestContext
from mcp.server.session import ServerSession
from mcp.types import LATEST_PROTOCOL_VERSION, CallToolRequestParams, CallToolResult

from synthflow_mcp import server

VENDOR_PAYLOAD = {"id": "synthetic-id", "success": True}

# tool, arguments, and the single vendor request the call sends
# (method, path, JSON body).
WRITES = [
    (
        "create_agent",
        {"name": "Intake", "system_prompt": "Script"},
        (
            "POST",
            "/assistants",
            {
                "type": "outbound",
                "name": "Intake",
                "agent": {
                    "prompt": "Script",
                    "greeting_message": "Hello, how can I help you?",
                    "llm": "gpt-4.1",
                    "language": "en-US",
                },
            },
        ),
    ),
    (
        "update_agent",
        {"agent_id": "agent-1", "name": "Renamed"},
        ("PUT", "/assistants/agent-1", {"name": "Renamed"}),
    ),
    (
        "delete_agent",
        {"agent_id": "agent-1"},
        ("DELETE", "/assistants/agent-1", None),
    ),
    (
        "provision_phone_number",
        {"area_code": "212"},
        ("POST", "/numbers", {"country": "US", "area_code": "212"}),
    ),
    (
        "assign_agent_to_number",
        {"number_id": "num-1", "agent_id": "agent-1"},
        ("PATCH", "/numbers/num-1", {"agent_id": "agent-1"}),
    ),
    (
        "initiate_call",
        {"agent_id": "agent-1", "to_number": "+15555550123", "name": "Pat"},
        (
            "POST",
            "/calls",
            {"model_id": "agent-1", "phone": "+15555550123", "name": "Pat"},
        ),
    ),
    (
        "create_knowledge_base",
        {"name": "Intake notes", "content": "Text"},
        ("POST", "/knowledge-bases", {"name": "Intake notes", "content": "Text"}),
    ),
]
WRITE_IDS = [case[0] for case in WRITES]

READ = dict(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True
)
ADDITIVE = dict(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
)
OVERWRITE = dict(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True
)
# Outbound or irreversible effect: a call that cannot be recalled, a purchased
# number this server cannot release.
IRREVERSIBLE = dict(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True
)
EXPECTED_HINTS = {
    "who_am_i": READ,
    "list_agents": READ,
    "get_agent": READ,
    "create_agent": ADDITIVE,
    "update_agent": OVERWRITE,
    "delete_agent": OVERWRITE,
    "list_phone_numbers": READ,
    "get_phone_number": READ,
    "provision_phone_number": IRREVERSIBLE,
    "assign_agent_to_number": OVERWRITE,
    "list_calls": READ,
    "get_call": READ,
    "get_call_transcript": READ,
    "initiate_call": IRREVERSIBLE,
    "list_knowledge_bases": READ,
    "create_knowledge_base": ADDITIVE,
    "get_analytics": READ,
}


def call(name: str, arguments: dict[str, Any]):
    async def run():
        async with Client(server.mcp, cache=None) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(run())


def listed_tools() -> dict[str, dict[str, Any]]:
    async def run():
        async with Client(server.mcp, cache=None) as client:
            return (await client.list_tools()).tools

    return {
        tool.name: tool.model_dump(mode="json", by_alias=True, exclude_unset=True)
        for tool in asyncio.run(run())
    }


def text(result) -> str:
    return "\n".join(part.text for part in result.content)


def sent(vendor) -> list[tuple[str, str, Any]]:
    return [(method, path, body) for method, path, _params, body in vendor.requests]


def test_every_tool_sets_four_boolean_hints() -> None:
    tools = listed_tools()
    assert {name: tool["annotations"] for name, tool in tools.items()} == EXPECTED_HINTS
    for hints in EXPECTED_HINTS.values():
        assert all(type(value) is bool for value in hints.values())
    reads = [name for name, hints in EXPECTED_HINTS.items() if hints["readOnlyHint"]]
    assert len(tools) == 17 and len(reads) == 10
    assert len(WRITES) == 7 and "delete_agent" in WRITE_IDS


def test_no_tool_takes_an_approval_argument() -> None:
    for name, tool in listed_tools().items():
        assert "confirm" not in tool["inputSchema"]["properties"], name


def test_every_write_is_covered_by_a_case() -> None:
    mutating = {
        name
        for name, tool in listed_tools().items()
        if not tool["annotations"]["readOnlyHint"]
    }
    assert mutating == set(WRITE_IDS)


@pytest.mark.parametrize(("tool", "arguments", "request_sent"), WRITES, ids=WRITE_IDS)
def test_write_sends_exactly_one_request(
    mock_vendor, tool, arguments, request_sent
) -> None:
    result = call(tool, arguments)
    assert result.is_error is False, text(result)
    assert sent(mock_vendor) == [request_sent]
    assert text(result) == json.dumps(VENDOR_PAYLOAD, indent=2)


# Arguments no write or delete tool declares. An older client may still send an
# approval flag set to false, meaning "do not run yet": it must never execute.
UNDECLARED = [
    pytest.param({"confirm": False}, id="confirm-false"),
    pytest.param({"confirm": True}, id="confirm-true"),
    pytest.param({"confirm": "false"}, id="confirm-string"),
    pytest.param({"unexpected_option": "synthetic"}, id="unknown-argument"),
]


def call_over(mode: str, name: str, arguments: dict[str, Any]):
    async def run():
        async with Client(server.mcp, cache=None, mode=mode) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(run())


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("extra", UNDECLARED)
@pytest.mark.parametrize(("tool", "arguments", "request_sent"), WRITES, ids=WRITE_IDS)
def test_undeclared_write_argument_is_refused_with_zero_requests(
    mock_vendor, tool, arguments, request_sent, extra, mode
) -> None:
    result = call_over(mode, tool, {**arguments, **extra})
    assert result.is_error is True
    assert text(result) == server.UNKNOWN_ARGUMENT_MESSAGE
    assert mock_vendor.requests == []
    assert mock_vendor.mutations == []


def test_undeclared_argument_is_refused_at_the_protocol_handler(mock_vendor) -> None:
    context = ServerRequestContext(
        session=Mock(spec=ServerSession),
        lifespan_context={},
        protocol_version=LATEST_PROTOCOL_VERSION,
        method="tools/call",
    )
    result = asyncio.run(
        server.mcp._handle_call_tool(
            context,
            CallToolRequestParams(
                name="delete_agent", arguments={"agent_id": "agent-1", "confirm": False}
            ),
        )
    )
    assert isinstance(result, CallToolResult)
    assert result.is_error is True
    assert text(result) == server.UNKNOWN_ARGUMENT_MESSAGE
    assert mock_vendor.requests == []


def test_undeclared_argument_is_refused_before_credentials_and_not_echoed(
    mock_vendor, monkeypatch
) -> None:
    monkeypatch.delenv("SYNTHFLOW_API_KEY")
    planted = "planted-key-alice@example.test"
    result = call("delete_agent", {"agent_id": "agent-1", planted: "x"})
    assert result.is_error is True
    assert text(result) == server.UNKNOWN_ARGUMENT_MESSAGE
    assert planted not in text(result)
    assert mock_vendor.requests == []


def test_write_schemas_publish_that_extra_arguments_are_refused() -> None:
    for name, tool in listed_tools().items():
        schema = tool["inputSchema"]
        assert "confirm" not in schema["properties"], name
        if tool["annotations"]["readOnlyHint"]:
            # Reads are unchanged: they cannot mutate, so extras stay ignored.
            assert "additionalProperties" not in schema, name
        else:
            assert schema["additionalProperties"] is False, name


def test_read_with_an_extra_argument_still_reads_once(mock_vendor) -> None:
    result = call("who_am_i", {"confirm": False})
    assert result.is_error is False, text(result)
    assert sent(mock_vendor) == [("GET", "/analytics", None)]
    assert mock_vendor.mutations == []


INBOUND_GREETING_REQUIRED = (
    "VALIDATION_ERROR: Invalid argument 'greeting_message'. An inbound agent "
    "answers real callers: supply a greeting the user has read that opens with "
    "the four disclosure lines in synthflow://reference/safety."
)


@pytest.mark.parametrize("agent_type", ["inbound", "Inbound", " inbound "])
@pytest.mark.parametrize(
    "greeting", [None, "", "   ", "\n\t"], ids=["omitted", "empty", "spaces", "newline"]
)
def test_inbound_agent_without_a_greeting_is_refused_before_any_request(
    mock_vendor, agent_type, greeting
) -> None:
    arguments: dict[str, Any] = {
        "name": "Intake",
        "system_prompt": "Script",
        "agent_type": agent_type,
    }
    if greeting is not None:
        arguments["greeting_message"] = greeting
    result = call("create_agent", arguments)
    assert result.is_error is True
    assert text(result) == INBOUND_GREETING_REQUIRED
    assert mock_vendor.requests == []


def test_inbound_agent_sends_the_reviewed_greeting_verbatim(mock_vendor) -> None:
    greeting = "\n".join(
        line.replace("[Firm Name]", "Sample Law Group")
        for line in server.RECEPTIONIST_DISCLOSURE
    )
    result = call(
        "create_agent",
        {
            "name": "Intake",
            "system_prompt": "Script",
            "agent_type": "inbound",
            "greeting_message": greeting,
        },
    )
    assert result.is_error is False, text(result)
    assert sent(mock_vendor) == [
        (
            "POST",
            "/assistants",
            {
                "type": "inbound",
                "name": "Intake",
                "agent": {
                    "prompt": "Script",
                    "greeting_message": greeting,
                    "llm": "gpt-4.1",
                    "language": "en-US",
                },
            },
        )
    ]
    assert "how can I help" not in json.dumps(mock_vendor.requests)


def test_client_never_sends_an_inbound_agent_the_placeholder(mock_vendor) -> None:
    from synthflow_mcp import client as client_module

    with pytest.raises(client_module.RequiredInputError):
        client_module.SynthflowClient().create_agent(
            "Intake", "Script", agent_type="inbound"
        )
    assert mock_vendor.requests == []


@pytest.mark.parametrize("agent_type", ["outbound", "widget"])
def test_outbound_and_widget_agents_keep_the_short_default(
    mock_vendor, agent_type
) -> None:
    result = call(
        "create_agent",
        {"name": "Intake", "system_prompt": "Script", "agent_type": agent_type},
    )
    assert result.is_error is False, text(result)
    [(_method, _path, body)] = sent(mock_vendor)
    assert body["agent"]["greeting_message"] == "Hello, how can I help you?"


def blank_text(parameter: str) -> str:
    return (
        f"VALIDATION_ERROR: Invalid argument '{parameter}'. Supply a non-blank value."
    )


def blank_id(parameter: str) -> str:
    return (
        f"VALIDATION_ERROR: Invalid argument '{parameter}'. Use a non-empty plain "
        "identifier of at most 128 characters (ASCII letters, digits, -, _, ., ~); "
        "not . or ..."
    )


# tool, the required argument left blank, the exact refusal.
BLANK = [
    ("create_agent", "name", blank_text("name")),
    ("create_agent", "system_prompt", blank_text("system_prompt")),
    ("update_agent", "agent_id", blank_id("agent_id")),
    ("delete_agent", "agent_id", blank_id("agent_id")),
    ("provision_phone_number", "country", blank_text("country")),
    ("assign_agent_to_number", "number_id", blank_id("number_id")),
    ("assign_agent_to_number", "agent_id", blank_id("agent_id")),
    ("initiate_call", "agent_id", blank_id("agent_id")),
    ("initiate_call", "to_number", blank_text("to_number")),
    ("create_knowledge_base", "name", blank_text("name")),
    ("create_knowledge_base", "content", blank_text("content")),
]
WRITE_ARGUMENTS = {case[0]: case[1] for case in WRITES}


@pytest.mark.parametrize(
    ("tool", "parameter", "expected"),
    BLANK,
    ids=[f"{tool}.{parameter}" for tool, parameter, _ in BLANK],
)
@pytest.mark.parametrize(
    "blank", ["", "   ", "\n\t"], ids=["empty", "spaces", "newline"]
)
def test_blank_required_argument_is_refused_before_any_request(
    mock_vendor, monkeypatch, tool, parameter, expected, blank
) -> None:
    # No credential: the refusal comes before a client is built, so the caller
    # sees the blank argument and not AUTH_FAILED.
    monkeypatch.delenv("SYNTHFLOW_API_KEY")
    result = call(tool, {**WRITE_ARGUMENTS[tool], parameter: blank})
    assert result.is_error is True
    assert text(result) == expected
    assert mock_vendor.requests == []


def test_blank_cases_cover_every_required_argument() -> None:
    """A required argument added later must get a blank case too."""
    tools = listed_tools()
    required = {
        (name, parameter)
        for name in WRITE_IDS
        for parameter in tools[name]["inputSchema"].get("required", [])
    }
    # country is optional in the schema (it defaults to US) but may not be blank.
    assert {(tool, parameter) for tool, parameter, _ in BLANK} == required | {
        ("provision_phone_number", "country")
    }


@pytest.mark.parametrize(
    ("tool", "arguments", "expected"),
    [
        (
            "update_agent",
            {"agent_id": "agent-1"},
            "VALIDATION_ERROR: No update field was supplied. Supply at least one "
            "of name, system_prompt or voice_id.",
        ),
        (
            "update_agent",
            {"agent_id": "a/../b", "name": "Renamed"},
            blank_id("agent_id"),
        ),
        ("delete_agent", {"agent_id": ".."}, blank_id("agent_id")),
        (
            "assign_agent_to_number",
            {"number_id": "a?b", "agent_id": "agent-1"},
            blank_id("number_id"),
        ),
    ],
)
def test_invalid_input_is_refused_before_any_request(
    mock_vendor, tool, arguments, expected
) -> None:
    result = call(tool, arguments)
    assert result.is_error is True
    assert text(result) == expected
    assert mock_vendor.requests == []


def test_provision_defaults_and_unset_call_fields(mock_vendor) -> None:
    provisioned = call("provision_phone_number", {})
    assert provisioned.is_error is False, text(provisioned)
    called = call("initiate_call", {"agent_id": "agent-1", "to_number": "+15555550123"})
    assert called.is_error is False, text(called)
    assert sent(mock_vendor) == [
        ("POST", "/numbers", {"country": "US"}),
        (
            "POST",
            "/calls",
            {"model_id": "agent-1", "phone": "+15555550123", "name": ""},
        ),
    ]


def test_assignment_replaces_routing_and_the_server_cannot_restore_it() -> None:
    tools = listed_tools()
    description = tools["assign_agent_to_number"]["description"]
    assert "replacing the current one" in description
    assert "does not keep the prior routing" in description
    assert "get_phone_number" in description
    # The claim holds only while no tool restores or clears an assignment.
    assert not [name for name in tools if "unassign" in name or "restore" in name]


def test_safety_reference_lists_what_cannot_be_undone() -> None:
    line = next(
        line
        for line in server.SAFETY_REFERENCE.splitlines()
        if line.startswith("Not reversible from this server:")
    )
    for tool in ("delete_agent", "initiate_call", "provision_phone_number"):
        assert f"`{tool}`" in line, tool
    assert "create_agent" not in line
    assert "save the agent ID first" in line
    assert "confirm" not in server.SAFETY_REFERENCE.lower()


def test_list_tool_reads_one_page(mock_vendor) -> None:
    result = call("list_agents", {"page": 2, "limit": 5})
    assert result.is_error is False
    assert [(m, p, q) for m, p, q, _ in mock_vendor.requests] == [
        ("GET", "/assistants", {"page": 2, "limit": 5})
    ]
    refused = call("list_agents", {"limit": 0})
    assert refused.is_error is True
    assert len(mock_vendor.requests) == 1


def test_unregistered_tool_is_reported_as_unsupported(mock_vendor) -> None:
    result = call("purge_private_records", {})
    assert result.is_error is True
    assert text(result) == (
        "UNSUPPORTED: Tool is not registered on this server. "
        "Read synthflow://capabilities for the registered tools."
    )
    assert mock_vendor.requests == []
