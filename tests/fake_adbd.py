"""A minimal ADB daemon on a loopback port, for tests/test_adb_loopback.py.

It speaks only what one authenticated shell command needs, over the real ADB wire format (a 24-byte header of
six little-endian words, then the data): CNXN, AUTH (token, signature, public-key fallback), OPEN, OKAY, WRTE and
CLSE. It is test code: it is not part of the package and the simulator has no ADB side.

It is written from the ADB protocol (AOSP's ``adb/protocol.txt`` and ``adb/auth.cpp``), not from adb-shell, so
that a mistake in the library's framing or signing is not mirrored here. Only the signature check uses the
Android public key format, which adb-shell's keygen writes (``base64(RSAPublicKey struct) + " user@host"``).

The daemon answers a fixed table of shell commands with fixed output, and refuses anything else with CLSE.
The table's keys must be constants of ``shieldtv_mcp.adb.COMMANDS``: nothing else is ever served, so no test
can turn this into a shell.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import secrets
import struct
from collections.abc import Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa, utils

from shieldtv_mcp.adb import COMMANDS

# A command is its four ASCII letters read as a little-endian word.
CNXN, AUTH, OPEN, OKAY, WRTE, CLSE = (
    int.from_bytes(name, "little") for name in (b"CNXN", b"AUTH", b"OPEN", b"OKAY", b"WRTE", b"CLSE")
)
AUTH_TOKEN, AUTH_SIGNATURE, AUTH_RSAPUBLICKEY = 1, 2, 3
VERSION = 0x01000000
MAX_DATA = 256 * 1024
HEADER = struct.Struct("<6I")  # command, arg0, arg1, data length, data checksum, command ^ 0xFFFFFFFF
MAX_FRAME = 1024 * 1024  # a longer data field is refused rather than buffered
RSA_KEY_WORDS = 64  # a 2048-bit key


def pack(command: int, arg0: int, arg1: int, data: bytes = b"") -> bytes:
    return HEADER.pack(command, arg0, arg1, len(data), sum(data) & 0xFFFFFFFF, command ^ 0xFFFFFFFF) + data


def rsa_public_key(android_key: bytes) -> rsa.RSAPublicKey:
    """Android's RSAPublicKey struct (the content of an ``adbkey.pub`` file, base64) as a public key.

    The struct is: modulus length in words, n0inv, the modulus and rr (little-endian, 256 bytes each), the exponent.
    """
    blob = base64.b64decode(android_key.split(b" ", 1)[0].rstrip(b"\0"))
    words, _n0inv = struct.unpack_from("<II", blob)
    rest = blob[8:]
    assert words == RSA_KEY_WORDS, f"expected a 2048-bit key, got {words} words"
    size = words * 4
    modulus = int.from_bytes(rest[:size], "little")
    (exponent,) = struct.unpack_from("<I", rest, 2 * size)
    return rsa.RSAPublicNumbers(exponent, modulus).public_key()


class FakeAdbd:
    """Listens on 127.0.0.1, port chosen by the OS (``port``, once started).

    known_keys: public key files' contents. A login signed by one of them is accepted. Any other key falls back to
    AUTH_RSAPUBLICKEY; with ``accept_new_keys`` the owner "presses Allow on the TV", so it is added and the login
    completes.
    shell_outputs: the fixed table, shell command -> output.
    silent: accept connections and never answer (a wedged or filtered device).

    What happened is recorded for the test to check: ``signatures_checked``, ``signatures_rejected``,
    ``public_keys_offered`` (the AUTH_RSAPUBLICKEY data, without its trailing NUL) and ``commands`` (the shell
    commands served).
    """

    def __init__(
        self,
        known_keys: list[bytes],
        shell_outputs: Mapping[str, str] | None = None,
        *,
        accept_new_keys: bool = True,
        silent: bool = False,
    ) -> None:
        outputs = dict(shell_outputs or {})
        extra = set(outputs) - COMMANDS
        assert not extra, f"the daemon may only answer the constants in adb.COMMANDS, not {extra}"
        self.known_keys = list(known_keys)
        self.shell_outputs = outputs
        self.accept_new_keys = accept_new_keys
        self.silent = silent
        self.signatures_checked = 0
        self.signatures_rejected = 0
        self.public_keys_offered: list[bytes] = []
        self.commands: list[str] = []
        self.port = 0
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    async def __aenter__(self) -> FakeAdbd:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._server is not None
        self._server.close()
        for writer in list(self._writers):  # wait_closed() waits for these on Python 3.12+
            writer.close()
        await self._server.wait_closed()

    # --- one connection ---------------------------------------------------------------
    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            if self.silent:
                await reader.read()  # until the client gives up and closes
                return
            token = b""
            while True:
                command, arg0, arg1, data = await self._read_packet(reader)
                if command == CNXN:
                    token = secrets.token_bytes(20)
                    writer.write(pack(AUTH, AUTH_TOKEN, 0, token))
                elif command == AUTH and arg0 == AUTH_SIGNATURE:
                    if self._signature_ok(token, data):
                        writer.write(self._connected())
                    else:  # as adbd does: a new token, so the client can try its next key or send its own
                        token = secrets.token_bytes(20)
                        writer.write(pack(AUTH, AUTH_TOKEN, 0, token))
                elif command == AUTH and arg0 == AUTH_RSAPUBLICKEY:
                    key = data.rstrip(b"\0")
                    self.public_keys_offered.append(key)
                    if not self.accept_new_keys:
                        continue  # the TV prompt is never answered
                    self.known_keys.append(key)
                    writer.write(self._connected())
                elif command == OPEN:
                    await self._open(writer, arg0, data)
                # OKAY (the client acknowledging our WRTE) and CLSE (its half of the close) need no answer.
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass  # the client hung up
        finally:
            self._writers.discard(writer)
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    @staticmethod
    async def _read_packet(reader: asyncio.StreamReader) -> tuple[int, int, int, bytes]:
        command, arg0, arg1, length, checksum, magic = HEADER.unpack(await reader.readexactly(HEADER.size))
        assert magic == command ^ 0xFFFFFFFF, "bad magic"
        assert length <= MAX_FRAME, "frame too long"
        data = await reader.readexactly(length) if length else b""
        assert checksum == sum(data) & 0xFFFFFFFF, "bad checksum"
        return command, arg0, arg1, data

    @staticmethod
    def _connected() -> bytes:
        return pack(CNXN, VERSION, MAX_DATA, b"device::ro.product.name=fake;features=\0")

    def _signature_ok(self, token: bytes, signature: bytes) -> bool:
        """True if one known key signed `token`: PKCS#1 v1.5 over the 20 bytes taken as a SHA-1 digest."""
        self.signatures_checked += 1
        for key in self.known_keys:
            try:
                rsa_public_key(key).verify(signature, token, padding.PKCS1v15(), utils.Prehashed(hashes.SHA1()))
            except InvalidSignature:
                continue
            return True
        self.signatures_rejected += 1
        return False

    async def _open(self, writer: asyncio.StreamWriter, client_id: int, data: bytes) -> None:
        """OPEN "shell:<command>": OKAY, the output in one WRTE, then CLSE. Anything not in the table gets CLSE."""
        daemon_id = 1
        service, _, command = data.rstrip(b"\0").decode("utf-8", "replace").partition(":")
        if service != "shell" or command not in self.shell_outputs:
            writer.write(pack(CLSE, 0, client_id))  # refused: a zero id as in the protocol's open failure
            return
        self.commands.append(command)
        writer.write(pack(OKAY, daemon_id, client_id))
        writer.write(pack(WRTE, daemon_id, client_id, self.shell_outputs[command].encode()))
        writer.write(pack(CLSE, daemon_id, client_id))
