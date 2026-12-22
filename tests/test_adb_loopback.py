"""The real adb-shell transport (AdbDeviceTcpAsync) against tests/fake_adbd.py over 127.0.0.1.

test_adb.py replaces the device with a fake, so on its own it proves only that the library imports. These tests
send real ADB packets through the library's own asyncio TCP transport, signing with this server's signer, so a
Python release that breaks the transport (or the signer) fails here rather than on a real Shield. They run on every
Python in the CI matrix and must not be skipped.

Reliability: the daemon binds port 0 and the tests wait on I/O, never on a sleep. Everything that could wait
forever is bounded: the transport's own timeout is shortened for the silent daemon, and each test runs inside
`anyio.fail_after`.
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import pytest
from adb_shell.adb_device_async import AdbDeviceTcpAsync
from adb_shell.auth.keygen import keygen

from shieldtv_mcp import adb
from shieldtv_mcp.adb import BOOT_COMMAND, NOW_PLAYING_COMMAND, REMOTES_COMMAND, read_now_playing, run_command
from shieldtv_mcp.client import ShieldError

from .fake_adbd import FakeAdbd

pytestmark = pytest.mark.anyio

SHIELD_CERT = "ab" * 32
TEST_DEADLINE_S = 30.0  # far above any passing run, so a hang fails the test instead of the suite
OUTPUTS = {
    BOOT_COMMAND: "1\n",
    NOW_PLAYING_COMMAND: "Sessions Stack\n__UPTIME__\n1598.10 3000.00\n",
    REMOTES_COMMAND: "Bonded devices:\n__INPUT__\n",
}


@pytest.fixture(autouse=True)
async def deadline():
    with anyio.fail_after(TEST_DEADLINE_S):
        yield


@pytest.fixture
def adb_settings(settings, config_dir, monkeypatch):
    async def read_fingerprint(settings, host, timeout=5.0):
        return SHIELD_CERT

    monkeypatch.setattr(adb.identity, "read_fingerprint", read_fingerprint)
    s = dataclasses.replace(settings, adb=True, cert_sha256=SHIELD_CERT)
    adb.ensure_adb_key(s)
    return s


def pub_of(key_path: Path) -> bytes:
    return key_path.with_name(key_path.name + ".pub").read_bytes()


def real_device_at(port: int, transport_timeout_s: float | None = None) -> Callable[..., Any]:
    """A device_factory that builds the real AdbDeviceTcpAsync, but aimed at the daemon's port on loopback."""

    def build(host: str, adb_port: int, **kwargs: Any) -> AdbDeviceTcpAsync:
        assert adb_port == adb.ADB_PORT  # what the server asks for; only the destination is redirected
        if transport_timeout_s is not None:
            kwargs["default_transport_timeout_s"] = transport_timeout_s
        return AdbDeviceTcpAsync("127.0.0.1", port, **kwargs)

    return build


async def test_a_known_key_signs_in_and_a_constant_command_returns_the_daemons_output(adb_settings):
    async with FakeAdbd([pub_of(adb_settings.adb_key_path)], OUTPUTS) as daemon:
        text = await run_command(adb_settings, BOOT_COMMAND, device_factory=real_device_at(daemon.port))
    assert text == "1\n"
    assert daemon.commands == [BOOT_COMMAND]
    assert daemon.signatures_checked == 1 and daemon.signatures_rejected == 0  # accepted on the signature alone
    assert daemon.public_keys_offered == []  # no fallback, so no prompt on a real TV


async def test_the_parsers_get_the_daemons_output_through_the_real_transport(adb_settings):
    async with FakeAdbd([pub_of(adb_settings.adb_key_path)], OUTPUTS) as daemon:
        playing = await read_now_playing(adb_settings, device_factory=real_device_at(daemon.port))
    assert playing["state"] == "idle"
    assert daemon.commands == [NOW_PLAYING_COMMAND]


async def test_an_unknown_key_falls_back_to_sending_its_public_key(adb_settings, tmp_path):
    """What adb-setup relies on: a key the Shield has not seen makes it ask on the TV, and answering ends the login."""
    other = tmp_path / "other_adbkey"
    keygen(str(other))
    async with FakeAdbd([pub_of(other)], OUTPUTS) as daemon:  # knows a different key only
        text = await run_command(
            adb_settings, BOOT_COMMAND, auth_timeout_s=5.0, device_factory=real_device_at(daemon.port)
        )
        assert text == "1\n"
        assert daemon.signatures_checked == 1 and daemon.signatures_rejected == 1
        assert daemon.public_keys_offered == [pub_of(adb_settings.adb_key_path)]
        # It is now authorized: the next login is by signature, with no prompt.
        await run_command(adb_settings, BOOT_COMMAND, device_factory=real_device_at(daemon.port))
        assert daemon.signatures_checked == 2 and daemon.signatures_rejected == 1
        assert len(daemon.public_keys_offered) == 1


async def test_a_daemon_that_never_answers_ends_in_the_servers_timeout_error(adb_settings):
    async with FakeAdbd([], OUTPUTS, silent=True) as daemon:
        started = time.monotonic()
        with pytest.raises(ShieldError) as caught:
            await run_command(adb_settings, BOOT_COMMAND, device_factory=real_device_at(daemon.port, 0.5))
        elapsed = time.monotonic() - started
    assert "Couldn't reach the Shield over ADB" in str(caught.value)
    assert "TcpTimeoutException" in str(caught.value)
    assert elapsed < 10  # the 0.5 s transport timeout, not the 30 s test deadline


async def test_an_unanswered_prompt_ends_in_a_timeout_error_too(adb_settings, tmp_path):
    """The key is unknown and nobody presses Allow: the login waits auth_timeout_s, then fails (it doesn't hang)."""
    other = tmp_path / "other_adbkey"
    keygen(str(other))
    async with FakeAdbd([pub_of(other)], OUTPUTS, accept_new_keys=False) as daemon:
        with pytest.raises(ShieldError) as caught:
            await run_command(
                adb_settings, BOOT_COMMAND, auth_timeout_s=0.5, device_factory=real_device_at(daemon.port)
            )
    assert "Couldn't reach the Shield over ADB" in str(caught.value)
    assert daemon.public_keys_offered == [pub_of(adb_settings.adb_key_path)]
