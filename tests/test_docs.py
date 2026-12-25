"""Keep the tool names in the docs in step with the server."""

from __future__ import annotations

import ast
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


def test_source_strings_use_the_full_tool_names():
    # The model reads these: errors, warnings, tool descriptions, and resource titles.
    short = re.compile(
        r"(?<![\w.])(?:get_status|get_now_playing|get_remotes|list_apps|launch_app|send_key|set_power|reboot_shield)\b"
    )
    found = [
        f"{path.name}:{node.lineno}: {match[0]}"
        for path in sorted((ROOT / "src").rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        for match in short.finditer(node.value)
    ]
    assert not found
