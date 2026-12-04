"""``python -m shieldtv_mcp`` is the command line the service is started with."""

from __future__ import annotations

import subprocess
import sys

from shieldtv_mcp import __version__


def test_python_dash_m_runs_the_cli() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "shieldtv_mcp", "--version"], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == f"mcp-server-shieldtv {__version__}"
