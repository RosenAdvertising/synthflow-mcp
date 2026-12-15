#!/usr/bin/env python3
"""Synthflow MCP Server — voice agent management, calls, transcripts, phone numbers."""

import importlib.metadata
import json
import logging
import os
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import (
    ResourceError,
    ToolError,
    UnexpectedToolError,
)
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent
from pydantic import Field, ValidationError

from . import client as client_errors
from .client import SynthflowClient

logger = logging.getLogger(__name__)


_ARGUMENT_SHAPES = {
    (name, "page"): "integer of at least 1"
    for name in (
        "list_agents",
        "list_phone_numbers",
        "list_calls",
        "list_knowledge_bases",
    )
}
_ARGUMENT_SHAPES.update(
    {
        (name, "limit"): "integer between 1 and 200"
        for name in (
            "list_agents",
            "list_phone_numbers",
            "list_calls",
            "list_knowledge_bases",
        )
    }
)


class ActionableMCPServer(MCPServer):
    async def call_tool(self, name, arguments, context=None):
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError as exc:
            cause = exc.__cause__
            while cause is not None and isinstance(cause, (UnexpectedToolError,)):
                cause = cause.__cause__
            if isinstance(cause, client_errors.MissingCredentialsError):
                message = str(cause)
            elif isinstance(cause, client_errors.AuthenticationError):
                message = str(cause)
            elif isinstance(cause, client_errors.TransportError):
                message = str(cause)
            elif isinstance(cause, client_errors.RateLimitError):
                message = f"Synthflow rate limit reached (HTTP 429). Retry after {cause.retry_after} seconds."
            elif isinstance(cause, client_errors.NotFoundError):
                message = str(cause)
            elif isinstance(cause, client_errors.VendorHTTPError):
                message = str(cause)
            else:
                logger.warning("Tool call failed: unexpected error (tool=%s)", name)
                message = f"Error executing tool {name}"
            return CallToolResult(
                content=[TextContent(type="text", text=message)], is_error=True
            )
        except ToolError as exc:
            if isinstance(
                exc.__cause__,
                (
                    client_errors.PathIdentifierError,
                    client_errors.UpdateValidationError,
                ),
            ):
                raise ToolError(str(exc.__cause__)) from None
            if isinstance(exc.__cause__, ValidationError):
                registered = self._tool_manager.get_tool(name)
                properties = (
                    registered.parameters.get("properties", {}) if registered else {}
                )
                details = []
                for issue in exc.__cause__.errors(
                    include_input=False, include_url=False
                ):
                    field = (issue.get("loc") or ("argument",))[0]
                    if not isinstance(field, str) or field not in properties:
                        field = "argument"
                    shape = _ARGUMENT_SHAPES.get(
                        (name, field),
                        properties.get(field, {}).get(
                            "type", "the registered input shape"
                        ),
                    )
                    if not isinstance(shape, str):
                        shape = "the registered input shape"
                    if issue["type"] == "missing":
                        shape = "required " + shape
                    detail = f"Invalid argument '{field}': expected {shape}."
                    if detail not in details:
                        details.append(detail)
                message = (
                    " ".join(details)
                    or "Invalid tool arguments. Check the registered input shape."
                )
                logger.info("Tool call rejected: invalid arguments (tool=%s)", name)
                return CallToolResult(
                    content=[TextContent(type="text", text=message)], is_error=True
                )
            registered_names = {tool.name for tool in await self.list_tools()}
            safe_name = name if name in registered_names else "unknown"
            logger.warning("Tool call failed: anticipated error (tool=%s)", safe_name)
            return CallToolResult(
                content=[
                    TextContent(type="text", text=f"Error executing tool {safe_name}")
                ],
                is_error=True,
            )


ListLimit = Annotated[
    int,
    Field(
        ge=1,
        le=200,
        description="Maximum records returned by this tool call.",
    ),
]
PageNumber = Annotated[int, Field(ge=1, description="One-based API page number.")]


def _server_version() -> str:
    try:
        return importlib.metadata.version("synthflow-mcp")
    except importlib.metadata.PackageNotFoundError:
        try:
            from . import __version__ as pkg_version
        except ImportError:
            return "0.0.0+local"
        return str(pkg_version)


mcp = ActionableMCPServer(
    "synthflow-mcp",
    title="Synthflow MCP",
    version=_server_version(),
    instructions=(
        "List, inspect, create and delete Synthflow voice agents. Update an agent's "
        "name, system prompt or voice. List, inspect and provision phone numbers "
        "and assign agents to them. List, inspect and initiate calls and read "
        "transcripts. List and create knowledge bases. Read account usage and analytics."
    ),
)


# --- Account ---


