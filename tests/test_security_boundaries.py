"""Security probes at the registered MCP or real setup/storage boundary."""

import asyncio
import os
import stat
from unittest.mock import Mock

import pytest
from mcp import Client
from mcp.types import CallToolResult, TextContent

from synthflow_mcp import client, credentials, server


def invoke(name, arguments):
    async def call():
        async with Client(server.mcp, cache=None) as sdk_client:
            return await sdk_client.call_tool(name, arguments)

    result = asyncio.run(call())
    assert isinstance(result, CallToolResult)
    return result


def text(result: CallToolResult) -> str:
    return " ".join(
        part.text for part in result.content if isinstance(part, TextContent)
    )


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("failure", [None, "chmod", "fchmod", "replace"])
def test_setup_secret_file_is_private_and_atomic(
    monkeypatch, tmp_path, existing, failure
):
    target = tmp_path / ".env"
    if existing:
        target.write_text("PROBE=old\n")
        target.chmod(0o644)
    monkeypatch.setattr(credentials, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(credentials, "ENV_FILE", target)
    monkeypatch.setattr(credentials, "_keyring_enabled", lambda: False)

    def save():
        credentials.set_secret("PROBE", "synthetic-value")

    original_open = os.open
    original_replace = os.replace
    seen_modes = []

    def checked_open(path, flags, mode=0o777, *args, **kwargs):
        fd = original_open(path, flags, mode, *args, **kwargs)
        if str(path).endswith(".tmp"):
            seen_modes.append(stat.S_IMODE(os.fstat(fd).st_mode))
            assert mode == 0o600
            assert os.fstat(fd).st_size == 0
        return fd

    def fail(*args, **kwargs):
        raise PermissionError("simulated permission failure")

    def checked_replace(source, dest):
        assert stat.S_IMODE(source.stat().st_mode) == 0o600
        assert "synthetic-value" in source.read_text()
        assert target.read_text() == "PROBE=old\n" if existing else not target.exists()
        return original_replace(source, dest)

    monkeypatch.setattr(os, "open", checked_open)
    monkeypatch.setattr(os, "replace", checked_replace)
    if failure == "chmod":
        monkeypatch.setattr(os, "chmod", fail)
    elif failure == "fchmod":
        monkeypatch.setattr(os, "fchmod", fail)
    elif failure == "replace":
        monkeypatch.setattr(os, "replace", fail)
    previous = os.umask(0o022)
    try:
        if failure in {"fchmod", "replace"}:
            with pytest.raises(PermissionError):
                save()
            assert (
                target.read_text() == "PROBE=old\n" if existing else not target.exists()
            )
        else:
            save()
            assert stat.S_IMODE(target.stat().st_mode) == 0o600
            assert "synthetic-value" in target.read_text()
    finally:
        os.umask(previous)
    assert seen_modes == [0o600]
    assert not list(tmp_path.glob(".*.tmp"))


@pytest.mark.parametrize(
    "fields", [{}, {"name": " ", "system_prompt": " ", "voice_id": " "}]
)
def test_empty_update_never_constructs_client(monkeypatch, fields):
    factory = Mock(side_effect=AssertionError("no client for empty update"))
    monkeypatch.setattr(server, "SynthflowClient", factory)
    result = invoke("update_agent", {"agent_id": "probe", **fields})
    assert result.is_error
    assert "at least one" in text(result)
    factory.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [("name", "probe"), ("system_prompt", "probe"), ("voice_id", "probe")],
)
def test_explicit_update_reaches_transport(monkeypatch, field, value):
    api = object.__new__(client.SynthflowClient)
    api._request = Mock(return_value={"ok": True})
    api.patch = Mock(return_value={"ok": True})
    monkeypatch.setattr(server, "SynthflowClient", lambda: api)
    result = invoke("update_agent", {"agent_id": "probe", field: value})
    assert not result.is_error, text(result)
    assert api._request.called or api.patch.called


