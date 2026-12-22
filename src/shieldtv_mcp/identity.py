"""Is the device at an address the Shield that `pair` paired with?

The Shield shows the same TLS certificate on its pairing port every time (ASSUMPTION S-CERT-STABLE), and only the
Shield holds that certificate's private key. So its SHA-256 fingerprint, saved in config.json as ``cert_sha256``,
names the device. The MAC address in the certificate's subject doesn't: it is public, and any device can put it in a
certificate of its own.

Two places depend on it: adopting a new address (client.ShieldClient.rediscover), and every ADB connection
(adb.require_shield), because ADB over TCP proves who we are to the device and nothing about the device to us.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ssl

from .config import Settings

TIMEOUT_S = 5.0


def _context(settings: Settings) -> ssl.SSLContext:
    """TLS as the library speaks it: our client certificate, and no CA check (the Shield's is self-signed).
    The caller compares the fingerprint, which is stricter."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.load_cert_chain(settings.cert_path, settings.key_path)
    return ctx


async def read_fingerprint(settings: Settings, host: str, timeout: float = TIMEOUT_S) -> str:
    """The SHA-256 of the certificate the device at `host` shows on its pairing port, as lower-case hex.

    A TLS connect only: no pairing starts and no code appears. The handshake proves the device holds the
    certificate's key. Raises OSError (ssl.SSLError is one) or TimeoutError when there is no answer.
    """
    ctx = await asyncio.to_thread(_context, settings)
    _, writer = await asyncio.wait_for(asyncio.open_connection(host, settings.pairing_port, ssl=ctx), timeout)
    try:
        der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    finally:
        writer.close()
        with contextlib.suppress(OSError, TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), 1.0)
    if not der:
        raise ConnectionError(f"{host} showed no certificate")
    return hashlib.sha256(der).hexdigest()
