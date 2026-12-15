"""Confirmation gates and annotations on every registered tool.

Each write or delete tool is exercised twice through the in-memory client:
as a preview (`confirm` omitted and `confirm=False`), which must reach the mock
vendor zero times, and confirmed, which must send exactly the request it sent
before the gate existed.

A `confirm` that is not a JSON boolean, a blank required argument and an
invalid ID are refused with VALIDATION_ERROR before any preview or request.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from mcp import Client

from synthflow_mcp import server

VENDOR_PAYLOAD = {"id": "synthetic-id", "success": True}

# tool, arguments, the single vendor request a confirmed call sends
# (method, path, JSON body), and whether this server can undo it.
GATED = [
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
        True,
    ),
    (
        "update_agent",
        {"agent_id": "agent-1", "name": "Renamed"},
        ("PUT", "/assistants/agent-1", {"name": "Renamed"}),
        False,
    ),
    (
        "delete_agent",
        {"agent_id": "agent-1"},
        ("DELETE", "/assistants/agent-1", None),
        False,
    ),
    (
        "provision_phone_number",
        {"area_code": "212"},
        ("POST", "/numbers", {"country": "US", "area_code": "212"}),
        False,
    ),
    (
        "assign_agent_to_number",
        {"number_id": "num-1", "agent_id": "agent-1"},
        ("PATCH", "/numbers/num-1", {"agent_id": "agent-1"}),
        False,
    ),
    (
        "initiate_call",
        {"agent_id": "agent-1", "to_number": "+15555550123", "name": "Pat"},
        (
            "POST",
            "/calls",
            {"model_id": "agent-1", "phone": "+15555550123", "name": "Pat"},
        ),
        False,
    ),
    (
        "create_knowledge_base",
        {"name": "Intake notes", "content": "Text"},
        ("POST", "/knowledge-bases", {"name": "Intake notes", "content": "Text"}),
        False,
    ),
]
GATED_IDS = [case[0] for case in GATED]

READ = dict(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True
)
ADDITIVE = dict(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
)
OVERWRITE = dict(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True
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
    "provision_phone_number": ADDITIVE,
    "assign_agent_to_number": OVERWRITE,
    "list_calls": READ,
    "get_call": READ,
    "get_call_transcript": READ,
    "initiate_call": ADDITIVE,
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


def test_every_tool_declares_four_explicit_hints() -> None:
    tools = listed_tools()
    assert {name: tool["annotations"] for name, tool in tools.items()} == EXPECTED_HINTS
    for hints in EXPECTED_HINTS.values():
        assert all(type(value) is bool for value in hints.values())
    reads = [name for name, hints in EXPECTED_HINTS.items() if hints["readOnlyHint"]]
    assert len(tools) == 17 and len(reads) == 10
    assert len(GATED) == 7 and "delete_agent" in GATED_IDS


def test_confirm_is_an_optional_false_boolean_on_every_mutation_only() -> None:
    tools = listed_tools()
    gated = set()
    for name, tool in tools.items():
        schema = tool["inputSchema"]
        confirm = schema["properties"].get("confirm")
        if tool["annotations"]["readOnlyHint"]:
            assert confirm is None, name
            continue
        gated.add(name)
        assert confirm["type"] == "boolean", name
        assert confirm["default"] is False, name
        assert "confirm" not in schema.get("required", []), name
        # One honest result shape for the preview and the confirmed run.
        assert "outputSchema" not in tool, name
    assert gated == set(GATED_IDS)


@pytest.mark.parametrize(
    ("tool", "arguments", "request_sent", "reversible"), GATED, ids=GATED_IDS
)
@pytest.mark.parametrize("flag", [{}, {"confirm": False}], ids=["omitted", "false"])
def test_preview_sends_nothing_to_the_vendor(
    mock_vendor, monkeypatch, tool, arguments, request_sent, reversible, flag
) -> None:
    # A preview needs no credential, because it never builds a client.
    monkeypatch.delenv("SYNTHFLOW_API_KEY")
    result = call(tool, {**arguments, **flag})
    assert result.is_error is False, text(result)
    assert result.structured_content is None
    preview = json.loads(text(result))
    assert set(preview) == {
        "status",
        "action",
        "target",
        "effect",
        "reversible",
        "retry_with",
    }
    assert preview["status"] == "confirmation_required"
    assert preview["action"] == tool
    assert preview["target"] and preview["effect"]
    assert preview["reversible"] is reversible
    assert preview["retry_with"]["confirm"] is True
    assert arguments.items() <= preview["retry_with"].items()
    assert mock_vendor.requests == []


@pytest.mark.parametrize(
    ("tool", "arguments", "request_sent", "reversible"), GATED, ids=GATED_IDS
)
def test_confirmed_call_sends_the_one_expected_request(
    mock_vendor, tool, arguments, request_sent, reversible
) -> None:
    result = call(tool, {**arguments, "confirm": True})
    assert result.is_error is False, text(result)
    assert sent(mock_vendor) == [request_sent]
    assert text(result) == json.dumps(VENDOR_PAYLOAD, indent=2)


@pytest.mark.parametrize(
    ("tool", "arguments", "request_sent", "reversible"), GATED, ids=GATED_IDS
)
def test_replaying_retry_with_runs_the_previewed_change(
    mock_vendor, tool, arguments, request_sent, reversible
) -> None:
    preview = json.loads(text(call(tool, arguments)))
    assert mock_vendor.requests == []
    result = call(tool, preview["retry_with"])
    assert result.is_error is False, text(result)
    assert sent(mock_vendor) == [request_sent]


@pytest.mark.parametrize("confirm", [False, True])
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
            "VALIDATION_ERROR: Invalid argument 'agent_id'. Use a non-empty plain "
            "identifier (ASCII letters, digits, -, _, ., ~); not . or ...",
        ),
        (
            "delete_agent",
            {"agent_id": ".."},
            "VALIDATION_ERROR: Invalid argument 'agent_id'. Use a non-empty plain "
            "identifier (ASCII letters, digits, -, _, ., ~); not . or ...",
        ),
        (
            "assign_agent_to_number",
            {"number_id": "a?b", "agent_id": "agent-1"},
            "VALIDATION_ERROR: Invalid argument 'number_id'. Use a non-empty plain "
            "identifier (ASCII letters, digits, -, _, ., ~); not . or ...",
        ),
    ],
)
def test_invalid_input_is_rejected_the_same_way_with_or_without_confirm(
    mock_vendor, tool, arguments, expected, confirm
) -> None:
    result = call(tool, {**arguments, "confirm": confirm})
    assert result.is_error is True
    assert text(result) == expected
    assert mock_vendor.requests == []


CONFIRM_TYPE_ERROR = (
    "VALIDATION_ERROR: Invalid argument 'confirm'. Expected boolean true or "
    "false, not a string or number."
)


# 7 gated tools x 3 values = 21 cases. Without the raw-argument check the SDK
# turns "true" into True and pydantic accepts 1 and "yes", so each of these
# would run the change.
@pytest.mark.parametrize(
    ("tool", "arguments", "request_sent", "reversible"), GATED, ids=GATED_IDS
)
@pytest.mark.parametrize("value", ["true", 1, "yes"], ids=repr)
def test_non_boolean_confirm_is_rejected_before_parsing(
    mock_vendor, tool, arguments, request_sent, reversible, value
) -> None:
    result = call(tool, {**arguments, "confirm": value})
    assert result.is_error is True
    assert text(result) == CONFIRM_TYPE_ERROR
    assert result.structured_content is None
    assert mock_vendor.requests == []


@pytest.mark.parametrize(
    ("tool", "arguments", "request_sent", "reversible"), GATED, ids=GATED_IDS
)
@pytest.mark.parametrize(
    "value", ["false", 0, "", "True", 1.0, None, [True], {"confirm": True}], ids=repr
)
def test_other_non_boolean_confirm_values_are_rejected_too(
    mock_vendor, tool, arguments, request_sent, reversible, value
) -> None:
    result = call(tool, {**arguments, "confirm": value})
    assert result.is_error is True
    assert text(result) == CONFIRM_TYPE_ERROR
    assert mock_vendor.requests == []


def test_non_boolean_confirm_is_checked_on_the_raw_arguments(mock_vendor) -> None:
    """The check sits in call_tool, ahead of SDK parsing, for every transport."""

    async def run():
        return await server.mcp.call_tool(
            "delete_agent", {"agent_id": "agent-1", "confirm": "true"}
        )

    result = asyncio.run(run())
    assert result.is_error is True
    assert [part.text for part in result.content] == [CONFIRM_TYPE_ERROR]
    assert mock_vendor.requests == []


def blank_text(parameter: str) -> str:
    return (
        f"VALIDATION_ERROR: Invalid argument '{parameter}'. "
        "Supply a non-blank value."
    )


def blank_id(parameter: str) -> str:
    return (
        f"VALIDATION_ERROR: Invalid argument '{parameter}'. Use a non-empty plain "
        "identifier (ASCII letters, digits, -, _, ., ~); not . or ..."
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
GATED_ARGUMENTS = {case[0]: case[1] for case in GATED}


@pytest.mark.parametrize(
    ("tool", "parameter", "expected"),
    BLANK,
    ids=[f"{tool}.{parameter}" for tool, parameter, _ in BLANK],
)
@pytest.mark.parametrize(
    "blank", ["", "   ", "\n\t"], ids=["empty", "spaces", "newline"]
)
@pytest.mark.parametrize(
    "flag",
    [{}, {"confirm": False}, {"confirm": True}],
    ids=["omitted", "false", "true"],
)
def test_blank_required_input_gets_no_preview_and_no_request(
    mock_vendor, monkeypatch, tool, parameter, expected, blank, flag
) -> None:
    # No credential: the refusal comes before a client is built, so a confirmed
    # call reports the blank argument and not AUTH_FAILED.
    monkeypatch.delenv("SYNTHFLOW_API_KEY")
    result = call(tool, {**GATED_ARGUMENTS[tool], parameter: blank, **flag})
    assert result.is_error is True
    assert text(result) == expected
    assert "confirmation_required" not in text(result)
    assert "retry_with" not in text(result)
    assert mock_vendor.requests == []


def test_blank_check_covers_every_required_argument_of_every_gated_tool() -> None:
    """A required argument added later must get a blank case too."""
    tools = listed_tools()
    required = {
        (name, parameter)
        for name in GATED_IDS
        for parameter in tools[name]["inputSchema"].get("required", [])
    }
    # country is optional in the schema (it defaults to US) but may not be blank.
    assert {(tool, parameter) for tool, parameter, _ in BLANK} == required | {
        ("provision_phone_number", "country")
    }


def test_omitted_optional_arguments_keep_their_defaults(mock_vendor) -> None:
    preview = json.loads(text(call("provision_phone_number", {})))
    assert preview["status"] == "confirmation_required"
    assert preview["target"] == "New phone number (US)"
    assert preview["retry_with"] == {"area_code": "", "country": "US", "confirm": True}
    assert mock_vendor.requests == []
    confirmed = call("provision_phone_number", preview["retry_with"])
    assert confirmed.is_error is False, text(confirmed)
    called = call(
        "initiate_call",
        {"agent_id": "agent-1", "to_number": "+15555550123", "confirm": True},
    )
    assert called.is_error is False, text(called)
    assert sent(mock_vendor) == [
        ("POST", "/numbers", {"country": "US"}),
        (
            "POST",
            "/calls",
            {"model_id": "agent-1", "phone": "+15555550123", "name": ""},
        ),
    ]


def test_assign_preview_does_not_claim_the_change_can_be_undone(mock_vendor) -> None:
    preview = json.loads(
        text(call("assign_agent_to_number", GATED_ARGUMENTS["assign_agent_to_number"]))
    )
    assert preview["reversible"] is False
    assert "replacing any agent assigned to it now" in preview["effect"]
    assert "prior routing is not saved automatically" in preview["effect"]
    assert "save the current agent ID first" in preview["effect"]
    assert "get_phone_number" in preview["effect"]
    # The claim holds only while no tool restores or clears an assignment.
    assert not [
        name for name in listed_tools() if "unassign" in name or "restore" in name
    ]
    assert mock_vendor.requests == []


def test_safety_reference_lists_assignment_as_not_reversible() -> None:
    line = next(
        line
        for line in server.SAFETY_REFERENCE.splitlines()
        if line.startswith("Not reversible from this server:")
    )
    for tool, _arguments, _request, reversible in GATED:
        assert (f"`{tool}`" in line) is (not reversible), tool
    assert "save the agent ID first" in line


def test_read_tools_ignore_the_gate_and_reach_the_vendor(mock_vendor) -> None:
    result = call("list_agents", {"page": 2, "limit": 5})
    assert result.is_error is False
    assert [(m, p, q) for m, p, q, _ in mock_vendor.requests] == [
        ("GET", "/assistants", {"page": 2, "limit": 5})
    ]
    refused = call("list_agents", {"confirm": True, "limit": 0})
    assert refused.is_error is True
    assert len(mock_vendor.requests) == 1


def test_unregistered_tool_reports_unsupported_without_echo(mock_vendor) -> None:
    result = call("purge_private_records", {})
    assert result.is_error is True
    assert text(result) == (
        "UNSUPPORTED: Tool is not registered on this server. "
        "Read synthflow://capabilities for the registered tools."
    )
    assert mock_vendor.requests == []
