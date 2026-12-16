"""Registry-driven checks of the served prompts, resources and instructions.

No call plan is kept by hand here. Tool names, parameters and required fields
come from the live registry, and each prompt is read exactly as a client
receives it.
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
from typing import Any

import pytest
from mcp import Client

from synthflow_mcp import server

PROMPT_ARGUMENTS = {
    "setup_offhours_intake_agent": {"firm_name": "Sample Law Group"},
    "triage_recent_calls": {"agent_id": "synthetic-agent"},
    "review_agent_performance": {},
}
SECTIONS = ["Goal", "Steps", "Coverage", "Output", "Limits"]


def served(action):
    async def run():
        async with Client(server.mcp, cache=None) as client:
            return await action(client)

    return asyncio.run(run())


def schemas() -> dict[str, dict[str, Any]]:
    tools = served(lambda client: client.list_tools()).tools
    return {tool.name: tool.input_schema for tool in tools}


def rendered(name: str, arguments: dict[str, str] | None = None) -> str:
    result = served(lambda client: client.get_prompt(name, arguments or {}))
    return "\n".join(message.content.text for message in result.messages)


def resource(uri: str) -> str:
    result = served(lambda client: client.read_resource(uri))
    return "\n".join(part.text for part in result.contents)


def citations(text: str, tools: dict[str, dict[str, Any]]):
    """Yield (tool, ordered keyword names) for every `tool(...)` call in text."""
    for match in re.finditer(r"\b([a-z][a-z0-9_]*)\(", text):
        if match[1] not in tools:
            continue
        depth, end = 0, None
        for index in range(match.end() - 1, len(text)):
            depth += {"(": 1, ")": -1}.get(text[index], 0)
            if depth == 0:
                end = index + 1
                break
        assert end, f"unterminated call to {match[1]}"
        source = re.sub(r"<[^<>\n]+>", "...", text[match.end() - 1 : end])
        parsed = ast.parse("f" + source, mode="eval").body
        assert isinstance(parsed, ast.Call), f"invalid call to {match[1]}"
        assert not parsed.args, f"{match[1]} must be cited with named arguments"
        yield match[1], [keyword.arg for keyword in parsed.keywords], parsed


@pytest.mark.parametrize("name", PROMPT_ARGUMENTS)
def test_prompt_sections_and_citations_match_the_registry(name: str) -> None:
    tools = schemas()
    text = rendered(name, PROMPT_ARGUMENTS[name])
    assert re.findall(r"(?m)^## (\w+)$", text) == SECTIONS
    assert len(text) <= 4000
    cited = list(citations(text, tools))
    assert len({tool for tool, _, _ in cited}) >= 2
    for tool, keywords, _ in cited:
        properties = tools[tool]["properties"]
        assert set(keywords) <= properties.keys(), (tool, keywords)
        assert set(tools[tool].get("required", [])) <= set(keywords), (tool, keywords)
        assert "confirm" not in keywords, tool
    assert "confirm" not in text.lower()


def test_create_agent_citation_starts_with_its_required_name() -> None:
    """The setup prompt once cited create_agent without `name`, which is required."""
    tools = schemas()
    text = rendered("setup_offhours_intake_agent")
    calls = [c for c in citations(text, tools) if c[0] == "create_agent"]
    assert len(calls) == 1
    _, keywords, parsed = calls[0]
    required = tools["create_agent"]["required"]
    assert required[0] == "name"
    assert keywords[0] == "name"
    assert "system_prompt" in keywords
    assert set(required) <= set(keywords)
    values = {keyword.arg: keyword.value for keyword in parsed.keywords}
    assert ast.literal_eval(values["agent_type"]) == "inbound"


def test_setup_prompt_reads_knowledge_bases_before_creating_one() -> None:
    tools = schemas()
    text = rendered("setup_offhours_intake_agent")
    assert text.index("list_knowledge_bases(") < text.index("create_knowledge_base(")
    assert "Only if none exists" in text
    assert "create or update" not in text.lower()
    assert "cannot change a knowledge base or attach one to an agent" in text
    # The claim holds only while no such tool is registered.
    assert not [
        name
        for name in tools
        if "knowledge_base" in name
        and name not in {"list_knowledge_bases", "create_knowledge_base"}
    ]


def test_setup_prompt_checks_live_routing_before_replacing_an_assignment() -> None:
    """Assignment is not reversible here: note the prior agent and check routing first."""
    text = rendered("setup_offhours_intake_agent")
    reminder = text.index("time-based or after-hours routing")
    assert text.index("Before replacing a live assignment") < reminder
    assert text.index("get_phone_number(") < reminder
    assert reminder < text.index("assign_agent_to_number(")
    assert "the server does not save it" in text


@pytest.mark.parametrize("firm_name", ["", "Sample Law Group"])
def test_setup_prompt_requires_the_four_disclosure_lines_in_order(firm_name) -> None:
    arguments = {"firm_name": firm_name} if firm_name else {}
    text = rendered("setup_offhours_intake_agent", arguments)
    firm = firm_name or "[Firm Name]"
    lines = [
        line.replace("[Firm Name]", firm) for line in server.RECEPTIONIST_DISCLOSURE
    ]
    assert len(lines) == 4
    positions = [text.index(f'"{line}"') for line in lines]
    assert positions == sorted(positions)
    assert positions[-1] < text.index("create_agent(")
    for index, needle in enumerate(
        [
            "automated assistant",
            "cannot give legal advice",
            "attorney-client relationship",
        ]
    ):
        assert needle in lines[index]
    assert "may be recorded" in lines[3] and "call 911" in lines[3]
    assert "Social Security number" in text
    safety = resource("synthflow://reference/safety")
    for line in server.RECEPTIONIST_DISCLOSURE:
        assert f'"{line}"' in safety


def test_review_prompt_pages_agents_and_qualifies_partial_counts() -> None:
    text = rendered("review_agent_performance")
    limit = server.MAX_LIMIT
    assert f"list_agents(page=1, limit={limit})" in text
    assert f"list_calls(agent_id=<agent>, page=1, limit={limit})" in text
    assert "active" not in text.lower()
    assert "no status filter" in text
    coverage = text.split("## Coverage", 1)[1].split("## Output", 1)[0]
    assert "lower bound" in coverage and "partial" in coverage
    assert "fewer rows than limit" in coverage
    triage = rendered("triage_recent_calls", {"agent_id": "synthetic-agent"})
    assert 'list_calls(agent_id="synthetic-agent", page=1, limit=50)' in triage
    assert "partial" in triage.split("## Coverage", 1)[1].split("## Output", 1)[0]


def test_instructions_state_exact_scope_within_the_size_limits() -> None:
    text = server.mcp.instructions
    assert text is not None
    lead = text.split("\n\n", 1)[0]
    assert len(lead) <= 512
    assert len(text) <= 4096 and len(text.encode()) <= 4096
    assert "full access" not in text.lower()

    tools = served(lambda client: client.list_tools()).tools
    reads = [tool.name for tool in tools if tool.annotations.read_only_hint]
    deletes = [tool.name for tool in tools if tool.name.startswith("delete_")]
    writes = len(tools) - len(reads) - len(deletes)
    assert (
        f"{len(reads)} read tools, {writes} write tools and {len(deletes)} delete tool"
        in lead
    )
    assert deletes == ["delete_agent"] and "delete_agent" in lead
    assert "initiate_call places a real phone call at once" in lead
    assert "confirm" not in text.lower()
    assert f"default {server.DEFAULT_LIMIT}, max {server.MAX_LIMIT}" in lead
    assert "page until a short page" in lead and "partial" in lead
    for limit in (
        "cannot update a knowledge base or attach one to an agent",
        "release a phone number",
        "delete calls",
    ):
        assert limit in lead
    assert "Knowledge bases can be listed and created" in text
    for uri in (
        "synthflow://capabilities",
        "synthflow://guide/workflows",
        "synthflow://reference/safety",
    ):
        assert uri in text
    assert f"first {server.RESOURCE_LIMIT} records only" in text
    assert set(schemas()["update_agent"]["properties"]) == {
        "agent_id",
        "name",
        "system_prompt",
        "voice_id",
    }


@pytest.mark.parametrize(
    ("uri", "path"),
    [("synthflow://agents", "/assistants"), ("synthflow://phone_numbers", "/numbers")],
)
def test_live_resources_are_labeled_with_the_cap_they_apply(
    mock_vendor, uri, path
) -> None:
    listed = served(lambda client: client.list_resources()).resources
    description = next(item.description for item in listed if str(item.uri) == uri)
    assert description.startswith(f"First {server.RESOURCE_LIMIT} ")
    assert "More may exist" in description
    assert not description.lower().startswith("all ")
    resource(uri)
    assert mock_vendor.requests == [
        ("GET", path, {"page": 1, "limit": server.RESOURCE_LIMIT}, None)
    ]


def test_security_notes_address_serves_the_safety_reference() -> None:
    listed = {
        str(item.uri): item.mime_type
        for item in served(lambda client: client.list_resources()).resources
    }
    assert listed["synthflow://security-notes"] == "text/markdown"
    assert listed["synthflow://reference/safety"] == "text/markdown"
    assert resource("synthflow://security-notes") == resource(
        "synthflow://reference/safety"
    )


def test_capabilities_follow_the_live_registry_and_constants(mock_vendor) -> None:
    before = json.loads(resource("synthflow://capabilities"))
    assert before["counts"] == {
        "R": 10,
        "W": 6,
        "D": 1,
        "U": 0,
        "prompts": 3,
        "resources": 6,
    }
    assert set(before["tools"]) == set(schemas())
    assert before["prompts"] == {
        name: list(arguments) for name, arguments in PROMPT_ARGUMENTS.items()
    }
    for name in server.LIST_TOOL_NAMES:
        assert before["tools"][name]["pagination"] == server.LIST_PAGINATION
        limit = schemas()[name]["properties"]["limit"]
        assert limit["default"] == server.DEFAULT_LIMIT
        assert limit["maximum"] == server.MAX_LIMIT

    def list_probe_items() -> str:
        """Synthetic read registered only for this test."""
        return "[]"

    server.mcp.add_tool(
        list_probe_items,
        annotations=server.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    try:
        after = json.loads(resource("synthflow://capabilities"))
    finally:
        server.mcp.remove_tool("list_probe_items")
    assert after["counts"]["R"] == before["counts"]["R"] + 1
    assert after["tools"]["list_probe_items"]["class"] == "R"
    assert json.loads(resource("synthflow://capabilities")) == before
    # Reading the inventory never touches the vendor.
    assert mock_vendor.requests == []


SPLITTING_FIRM_NAMES = [
    pytest.param("Sample\nLaw Group", id="newline"),
    pytest.param("Sample\r\n\tLaw   Group", id="crlf-tab-spaces"),
    pytest.param("  Sample Law Group \n", id="line-separator"),
    pytest.param("Sample\x0bLaw\x1cGroup", id="vertical-tab-file-separator"),
]


@pytest.mark.parametrize("firm_name", SPLITTING_FIRM_NAMES)
def test_firm_name_line_breaks_cannot_split_the_four_line_greeting(firm_name) -> None:
    text = rendered("setup_offhours_intake_agent", {"firm_name": firm_name})
    expected = [
        f'   {number}. "{line.replace("[Firm Name]", "Sample Law Group")}"'
        for number, line in enumerate(server.RECEPTIONIST_DISCLOSURE, 1)
    ]
    lines = text.splitlines()
    start = lines.index(expected[0])
    # Exactly four physical lines, back to back, each one disclosure sentence.
    assert lines[start : start + 4] == expected
    assert not lines[start + 4].startswith("   5.")
    assert "answers after-hours calls for Sample Law Group and" in text
    assert server._disclosure_lines(firm_name).splitlines() == expected


def test_setup_prompt_keeps_the_disclosure_wording_fixed() -> None:
    limits = rendered("setup_offhours_intake_agent").split("## Limits", 1)[1]
    assert "word for word" in limits
    assert "changing only the firm name" in limits
    assert "reword" in limits
    assert "Wording changes need" not in limits


def test_retiring_an_agent_reads_every_routing_page_before_deleting() -> None:
    guide = resource("synthflow://guide/workflows")
    section = guide.split("### Retire an agent", 1)[1].split("\n## ", 1)[0]
    limit = server.MAX_LIMIT
    assert f"list_phone_numbers(page=1, limit={limit})" in section
    assert "Read every page" in section
    assert "until a page has fewer rows than limit" in section
    stop = section.index("Stop without deleting")
    for condition in (
        "a number still points at the agent",
        "a page fails",
        "coverage is uncertain",
        "the last page read was still full",
        "has_more",
    ):
        assert stop < section.index(condition), condition
    only = section.index("Only when every page has been read")
    assert stop < only < section.index("delete_agent(")
    # The old first-page-only check is gone.
    assert "and check that no number still points at the agent" not in section
    paging = guide.split("## Paging", 1)[1].split("\n## ", 1)[0]
    assert "A partial read never supports a deletion" in paging
    description = schemas_and_descriptions()["delete_agent"]
    assert "every page of list_phone_numbers" in description


def schemas_and_descriptions() -> dict[str, str]:
    tools = served(lambda client: client.list_tools()).tools
    return {tool.name: tool.description or "" for tool in tools}