@mcp.tool()
def who_am_i() -> str:
    """Return Synthflow account analytics and usage summary."""
    return json.dumps(SynthflowClient().who_am_i(), indent=2)


# --- Agents ---


@mcp.tool()
def list_agents(page: PageNumber = 1, limit: ListLimit = 25) -> str:
    """List at most limit Synthflow voice agents from one API page."""
    return json.dumps(SynthflowClient().list_agents(page=page, limit=limit), indent=2)


@mcp.tool()
def get_agent(agent_id: str) -> str:
    """Get details for a specific Synthflow agent by ID."""
    return json.dumps(SynthflowClient().get_agent(agent_id), indent=2)


@mcp.tool()
def create_agent(
    name: str,
    system_prompt: str,
    agent_type: str = "outbound",
    voice_id: str = "",
    language: str = "en-US",
    greeting_message: str = "Hello, how can I help you?",
    llm: str = "gpt-4.1",
) -> str:
    """Create a new Synthflow voice agent. agent_type: outbound | inbound | widget."""
    return json.dumps(
        SynthflowClient().create_agent(
            name,
            system_prompt,
            agent_type=agent_type,
            voice_id=voice_id,
            language=language,
            greeting_message=greeting_message,
            llm=llm,
        ),
        indent=2,
    )


@mcp.tool()
def update_agent(
    agent_id: str, name: str = "", system_prompt: str = "", voice_id: str = ""
) -> str:
    """Update an existing Synthflow agent's name, prompt, or voice."""
    client_errors.validate_agent_update(name, system_prompt, voice_id)
    return json.dumps(
        SynthflowClient().update_agent(
            agent_id, name=name, system_prompt=system_prompt, voice_id=voice_id
        ),
        indent=2,
    )


@mcp.tool()
def delete_agent(agent_id: str) -> str:
    """Delete a Synthflow agent by ID."""
    return json.dumps(SynthflowClient().delete_agent(agent_id), indent=2)


# --- Phone Numbers ---


@mcp.tool()
def list_phone_numbers(page: PageNumber = 1, limit: ListLimit = 25) -> str:
    """List at most limit provisioned phone numbers from one API page."""
    return json.dumps(
        SynthflowClient().list_phone_numbers(page=page, limit=limit), indent=2
    )


@mcp.tool()
def get_phone_number(number_id: str) -> str:
    """Get details for a specific Synthflow phone number by ID."""
    return json.dumps(SynthflowClient().get_phone_number(number_id), indent=2)


@mcp.tool()
def provision_phone_number(area_code: str = "", country: str = "US") -> str:
    """Create and provision a new phone number in Synthflow."""
    return json.dumps(
        SynthflowClient().provision_phone_number(area_code=area_code, country=country),
        indent=2,
    )


@mcp.tool()
def assign_agent_to_number(number_id: str, agent_id: str) -> str:
    """Update a phone number to assign a specific Synthflow agent to it."""
    return json.dumps(
        SynthflowClient().assign_agent_to_number(number_id, agent_id), indent=2
    )


# --- Calls ---


@mcp.tool()
def list_calls(page: PageNumber = 1, limit: ListLimit = 25, agent_id: str = "") -> str:
    """List at most limit calls from one API page, optionally by agent ID."""
    return json.dumps(
        SynthflowClient().list_calls(page=page, limit=limit, agent_id=agent_id),
        indent=2,
    )


@mcp.tool()
def get_call(call_id: str) -> str:
    """Get details for a specific Synthflow call by ID."""
    return json.dumps(SynthflowClient().get_call(call_id), indent=2)


@mcp.tool()
def get_call_transcript(call_id: str) -> str:
    """Get the full transcript for a Synthflow call."""
    return json.dumps(SynthflowClient().get_call_transcript(call_id), indent=2)


@mcp.tool()
def initiate_call(
    agent_id: str, to_number: str, name: str = "", from_number: str = ""
) -> str:
    """Create and initiate an outbound call using a Synthflow agent. name is the recipient's name."""
    return json.dumps(
        SynthflowClient().initiate_call(
            agent_id, to_number, name=name, from_number=from_number
        ),
        indent=2,
    )


# --- Knowledge Bases ---


@mcp.tool()
def list_knowledge_bases(page: PageNumber = 1, limit: ListLimit = 25) -> str:
    """List at most limit knowledge bases from one API page."""
    return json.dumps(
        SynthflowClient().list_knowledge_bases(page=page, limit=limit), indent=2
    )


@mcp.tool()
def create_knowledge_base(name: str, content: str) -> str:
    """Create a new knowledge base in Synthflow."""
    return json.dumps(SynthflowClient().create_knowledge_base(name, content), indent=2)


# --- Analytics ---


