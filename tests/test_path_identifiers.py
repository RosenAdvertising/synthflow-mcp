"""Regression coverage for every ID-bearing client path call site.

The transport boundary is replaced, so rejected identifiers must fail before
any HTTP call, including a preliminary read in a merge/update operation.
"""

import inspect
from unittest.mock import Mock

import pytest
import requests

from synthflow_mcp.client import PathIdentifierError, SynthflowClient

MAX_ID_LENGTH = 128

CASES = [
    ("get_agent", "agent_id"),
    ("update_agent", "agent_id"),
    ("delete_agent", "agent_id"),
    ("get_phone_number", "number_id"),
    ("assign_agent_to_number", "number_id"),
    ("get_call", "call_id"),
    ("get_call_transcript", "call_id"),
]


def client_and_arguments(method):
    client = object.__new__(SynthflowClient)
    response = requests.Response()
    response.status_code = 200
    response._content = b'{"id": "normal-id", "success": true}'
    session = Mock(spec=requests.Session)
    session.request.return_value = response
    client.session = session
    kwargs = {}
    for key, param in inspect.signature(getattr(client, method)).parameters.items():
        if param.default is not inspect.Parameter.empty or param.kind in (
            inspect.Parameter.VAR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        ):
            continue
        annotation = str(param.annotation)
        if "dict" in annotation or key in {"body", "fields", "overlay"}:
            kwargs[key] = {"name": "probe"}
        elif "int" in annotation:
            kwargs[key] = 1
        else:
            kwargs[key] = "normal-id"
    if "resource" in kwargs:
        kwargs["resource"] = "matters"
    if "path" in kwargs:
        kwargs["path"] = "/tasks"
    if method == "tag_call":
        kwargs["tag_ids"] = [1]
    if method == "update_contact" and SynthflowClient.__name__ == "CloudTalkClient":
        kwargs["name"] = "probe"
    if method == "update_agent":
        kwargs["name"] = "probe"
    return client, kwargs, session.request


@pytest.mark.parametrize(("method", "parameter"), CASES)
@pytest.mark.parametrize(
    "value",
    ["", ".", "..", "a/../b", "%2e%2e", "a?b", "a#b", "a\\b", " ", "a\n", None, True],
)
def test_invalid_path_id_never_reaches_transport(method, parameter, value):
    client, kwargs, request = client_and_arguments(method)
    kwargs[parameter] = value
    with pytest.raises(Exception) as caught:
        getattr(client, method)(**kwargs)
    error = caught.value
    assert parameter in str(error) or getattr(error, "field", None) == parameter
    assert "identifier" in str(error) or "identifier" in getattr(error, "expected", "")
    request.assert_not_called()


@pytest.mark.parametrize(("method", "parameter"), CASES)
@pytest.mark.parametrize(
    "value", ["normal-id", "550e8400-e29b-41d4-a716-446655440000", "123", 123]
)
def test_normal_path_id_reaches_transport(method, parameter, value):
    client, kwargs, request = client_and_arguments(method)
    kwargs[parameter] = value
    getattr(client, method)(**kwargs)
    calls = request.call_args_list
    assert calls
    assert any(str(value) in str(call) for call in calls)


@pytest.mark.parametrize(("method", "parameter"), [*CASES, ("list_calls", "agent_id")])
@pytest.mark.parametrize("length", [MAX_ID_LENGTH + 1, 100_000])
def test_overlong_id_never_reaches_transport(method, parameter, length):
    client, kwargs, request = client_and_arguments(method)
    kwargs[parameter] = "a" * length
    with pytest.raises(PathIdentifierError) as caught:
        getattr(client, method)(**kwargs)
    assert parameter in str(caught.value)
    assert f"at most {MAX_ID_LENGTH} characters" in str(caught.value)
    assert "aaa" not in str(caught.value)
    request.assert_not_called()


@pytest.mark.parametrize(("method", "parameter"), [*CASES, ("list_calls", "agent_id")])
def test_longest_allowed_id_reaches_transport(method, parameter):
    client, kwargs, request = client_and_arguments(method)
    kwargs[parameter] = "a" * MAX_ID_LENGTH
    getattr(client, method)(**kwargs)
    assert "a" * MAX_ID_LENGTH in str(request.call_args_list)


@pytest.mark.parametrize("value", [".", "..", "../../x", "a?b", " "])
def test_list_calls_filter_rejects_an_invalid_agent_id(value):
    client, _, request = client_and_arguments("list_calls")
    with pytest.raises(PathIdentifierError):
        client.list_calls(agent_id=value)
    request.assert_not_called()


def test_list_calls_without_a_filter_still_sends_the_request():
    client, _, request = client_and_arguments("list_calls")
    client.list_calls()
    assert request.call_args.kwargs["params"] == {"page": 1, "limit": 25}
