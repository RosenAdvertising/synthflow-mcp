"""The adapter the shared contract test reads must exercise real reads.

The contract calls every read sample and then requires an empty mutation log.
These checks keep that meaningful: every read is sampled, each sample reaches
the mock vendor as a GET, and the mutation log records writes and only writes.
"""

from __future__ import annotations

import asyncio
import importlib
import json

from synthflow_mcp import server


def run(factory, action):
    async def go():
        async with factory({}) as app:
            return await action(app)

    return asyncio.run(go())


def test_every_read_tool_has_a_sample(gold_adapter) -> None:
    async def action(app):
        tools = (await app.client.list_tools()).tools
        reads = {tool.name for tool in tools if tool.annotations.read_only_hint}
        sampled_reads = {name for name in app.tool_samples if name in reads}
        return reads, sampled_reads

    reads, sampled_reads = run(gold_adapter, action)
    assert len(reads) == 10
    assert sampled_reads == reads


def test_read_samples_reach_the_vendor_without_mutating(
    gold_adapter, mock_vendor
) -> None:
    async def action(app):
        tools = (await app.client.list_tools()).tools
        reads = [tool.name for tool in tools if tool.annotations.read_only_hint]
        outcomes = {}
        for name in reads:
            before = len(mock_vendor.requests)
            result = await app.client.call_tool(name, app.tool_samples[name])
            outcomes[name] = (
                result.is_error,
                [method for method, *_ in mock_vendor.requests[before:]],
            )
        return outcomes, list(app.mutations)

    outcomes, mutations = run(gold_adapter, action)
    for name, (is_error, methods) in outcomes.items():
        assert is_error is False, name
        assert methods == ["GET"], name
    assert len(mock_vendor.requests) == 10
    assert mutations == []


def test_shared_contract_read_check_sends_one_get_per_read(
    gold_adapter, mock_vendor
) -> None:
    contract = importlib.import_module("test_gold_standard_contract")

    async def action(app):
        tools = (await app.client.list_tools()).tools
        classes = {t.name: "R" if t.annotations.read_only_hint else "W" for t in tools}
        await contract.check_read_samples(app, classes)
        return sum(value == "R" for value in classes.values())

    reads = run(gold_adapter, action)
    assert reads == 10
    assert [method for method, *_ in mock_vendor.requests] == ["GET"] * reads
    assert mock_vendor.mutations == []


def test_mutation_log_records_writes_only_and_is_append_only(
    gold_adapter, mock_vendor
) -> None:
    async def action(app):
        log = app.mutations
        await app.client.call_tool("who_am_i", {})
        after_read = list(log)
        await app.client.call_tool("delete_agent", {"agent_id": "synthetic-agent"})
        await app.client.call_tool("list_agents", {"page": 1, "limit": 25})
        return log is mock_vendor.mutations, after_read, list(log)

    same_list, after_read, final = run(gold_adapter, action)
    assert same_list
    assert after_read == []
    assert final == [("DELETE", "/assistants/synthetic-agent")]
    # The full request log still holds every request for domain tests.
    assert [method for method, *_ in mock_vendor.requests] == ["GET", "DELETE", "GET"]


def test_adapter_version_is_independent_and_matches_what_is_served(
    gold_adapter,
) -> None:
    async def action(app):
        body = await app.client.read_resource("synthflow://capabilities")
        return app.version, json.loads(body.contents[0].text)["version"]

    adapter_version, served = run(gold_adapter, action)
    assert adapter_version == served == server.mcp.version