@mcp.tool()
def get_analytics(start_date: str = "", end_date: str = "") -> str:
    """Get Synthflow analytics, optionally filtered by date range (YYYY-MM-DD)."""
    return json.dumps(
        SynthflowClient().get_analytics(start_date=start_date, end_date=end_date),
        indent=2,
    )


# ── Resources ─────────────────────────────────────────────────────────────────


def _resource_json(read):
    try:
        return json.dumps(read(), indent=2)
    except (
        client_errors.MissingCredentialsError,
        client_errors.AuthenticationError,
        client_errors.TransportError,
        client_errors.RateLimitError,
        client_errors.NotFoundError,
        client_errors.VendorHTTPError,
    ) as exc:
        raise ResourceError(str(exc)) from None
    except Exception:
        raise ResourceError(
            "Unable to read this Synthflow resource. Try again or check the connection."
        ) from None


@mcp.resource("synthflow://agents", mime_type="application/json")
def agents_resource() -> str:
    """All Synthflow voice agents configured in this account — read-only reference data."""
    return _resource_json(lambda: SynthflowClient().list_agents(page=1, limit=100))


@mcp.resource("synthflow://phone_numbers", mime_type="application/json")
def phone_numbers_resource() -> str:
    """All provisioned Synthflow phone numbers — read-only reference data."""
    return _resource_json(
        lambda: SynthflowClient().list_phone_numbers(page=1, limit=100)
    )


@mcp.resource("synthflow://security-notes", mime_type="text/markdown")
def security_notes_resource() -> str:
    """Security posture and injection-risk guidance for the Synthflow MCP server."""
    return """# Synthflow MCP — Security Notes

## Agent prompt injection surface

The `system_prompt` field passed to `create_agent` and `update_agent` is transmitted
verbatim to Synthflow and becomes the live instruction set for a voice agent that speaks
directly to real callers (law-firm intake, after-hours answering). Any third-party content
placed into agent instructions — e.g. content drawn from a web search, an external
knowledge base, or caller-supplied text — is an **injection surface**.

Mitigations:
- Treat all caller-supplied content as untrusted input; never echo it back into a
  `system_prompt` or knowledge-base entry without sanitisation.
- Review `create_agent` / `update_agent` calls before executing them; prompt changes
  to production agents should be treated as code deploys.
- Restrict who or what can call `create_agent` / `update_agent` in your MCP client
  configuration.

## PII and call recordings

Legal intake calls may carry protected personal information (names, case details,
medical/financial data). Call transcripts retrieved via `get_call_transcript` should be:
- Stored only in systems that meet the firm's data-retention policy.
- Not logged to general-purpose observability pipelines without redaction.
- Treated as attorney-client privileged where applicable.

## API key scope

`SYNTHFLOW_API_KEY` grants full account access (agents, calls, knowledge bases,
phone numbers). Store it in the OS keyring or a secrets manager — never in source
code, `.env` files committed to version control, or plain-text logs.

## Rate limiting

Synthflow enforces per-account rate limits. The client retries up to three times
on 429 responses, with no more than 60 seconds of cumulative waiting per tool
call. Automated pipelines that enumerate calls or transcripts should add pacing
to reduce rate limits during interactive sessions.
"""


# ── Prompts ───────────────────────────────────────────────────────────────────


@mcp.prompt()
def setup_offhours_intake_agent() -> str:
    """Step-by-step guide to configure a Synthflow inbound agent for law-firm off-hours intake."""
    return """You are configuring a Synthflow voice agent for after-hours legal intake.
Follow these steps using the synthflow-mcp tools:

1. **Inventory existing agents** — call list_agents and note any existing intake agents
   to avoid duplicates and to reuse voice IDs or greeting patterns.

2. **Check provisioned numbers** — call list_phone_numbers to see which numbers are
   available and whether any are already assigned to an intake agent.

3. **Create or update the intake knowledge base** — call create_knowledge_base with
   the firm's practice areas, intake questions (name, case type, urgency), and escalation
   instructions (e.g. "If caller mentions injury or accident, flag as urgent").

4. **Create the agent** — call create_agent with:
   - name: a clear internal name such as "[Firm Name] after-hours intake"
   - system_prompt: Include the firm name, the intake questions to ask, instructions to
     collect caller name + phone + brief case description, and a closing statement that
     the attorney will call back within one business day.
   - agent_type: "inbound"
   - greeting_message: "Thank you for calling [Firm Name]. Our office is currently closed.
     I can take a message and have an attorney contact you. May I have your name?"
   - language: match the firm's primary client base (e.g. "en-US" or "es-US")

5. **Assign the agent to the intake number** — call assign_agent_to_number with the
   chosen number_id and the new agent's ID.

6. **Verify** — call get_agent and get_phone_number to confirm the assignment is live.

Security reminder: the system_prompt reaches live callers — do not include internal
escalation paths, pricing, or confidential firm procedures in the prompt text."""


