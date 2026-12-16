"""One version everywhere a client or a release tool can see it.

The package, the lockfile, the server's initialize and discover answers and the
capabilities resource must agree, whatever an installed metadata record says.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.metadata
import json
import re
from pathlib import Path

import pytest
from mcp import Client
from mcp.types import TextResourceContents

import synthflow_mcp
from synthflow_mcp import server

REPO_ROOT = Path(__file__).resolve().parent.parent


def project_version() -> str:
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    project = text.split("[project]", 1)[1].split("\n[", 1)[0]
    match = re.search(r'^version\s*=\s*"([^"]+)"', project, re.M)
    assert match, "pyproject.toml has no [project].version"
    return match[1]


def locked_version() -> str:
    lock = (REPO_ROOT / "uv.lock").read_text(encoding="utf-8")
    match = re.search(
        r'\[\[package\]\]\nname = "synthflow-mcp"\nversion = "([^"]+)"', lock
    )
    assert match, "uv.lock has no synthflow-mcp package entry"
    return match[1]


def served_versions(mode: str) -> tuple[str, str]:
    async def run():
        async with Client(server.mcp, cache=None, mode=mode) as client:
            info = client.server_info
            capabilities = await client.read_resource("synthflow://capabilities")
            content = capabilities.contents[0]
            assert isinstance(content, TextResourceContents)
            return (
                info.version if info else "",
                json.loads(content.text)["version"],
            )

    return asyncio.run(run())


def test_package_pyproject_and_lockfile_agree() -> None:
    assert synthflow_mcp.__version__ == project_version() == locked_version()
    assert server.mcp.version == synthflow_mcp.__version__


@pytest.mark.parametrize("mode", ["legacy", "auto"], ids=["initialize", "discover"])
def test_initialize_discover_and_capabilities_report_the_package_version(mode) -> None:
    server_info, capabilities = served_versions(mode)
    assert server_info == capabilities == synthflow_mcp.__version__ == project_version()


@pytest.mark.parametrize(
    "installed",
    [
        pytest.param(lambda _name: "0.1.0", id="stale-0.1.0"),
        pytest.param(
            lambda name: (_ for _ in ()).throw(
                importlib.metadata.PackageNotFoundError(name)
            ),
            id="not-installed",
        ),
    ],
)
def test_installed_metadata_cannot_change_the_served_version(
    monkeypatch: pytest.MonkeyPatch, installed
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", installed)
    reloaded = importlib.reload(server)
    try:
        assert reloaded.mcp.version == synthflow_mcp.__version__ == project_version()
        assert served_versions("legacy") == (
            synthflow_mcp.__version__,
            synthflow_mcp.__version__,
        )
    finally:
        monkeypatch.undo()
        importlib.reload(server)