@pytest.mark.parametrize("fail_permissions", [False, True])
def test_real_setup_private_key_write(monkeypatch, tmp_path, fail_permissions):
    from synthflow_mcp.setup import setup

    monkeypatch.setattr(credentials, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(credentials, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(credentials, "_keyring_enabled", lambda: False)
    monkeypatch.delenv("SYNTHFLOW_API_KEY", raising=False)
    monkeypatch.setattr(setup, "getpass", lambda *a: "synthetic-value")
    check = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(setup.subprocess, "run", check)
    if fail_permissions:
        monkeypatch.setattr(os, "fchmod", Mock(side_effect=PermissionError("denied")))
    old = os.umask(0o022)
    try:
        if fail_permissions:
            with pytest.raises(PermissionError):
                setup.main()
            assert not credentials.ENV_FILE.exists()
            check.assert_not_called()
        else:
            with pytest.raises(SystemExit) as stopped:
                setup.main()
            assert stopped.value.code == 0
            assert stat.S_IMODE(credentials.ENV_FILE.stat().st_mode) == 0o600
            check.assert_called_once()
    finally:
        os.umask(old)


# ---------------------------------------------------------------------------
# HTTP 200 bodies that report a failure instead of a result
# ---------------------------------------------------------------------------

PLANTED = (
    "PLANTED-ERROR-CODE-7731",
    "Planted failure for Alice Example",
    "/srv/private/planted/path",
    "dummy-token-PLANTED-0001",
)
ERROR_ONLY_BODIES = [
    pytest.param(
        {
            "error": {
                "code": PLANTED[0],
                "message": PLANTED[1],
                "path": PLANTED[2],
                "token": PLANTED[3],
            }
        },
        id="nested-error",
    ),
    pytest.param(
        {
            "error": PLANTED[1],
            "code": PLANTED[0],
            "path": PLANTED[2],
            "token": PLANTED[3],
        },
        id="flat-error",
    ),
    pytest.param(
        {"errors": [{"code": PLANTED[0], "detail": PLANTED[1], "token": PLANTED[3]}]},
        id="errors-list",
    ),
]
FAILED_REPORT = (
    "UPSTREAM_ERROR: Synthflow API error 200 (the vendor reported that the "
    "operation failed). Check the arguments and the current state before retrying."
)


def _over(mode, action):
    from mcp import Client

    async def run():
        async with Client(server.mcp, cache=None, mode=mode) as session:
            return await action(session)

    return asyncio.run(run())


def _leaf_errors(error):
    """Flatten the SDK's task-group wrapping down to the protocol errors."""
    inner_errors = getattr(error, "exceptions", None)
    if isinstance(inner_errors, (list, tuple)):
        return [leaf for inner in inner_errors for leaf in _leaf_errors(inner)]
    return [error]


def _assert_nothing_planted(*surfaces):
    combined = "\n".join(repr(surface) for surface in surfaces)
    for marker in PLANTED:
        assert marker not in combined


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("body", ERROR_ONLY_BODIES)
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("who_am_i", {}),
        ("list_calls", {}),
        ("delete_agent", {"agent_id": "agent-1"}),
    ],
)
def test_error_only_http_200_is_a_safe_tool_error(
    mock_vendor, caplog, tool, arguments, body, mode
):
    import json
    import logging

    mock_vendor.fail(200, json.dumps(body))
    caplog.set_level(logging.DEBUG)
    result = _over(mode, lambda session: session.call_tool(tool, arguments))
    assert result.is_error is True
    assert text(result) == FAILED_REPORT
    assert not result.structured_content
    assert len(mock_vendor.requests) == 1
    _assert_nothing_planted(result.content, result.structured_content, caplog.text)


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("body", ERROR_ONLY_BODIES)
@pytest.mark.parametrize(
    ("uri", "direct"),
    [
        ("synthflow://agents", "agents_resource"),
        ("synthflow://phone_numbers", "phone_numbers_resource"),
    ],
)
def test_error_only_http_200_is_a_safe_resource_error(
    mock_vendor, caplog, uri, direct, body, mode
):
    import json
    import logging

    from mcp.server.mcpserver.exceptions import ResourceError

    mock_vendor.fail(200, json.dumps(body))
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ResourceError) as caught:
        getattr(server, direct)()
    assert str(caught.value) == FAILED_REPORT
    with pytest.raises(Exception) as wire:
        _over(mode, lambda session: session.read_resource(uri))
    leaves = _leaf_errors(wire.value)
    assert [str(leaf) for leaf in leaves] == [FAILED_REPORT]
    _assert_nothing_planted(caught.value, leaves, caplog.text)


@pytest.mark.parametrize(
    "record",
    [
        {"status": "ok", "response": {"assistants": []}, "error": None},
        {"response": {"model_id": "synthetic"}, "error": "synthetic warning"},
        {"model_id": "synthetic", "errors": ["synthetic"]},
        {"success": True, "error": "synthetic"},
        {"status": "ok", "response": {"answer": "synthetic"}},
    ],
)
def test_error_field_beside_a_result_is_still_returned(mock_vendor, record):
    import json

    mock_vendor.fail(200, json.dumps(record))
    assert client.SynthflowClient().who_am_i() == record
    result = _over("auto", lambda session: session.call_tool("who_am_i", {}))
    assert result.is_error is False
    assert json.loads(text(result)) == record