@mcp.prompt()
def triage_recent_calls(agent_id: str) -> str:
    """Review and triage recent calls for a Synthflow intake agent."""
    return f"""Triage recent calls for Synthflow agent {agent_id}.

1. Call list_calls with agent_id="{agent_id}" and limit=50 to fetch recent calls.
2. For each call, call get_call to retrieve duration, status, and caller metadata.
3. For calls longer than 60 seconds, call get_call_transcript to read the conversation.
4. Classify each call:
   - HOT LEAD: caller described a legal matter and left contact details
   - CALLBACK NEEDED: caller was cut off, unclear outcome, or expressed urgency
   - INFO ONLY: caller asked a general question, no intake needed
   - WRONG NUMBER / SPAM: irrelevant call
5. Produce a triage list ordered by priority (HOT LEAD first), with one line per call:
   call_id | duration | classification | key detail (e.g. case type or caller name if given)
6. Flag any call where PII (full name + phone number) was captured — those transcripts
   should be handled according to the firm's data-retention policy."""


@mcp.prompt()
def review_agent_performance() -> str:
    """Analyse Synthflow analytics to assess agent effectiveness and call quality."""
    return """Review Synthflow agent performance using analytics and call data.

1. Call get_analytics (no date filter) to get the baseline account-level summary.
2. Call list_agents to enumerate all active agents.
3. For each agent:
   a. Call list_calls with agent_id and limit=100 to count recent call volume.
   b. Sample 5–10 transcripts via get_call_transcript to assess call quality:
      - Did the agent collect required intake fields (name, phone, case type)?
      - Were there long silences, repeated misunderstandings, or early hang-ups?
      - Did the agent follow its system_prompt greeting and closing exactly?
4. Flag agents that show:
   - High short-call rate (< 30s) — likely caller hang-ups
   - Missing intake fields in transcripts — prompt may need tightening
   - Repeated misunderstanding loops — knowledge base may be incomplete
5. Recommend: keep as-is / update prompt / update knowledge base / replace agent.
   For any recommended prompt change, draft the revised system_prompt text."""


STREAMABLE_HTTP_TRANSPORT = "streamable-http"


def _requested_transport() -> str:
    return os.environ.get("SYNTHFLOW_MCP_TRANSPORT", "stdio").strip().lower() or "stdio"


def _host() -> str:
    return os.environ.get("SYNTHFLOW_MCP_HOST", "127.0.0.1").strip() or "127.0.0.1"


def _port() -> int:
    raw = os.environ.get("PORT", "8080").strip()
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"PORT must be an integer, got {raw!r}") from None


# streamable_http_app applies Host and Origin checks itself only when
# transport_security is None and host is one of these exact strings.
_SDK_PROTECTED_BIND_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _transport_security() -> TransportSecuritySettings | None:
    """Return None only when the SDK auto-protects this exact bind host.

    Other spellings, including other loopback forms, need an explicit allow-list
    so a request cannot skip Host and Origin validation.
    """
    host = _host()
    if host in _SDK_PROTECTED_BIND_HOSTS:
        return None
    allowed_hosts = [
        item.strip()
        for item in os.environ.get("SYNTHFLOW_MCP_ALLOWED_HOSTS", "").split(",")
        if item.strip()
    ]
    if not allowed_hosts:
        raise SystemExit(
            "SYNTHFLOW_MCP_ALLOWED_HOSTS is required when SYNTHFLOW_MCP_HOST "
            f"is not exactly 127.0.0.1, localhost, or ::1 (got {host!r})"
        )
    allowed_origins = [
        item.strip()
        for item in os.environ.get("SYNTHFLOW_MCP_ALLOWED_ORIGINS", "").split(",")
        if item.strip()
    ]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


def create_serve_app():
    """Stateless Streamable HTTP app. JSON responses stay off so disconnects cancel."""
    return mcp.streamable_http_app(
        streamable_http_path="/mcp",
        host=_host(),
        stateless_http=True,
        transport_security=_transport_security(),
    )


def _serve_streamable_http() -> None:
    import uvicorn

    config = uvicorn.Config(
        create_serve_app(),
        host=_host(),
        port=_port(),
        access_log=False,
    )
    uvicorn.Server(config).run()


def main():
    transport = _requested_transport()
    if transport == "stdio":
        mcp.run()
        return
    if transport == STREAMABLE_HTTP_TRANSPORT:
        _serve_streamable_http()
        return
    raise SystemExit(
        "Unsupported SYNTHFLOW_MCP_TRANSPORT "
        f"{transport!r}; expected 'stdio' or '{STREAMABLE_HTTP_TRANSPORT}'."
    )


if __name__ == "__main__":
    main()
