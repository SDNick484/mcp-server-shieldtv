"""Keep the tool names in the docs in step with the server."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from shieldtv_mcp.server import mcp

ROOT = Path(__file__).parent.parent
# `mcp-server-shieldtv call [--option ...] <tool>`
CALL = re.compile(r"mcp-server-shieldtv call (?:--[a-z-]+ )*([a-z]\w*)")
TABLE_ROW = re.compile(r"^\| `(shield_\w+)` \|", re.M)


async def tool_names() -> set[str]:
    return {tool.name for tool in await mcp.list_tools()}


@pytest.mark.anyio
@pytest.mark.parametrize("doc", ["README.md", "HARDWARE_VALIDATION.md"])
async def test_documented_commands_name_real_tools(doc):
    called = set(CALL.findall((ROOT / doc).read_text()))
    assert called, "no `call` commands found: has the wording changed?"
    assert called <= await tool_names()


@pytest.mark.anyio
async def test_readme_table_lists_every_tool():
    assert set(TABLE_ROW.findall((ROOT / "README.md").read_text())) == await tool_names()
