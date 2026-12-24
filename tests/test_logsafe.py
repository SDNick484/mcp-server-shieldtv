"""Log redaction.

Shared by the sibling servers along with logsafe.py; only the package name in
the import below differs between repos. Change it in mcp-server-shared, not in
a copy, then sync.
"""

from __future__ import annotations

import logging
import re
import time

import pytest

from shieldtv_mcp import logsafe
from shieldtv_mcp.logsafe import (
    RedactingFormatter,
    clear_custom_patterns,
    clear_identifier_patterns,
    mask_email,
    mask_host_port,
    mask_ip,
    mask_url,
    redact,
    redact_secrets,
    register_custom_pattern,
    register_identifier_pattern,
    setup_logging,
)

JWT = "eyJhbGciOiJSUzI1NiIsImtpZCI6ImFiYyJ9.eyJpc3MiOiJodHRwczovL3RlYW0iLCJlbWFpbCI6Im5AZXhhbXBsZS5jb20ifQ.c2lnbmF0dXJl"


@pytest.fixture
def custom_patterns(monkeypatch):
    """An empty custom-rule list per test, put back afterwards, so rules registered (or cleared)
    here don't leak into other tests, and rules a sibling registers at import don't leak in."""
    monkeypatch.setattr(logsafe, "_CUSTOM_PATTERNS", [])
    monkeypatch.setattr(logsafe, "_IDENTIFIER_PATTERNS", [])


def test_addresses_and_macs():
    assert redact("eISCP -> 192.0.2.147 PWR01") == "eISCP -> x.x.x.147 PWR01"
    assert redact("mac 00:00:5E:00:53:AF / 00005E0053AF") == "mac xx:xx:xx:xx:53:AF / xxxxxxxx53AF"
    assert redact("simulator at 127.0.0.1:60128") == "simulator at 127.0.0.1:60128"  # loopback kept
    assert redact("bound to 0.0.0.0:8000") == "bound to 0.0.0.0:8000"  # unspecified kept


def test_lowercase_bare_macs():
    assert redact("topic sofabaton/00005e0053af/up") == "topic sofabaton/xxxxxxxx53af/up"
    assert redact("id 00005e0053aF") == "id xxxxxxxx53aF"  # mixed case: the kept four keep theirs
    # Twelve hex digits inside a longer token (a git SHA, a UUID part) are left alone.
    assert redact("commit 16809a6f0a1b2c3d4e5f") == "commit 16809a6f0a1b2c3d4e5f"
    assert redact("uuid c5c5c5c5-0000-4000-8000-000000000025") == "uuid c5c5c5c5-0000-4000-8000-000000000025"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("connect 2001:db8::1 ok", "connect x:x::1 ok"),
        ("link fe80::1ff:fe00:abcd", "link x:x::abcd"),
        ("full 2001:0db8:85a3:0000:0000:8a2e:0370:7334", "full x:x::7334"),
        ("upper 2001:DB8::ABCD", "upper x:x::ABCD"),
        ("url http://[2001:db8::abcd]:8080/", "url http://[x:x::abcd]:8080/"),
        ("scoped fe80::1%eth0", "scoped x:x::1%eth0"),
        ("prefix 2001:db8::", "prefix x:x::0"),
        ("connected to 2001:db8::1.", "connected to x:x::1."),  # end of a sentence
        ("ipv6:fe80::1 up", "ipv6:x:x::1 up"),  # after a label's colon
        ("mapped ::ffff:192.0.2.5", "mapped ::ffff:x.x.x.5"),  # the IPv4 rule takes the tail
    ],
)
def test_ipv6_addresses(line, expected):
    assert redact(line) == expected


@pytest.mark.parametrize(
    "line",
    [
        "loopback [::1]:8000",
        "listening on ::",
        "loopback 0:0:0:0:0:0:0:1",
        "at 10:23:45 on C++ std::vector",
        "Error::Io from serde_json::de",
    ],
)
def test_ipv6_leaves_loopback_unspecified_and_look_alikes(line):
    assert redact(line) == line


def test_ipv6_and_macs_dont_clobber_each_other():
    # A six-pair MAC isn't an IPv6 address (no "::", too few groups): the MAC rule still has it.
    assert redact("mac 00:00:5E:00:53:AF") == "mac xx:xx:xx:xx:53:AF"
    assert redact("mac 00:00:5e:00:53:af.") == "mac xx:xx:xx:xx:53:af."
    assert redact("mac 00-00-5E-00-53-AF") == "mac xx:xx:xx:xx:53-AF"
    # Eight two-digit groups are an address, redacted whole, not a MAC with its tail masked.
    assert redact("addr fe80:0:0:0:aa:bb:cc:dd") == "addr x:x::dd"
    assert redact("addr 20:01:0d:b8:00:00:00:01") == "addr x:x::01"
    # And one kept as loopback isn't then picked apart by the MAC rule.
    assert redact("lo 00:00:00:00:00:00:00:01") == "lo 00:00:00:00:00:00:00:01"
    both = "mac 00:00:5E:00:53:AF on 2001:db8::53af"
    assert redact(both) == "mac xx:xx:xx:xx:53:AF on x:x::53af"


def test_ipv4_at_the_end_of_a_sentence():
    assert redact("connected to 192.0.2.5.") == "connected to x.x.x.5."
    assert redact("version 1.2.3.4.5") == "version 1.2.3.4.5"  # five groups: not an address


def test_ipv6_is_an_address_not_a_secret():
    assert redact_secrets("from 2001:db8::1") == "from 2001:db8::1"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("?token=secret123&foo=bar", "?token=***&foo=bar"),
        (
            "GET http://10.0.0.5/api?volume=3&API_KEY=abc&apikey=def#frag",
            "GET http://10.0.0.5/api?volume=3&API_KEY=***&apikey=***#frag",
        ),
        ("/x?key=k1&secret=s2&password=p3&pass=p4 done", "/x?key=***&secret=***&password=***&pass=*** done"),
        ("/x?Token=AbC", "/x?Token=***"),  # names match in any case and keep theirs
        ('{"url": "http://h/?token=abc", "n": 1}', '{"url": "http://h/?token=***", "n": 1}'),  # quote kept
        ("(see /x?key=abc)", "(see /x?key=***)"),
        # Only whole parameter names, and only in a query string: these aren't secrets.
        ("/x?monkey=1&keyboard=2&passphrase_hint=3", "/x?monkey=1&keyboard=2&passphrase_hint=3"),
        ("key=value outside a URL", "key=value outside a URL"),
        ("/x?token=&next=1", "/x?token=&next=1"),  # nothing to hide
        ("http://127.0.0.1:8000?email=user@example.com", "http://127.0.0.1:8000?email=user@example.com"),
        ("http://127.0.0.1:8000#frag@section", "http://127.0.0.1:8000#frag@section"),
    ],
)
def test_url_query_secrets(line, expected):
    assert redact_secrets(line) == expected


def test_json_secret_redaction():
    json_text = (
        '{"access_token": "secret-token", "refresh_token": "refresh-123", "client_secret": "cs-456", '
        '"client-key": "ck-789", "api_key": "ak-1", "apikey": "ak-2", "password": "pw", "secret": "s", "n": 1}'
    )
    assert redact_secrets(json_text) == (
        '{"access_token": "***", "refresh_token": "***", "client_secret": "***", '
        '"client-key": "***", "api_key": "***", "apikey": "***", "password": "***", "secret": "***", "n": 1}'
    )
    py_dict = "{'password': 'my-password', 'apikey': 'key-abc'}"
    assert redact_secrets(py_dict) == "{'password': '***', 'apikey': '***'}"


@pytest.mark.parametrize(
    "line, expected",
    [
        # OAuth callbacks and token endpoints: the names _QUERY_SECRET used to miss
        ("GET /cb?access_token=S3CRET&state=x", "GET /cb?access_token=***&state=x"),
        ("GET /cb?code=S3CRET&id_token=S3CRET&refresh_token=S3CRET", "GET /cb?code=***&id_token=***&refresh_token=***"),
        ("https://h/x?client_secret=S3CRET&sig=S3CRET&auth=S3CRET", "https://h/x?client_secret=***&sig=***&auth=***"),
        # Every Authorization scheme, not just Bearer
        ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "Authorization: Basic [redacted]"),
        ("authorization: Token S3CRET-abc", "authorization: Token [redacted]"),
        ("Proxy-Authorization: Digest S3CRET", "Proxy-Authorization: Digest [redacted]"),
        ("{'authorization': 'Basic S3CRET'}", "{'authorization': 'Basic [redacted]'}"),
        ("a basic check", "a basic check"),  # the word in prose is not a credential
        # Cloudflare Access service tokens and session cookie
        ("CF-Access-Client-Id: 0123abcd.access", "CF-Access-Client-Id: ***"),
        ("CF-Access-Client-Secret: 0123456789abcdef0123456789abcdef", "CF-Access-Client-Secret: ***"),
        ("Cookie: CF_Authorization=S3CRET; theme=dark", "Cookie: CF_Authorization=[redacted]; theme=dark"),
        ("Set-Cookie: CF_Authorization=S3CRET; Path=/", "Set-Cookie: CF_Authorization=[redacted]; Path=/"),
        # Dict/headers reprs, as httpx and aiohttp exceptions print them
        (
            "headers={'cf-access-client-secret': 'S3CRET', 'x-api-key': 'S3CRET', 'token': 'S3CRET', 'host': 'h'}",
            "headers={'cf-access-client-secret': '***', 'x-api-key': '***', 'token': '***', 'host': 'h'}",
        ),
        # Device pairing secrets in JSON blobs (webOS client-key, pairing pins, Wi-Fi PSKs)
        (
            '{"pairing_key": "S3CRET", "pin": "1234", "psk": "S3CRET", "code": 200}',
            '{"pairing_key": "***", "pin": "***", "psk": "***", "code": 200}',
        ),
        # .env / shell style; names that aren't secrets stay
        (
            "MQTT_PASSWORD=S3CRET CF_ACCESS_AUD=abc123 MQTT_HOST=broker",
            "MQTT_PASSWORD=*** CF_ACCESS_AUD=abc123 MQTT_HOST=broker",
        ),
        ("HA_TOKEN=S3CRET", "HA_TOKEN=***"),
        ("MQTT_PASSWORD= (unset)", "MQTT_PASSWORD= (unset)"),
        # Header-style lines at the start of a line; a sentence mentioning the word is left alone
        ("x-api-key: S3CRET, next", "x-api-key: ***, next"),
        ("the token: expired at noon", "the token: expired at noon"),
    ],
)
def test_more_secret_shapes(line, expected):
    assert redact_secrets(line) == expected
    assert redact(line) == expected  # the address rules don't disturb these


def test_mask_email():
    assert mask_email("user@example.com") == "u***@example.com"
    assert mask_email("a@b") == "a***@b"
    assert mask_email("not-an-email") == "not-an-email"
    assert mask_email("") == ""


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("denied: user@example.com", "denied: u***@example.com"),
        ("from=first.last+tag@mail.example.org,", "from=f***@mail.example.org,"),
        ("<User_1@Example.COM>", "<U***@Example.COM>"),
        ("send to user@example.com.", "send to u***@example.com."),
        ("user@example.com: not allowed", "u***@example.com: not allowed"),
        ("mailto:user@example.com", "mailto:u***@example.com"),
        ('{"email": "user@example.com"}', '{"email": "u***@example.com"}'),
        ("MCP_ALLOWED_EMAILS=a@example.com,bob@example.com", "MCP_ALLOWED_EMAILS=a***@example.com,b***@example.com"),
        ("https://example.com/users/user@example.com/", "https://example.com/users/u***@example.com/"),
    ],
)
def test_email_addresses_are_masked(line, expected):
    assert redact(line) == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        # URL userinfo: a password is a secret (_URL_PASSWORD); a bare user name isn't an address.
        ("mqtt://user:hunter2@broker.example.com:1883", "mqtt://user:***@broker.example.com:1883"),
        ("ssh://git@git.example.com/repo.git", "ssh://git@git.example.com/repo.git"),
        ("https://user@example.com/path", "https://user@example.com/path"),
        # scp-style git remotes.
        ("git@github.com:owner/repo.git", "git@github.com:owner/repo.git"),
        # Decorators in a traceback, and a JWT that happens to sit next to an @.
        ('    @app.route("/x")', '    @app.route("/x")'),
        ("@functools.wraps(fn)", "@functools.wraps(fn)"),
        ("eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl@example.com", "[jwt redacted]@example.com"),
        ("dGVzdA==@example.com", "dGVzdA==@example.com"),
        # Not a domain: no letters-only TLD.
        ("admin@192.0.2.5:22", "admin@x.x.x.5:22"),
        ("user@localhost", "user@localhost"),
    ],
)
def test_email_rule_leaves_look_alikes_alone(line, expected):
    assert redact(line) == expected


@pytest.mark.parametrize("blob", ["a" * 100_000, "a" * 100_000 + "@", "0" * 100_000 + "://", "a." * 50_000 + "@"])
def test_a_long_token_is_redacted_in_linear_time(blob):
    # Logging runs on the event loop: a rule that backtracks over a long hex/base64 blob stalls the
    # server. 100 KB took 20 s with the old unanchored URL-password rule; linear rules take ms.
    start = time.perf_counter()
    redact(f"payload {blob} end")
    assert time.perf_counter() - start < 2.0


def test_email_addresses_show_when_address_redaction_is_off():
    # An address identifies a person; it isn't a credential, so --no-redact shows it like an IP.
    assert redact_secrets("denied: user@example.com") == "denied: user@example.com"


# --- property-based: the rules must be idempotent and leave no address behind ------------------
# hypothesis is optional for the siblings (it isn't in their dev dependencies): without it only
# these tests are skipped, never the module (a module-level importorskip would skip everything).
try:
    import hypothesis
    import hypothesis.strategies as st
except ImportError:  # pragma: no cover
    hypothesis = None  # type: ignore[assignment]

needs_hypothesis = pytest.mark.skipif(hypothesis is None, reason="property tests need hypothesis")
if hypothesis is not None:
    _settings = hypothesis.settings(max_examples=300, deadline=None, suppress_health_check=list(hypothesis.HealthCheck))

    @needs_hypothesis
    @_settings
    @hypothesis.given(st.text(alphabet=st.sampled_from("0123456789abcdefABCDEF:.-x /?&=@eyJ,;+_*"), max_size=40))
    def test_redact_is_idempotent(text):
        """Redacting a redacted line changes nothing: a line can safely pass through two handlers."""
        once = redact(text)
        assert redact(once) == once

    @needs_hypothesis
    @_settings
    @hypothesis.given(st.text(max_size=8), st.ip_addresses(v=4), st.text(max_size=8))
    def test_no_ipv4_survives_redact(pre, ip, post):
        text = str(ip)
        hypothesis.assume(not text.startswith(("127.", "0.")))
        assert text not in redact(f"{pre} {text} {post}")

    @needs_hypothesis
    @_settings
    @hypothesis.given(st.ip_addresses(v=6), st.text(alphabet="abcxyz ,.;", max_size=8))
    def test_no_ipv6_survives_redact(ip, around):
        hypothesis.assume(not (ip.is_loopback or ip.is_unspecified))
        # A dotted tail of 0.x or 127.x ("::ffff:127.0.0.1") is kept on purpose, as the bare 0.x and
        # 127.x addresses are (test_no_ipv4_survives_redact makes the same assumption).
        hypothesis.assume(not str(ip).rsplit(":", 1)[1].startswith(("127.", "0.")))
        assert str(ip) not in redact(f"{around} {ip} {around}")

    @needs_hypothesis
    @_settings
    @hypothesis.given(st.emails(), st.sampled_from([" ", ", ", "<", "(", "=", ": ", '"']))
    def test_no_email_local_part_survives_redact(email, sep):
        local, _, domain = email.rpartition("@")
        hypothesis.assume(len(local) > 1 and "." in domain and domain.rsplit(".", 1)[1].isalpha())
        hypothesis.assume(all(c.isalnum() or c in "._%+-" for c in local))
        once = redact(f"to{sep}{email} ok")
        assert f"{local}@" not in once
        assert redact(once) == once

    @needs_hypothesis
    @_settings
    @hypothesis.given(st.text(alphabet=st.sampled_from("ab.@:/+-_=*xyz.com"), max_size=40))
    def test_email_rule_is_idempotent(text):
        once = redact(text)
        assert redact(once) == once


def test_identifier_patterns(custom_patterns):
    register_identifier_pattern(r"device-[0-9a-f]{4}")
    line = "connected to device-abcd at 192.0.2.10"
    assert redact(line) == "connected to [redacted] at x.x.x.10"
    # Identifier patterns are skipped when address redaction is disabled
    assert redact_secrets(line) == "connected to device-abcd at 192.0.2.10"
    clear_identifier_patterns()
    assert redact(line) == "connected to device-abcd at x.x.x.10"


def test_custom_patterns(custom_patterns):
    register_custom_pattern(re.compile(r'("client-key":\s*")[^"]+'), r"\1***")
    register_custom_pattern(r"\bPIN (\d+)", lambda m: "PIN " + "#" * len(m.group(1)))  # a string compiles
    line = 'register {"client-key": "a1b2c3d4"} PIN 1234 at 192.0.2.20'
    assert redact_secrets(line) == 'register {"client-key": "***"} PIN #### at 192.0.2.20'
    # Custom rules are secrets: the formatter applies them with addresses shown or hidden.
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "%s", (line,), None)
    assert RedactingFormatter("%(message)s", addresses=False).format(record) == (
        'register {"client-key": "***"} PIN #### at 192.0.2.20'
    )
    assert RedactingFormatter("%(message)s").format(record) == 'register {"client-key": "***"} PIN #### at x.x.x.20'


def test_custom_pattern_default_replacement(custom_patterns):
    register_custom_pattern(r"pairing-[0-9a-f]{6}")
    assert redact_secrets("code pairing-c0ffee ok") == "code [redacted] ok"


def test_a_bad_custom_pattern_fails_at_registration(custom_patterns):
    with pytest.raises(re.error):
        register_custom_pattern(r"(unclosed")
    assert redact_secrets("(unclosed") == "(unclosed"


def test_registering_a_rule_twice_applies_it_once(custom_patterns):
    calls = []

    def mask(m):
        calls.append(m.group(0))
        return "***"

    register_custom_pattern(re.compile(r"hunter2"), mask)
    register_custom_pattern(re.compile(r"hunter2"), mask)  # an equal pattern counts as the same rule
    assert redact_secrets("pw hunter2") == "pw ***"
    assert calls == ["hunter2"]


def test_clear_custom_patterns(custom_patterns):
    register_custom_pattern(r"hunter2")
    assert redact_secrets("pw hunter2") == "pw [redacted]"
    clear_custom_patterns()
    assert redact_secrets("pw hunter2") == "pw hunter2"
    assert redact_secrets(f"jwt {JWT}") == "jwt [jwt redacted]"  # the built-in rules stay


@pytest.fixture
def root_logger():
    """Put the root logger back as it was, since setup_logging replaces its handlers."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield root
    root.handlers[:] = handlers
    root.setLevel(level)


def test_setup_logging_redacts_to_stderr(root_logger, capsys):
    setup_logging(logging.INFO)
    assert len(root_logger.handlers) == 1 and root_logger.level == logging.INFO
    assert isinstance(root_logger.handlers[0].formatter, RedactingFormatter)
    logging.getLogger("dev").info("reached %s with %s", "192.0.2.147", f"Bearer {JWT}")
    logging.getLogger("dev").debug("below the level")
    out, err = capsys.readouterr()
    assert out == ""  # stdout belongs to the MCP stdio transport
    assert err == "INFO dev: reached x.x.x.147 with Bearer [jwt redacted]\n"


def test_setup_logging_unredacted_still_hides_secrets(root_logger, capsys):
    setup_logging(logging.DEBUG, redacted=False, fmt="%(message)s")
    logging.getLogger("dev").debug("reached %s?token=%s", "192.0.2.147", "abc")
    assert capsys.readouterr().err == "reached 192.0.2.147?token=***\n"


def test_setup_logging_replaces_handlers_rather_than_stacking(root_logger, capsys):
    setup_logging(logging.INFO)
    setup_logging(logging.INFO)
    assert len(root_logger.handlers) == 1
    logging.getLogger("dev").info("once")
    assert capsys.readouterr().err == "INFO dev: once\n"


def test_formatter_datefmt():
    fmt = RedactingFormatter("%(asctime)s %(message)s", datefmt="%Y")
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "at %s", ("192.0.2.2",), None)
    out = fmt.format(record)
    assert out.endswith(" at x.x.x.2") and len(out.split()[0]) == 4


def test_secrets_are_always_redacted():
    line = f"cf-access-jwt-assertion: {JWT} Authorization: Bearer abcdef0123456789 mqtt://user:hunter2@10.0.0.2"
    assert redact_secrets(line) == (
        "cf-access-jwt-assertion: [jwt redacted] Authorization: Bearer [redacted] mqtt://user:***@10.0.0.2"
    )
    pem = "key:\n-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----\nok"
    assert redact_secrets(pem) == "key:\n[pem redacted]\nok"


def test_formatter_without_address_redaction_still_hides_secrets():
    record = logging.LogRecord("x", logging.WARNING, __file__, 1, "Denied %s from %s", (JWT, "192.0.2.9"), None)
    assert RedactingFormatter("%(message)s", addresses=False).format(record) == "Denied [jwt redacted] from 192.0.2.9"
    assert RedactingFormatter("%(message)s").format(record) == "Denied [jwt redacted] from x.x.x.9"


def test_formatter_caps_a_runaway_message_before_redacting():
    line = "a" * 100_000 + f" {JWT} at 192.0.2.147"
    record = logging.LogRecord("x", logging.WARNING, __file__, 1, "%s", (line,), None)
    out = RedactingFormatter("%(message)s").format(record)
    assert len(out) < logsafe.MAX_LOG_CHARS + 100
    # The kept part is one unbroken run, the start of a token: it is dropped, and the count says so.
    assert out == f"...[truncated {len(line)} chars]"


def test_formatter_cap_leaves_normal_lines_alone_and_redacts_the_kept_part():
    # A secret wholly inside the kept part is still redacted; the cap is applied first.
    head = "a" * (logsafe.MAX_LOG_CHARS - len(JWT) - 2)
    line = f"{head} {JWT} {'b' * 500}"
    out = RedactingFormatter("%(message)s").format(logging.LogRecord("x", 30, __file__, 1, line, (), None))
    assert JWT not in out and "[jwt redacted]" in out and "truncated" in out
    short = logging.LogRecord("x", 30, __file__, 1, "ok %s", ("192.0.2.1",), None)
    assert RedactingFormatter("%(message)s").format(short) == "ok x.x.x.1"


def _format_capped(line: str) -> str:
    record = logging.LogRecord("x", logging.WARNING, __file__, 1, "%s", (line,), None)
    return RedactingFormatter("%(message)s").format(record)


def test_a_pem_key_cut_before_its_end_line_is_redacted():
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"
    line = "a" * 100 + "-----BEGIN PRIVATE KEY-----\n" + body * 400 + "\n-----END PRIVATE KEY-----\n" + "tail" * 100
    cut = 100 + len("-----BEGIN PRIVATE KEY-----\n") + 200  # inside the key body
    assert cut < logsafe.MAX_LOG_CHARS
    out = logsafe._redact_cuts(logsafe._cap(line, cut))
    assert body not in out and "BEGIN" not in out
    assert out == "a" * 100 + "[pem redacted]...[truncated " + str(len(line) - cut) + " chars]"


def test_the_formatters_own_cut_redacts_an_unfinished_pem():
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"
    line = "key: -----BEGIN PRIVATE KEY-----\n" + body * 400 + "\n-----END PRIVATE KEY-----"
    out = _format_capped(line)
    assert body not in out and out.startswith("key: [pem redacted]...[truncated ")


def test_a_complete_pem_before_the_cut_and_one_cut_short_both_go():
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"
    key = f"-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----"
    out = _format_capped(f"{key} {'x' * 8000} -----BEGIN PRIVATE KEY-----\n{body * 40}")
    assert body not in out and out.count("[pem redacted]") == 2


@pytest.mark.parametrize(
    "unfinished",
    [
        '{"password": "hunter2hunter2',  # JSON value, closing quote cut
        "{'api_key': 'abcdef0123456789",
        "mqtt://user:hunter2hunter2",  # URL password, "@" cut
        "?access_token=abcdef0123456789",  # needs nothing after the value
        "Authorization: Basic dXNlcjpwYXNzd29yZA",
        "MQTT_PASSWORD=hunter2hunter2",
        "cf-access-client-secret: 0123456789abcdef",
        "CF_Authorization=abcdef0123456789",
    ],
)
def test_a_value_cut_part_way_is_still_redacted(unfinished):
    out = _format_capped("x" * (logsafe.MAX_LOG_CHARS - len(unfinished) - 1) + "\n" + unfinished + " more text after")
    assert "hunter2" not in out and "abcdef0123" not in out and "dXNlcjpw" not in out and "0123456789abcdef" not in out


def test_a_value_cut_by_a_caller_is_redacted_mid_line():
    # remote.py cuts a client's path and writes the marker; the line goes on after it.
    marker = "...[truncated 900 chars]"
    for unfinished in [
        '{"password": "hunter2hunter2',
        "mqtt://user:hunter2hunter2",
        "-----BEGIN PRIVATE KEY-----\nMIIEvQ",
    ]:
        out = _format_capped(f"Denied POST /{unfinished}{marker} from 192.0.2.9: invalid")
        assert "hunter2" not in out and "MIIEvQ" not in out
        assert out.endswith(f"{marker} from x.x.x.9: invalid")


# Values a rule hides only whole, with the rule that hides them: (value, kind, pattern, replacement).
_WHOLE_VALUES = [
    # Built at run time: a sibling's privacy scan flags a SteamID-shaped literal in its source.
    pytest.param("7656119" + "0000000042", "custom", r"\b7656119\d{10}\b", "[steamid]", id="custom-steamid"),
    pytest.param("correct-horse-battery", "custom", r"correct-horse-battery", "***", id="custom-exact-password"),
    pytest.param("192.0.2.123", None, None, None, id="ipv4"),
    pytest.param("2001:db8::1234", None, None, None, id="ipv6"),
    pytest.param("00:00:5e:00:53:af", None, None, None, id="mac"),
    pytest.param("user@example.com", None, None, None, id="email"),
    pytest.param(JWT, None, None, None, id="jwt"),
    pytest.param("abcdef/ghijklmnop=", None, None, None, id="bearer-token-with-slash"),
    pytest.param(
        "123e4567-e89b-12d3-a456-426614174000",
        "identifier",
        r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b",
        "[uuid]",
        id="identifier-uuid",
    ),
]


def _before_marker(out: str) -> str:
    assert "...[truncated " in out
    return out.split("...[truncated ", 1)[0]


@pytest.mark.parametrize(("value", "kind", "pattern", "replacement"), _WHOLE_VALUES)
def test_no_part_of_a_value_survives_in_front_of_a_cut(value, kind, pattern, replacement, custom_patterns):
    if kind == "custom":
        register_custom_pattern(pattern, replacement)
    elif kind == "identifier":
        register_identifier_pattern(pattern, replacement)
    lead = "Bearer " if value.startswith("abcdef/") else ""
    whole = _format_capped(f"see {lead}{value} ok")
    assert value not in whole  # the rule does hide it whole
    for split in range(1, len(value)):
        kept = value[:split]
        prefixes = tuple(value[:n] for n in range(1, split + 1))
        # The formatter's own cap, landing inside the value.
        filler = "x" * (logsafe.MAX_LOG_CHARS - len(lead) - split - 1)
        out = _before_marker(_format_capped(f"{filler} {lead}{value} more text after"))
        assert not out.endswith(prefixes), (split, out[-40:])
        # A caller's cut (remote.py's _clip), with the line going on after the marker.
        out = _format_capped(f"Denied POST /{lead}{kept}...[truncated 900 chars] from 192.0.2.9: invalid")
        assert not _before_marker(out).endswith(prefixes), (split, out)
        assert out.endswith(" chars] from x.x.x.9: invalid")


def test_the_cut_count_includes_what_was_dropped():
    out = _format_capped("word " + "a" * 9000)
    assert out == "word ...[truncated 9000 chars]"
    marker = "...[truncated 10 chars]"
    assert logsafe._redact_cuts(f"GET /x/192.0.2.{marker} ok") == "GET /x/...[truncated 18 chars] ok"
    # Nothing is dropped when the cut is already at a delimiter, or right after a redacted value.
    assert logsafe._redact_cuts(f"GET /x/{marker} ok") == f"GET /x/{marker} ok"
    assert logsafe._redact_cuts(f'{{"password": "abc{marker}') == f'{{"password": "***{marker}'


@pytest.mark.parametrize("digits", [11, 4300, 4301, 8000])
def test_a_forged_cut_marker_with_a_huge_count_does_not_stop_redaction(digits):
    # int() refuses more than 4300 digits. Were the formatter to raise, logging would print the raw record.
    forged = f"...[truncated {'9' * digits} chars]"
    out = _format_capped(f"title {forged} from http://192.0.2.147/x?token=hunter2hunter2")
    assert out == f"title {forged} from http://x.x.x.147/x?token=***"


def test_a_real_cut_after_a_forged_marker_is_still_recognised():
    forged = f"...[truncated {'9' * 4301} chars]"
    assert _format_capped(f"title {forged} {'a' * 9000}") == f"title {forged} ...[truncated 9000 chars]"


def test_text_without_a_cut_marker_is_unchanged_by_the_cut_rules():
    assert logsafe._redact_cuts("-----BEGIN PRIVATE KEY-----\nabc") == "-----BEGIN PRIVATE KEY-----\nabc"
    assert logsafe._redact_cuts('{"password": "abc') == '{"password": "abc'
    assert logsafe._redact_cuts("from 192.0.2.1") == "from 192.0.2.1"


def test_cut_handling_is_linear():
    start = time.perf_counter()
    _format_capped("-----BEGIN A-----" * 2000 + '"password": "' * 2000 + "a://a:" * 2000)
    # Many markers, each after a long run with no delimiter: the partial token is found once each.
    logsafe._redact_cuts(("a" * 5000 + "...[truncated 1 chars]") * 20)
    logsafe._redact_cuts("bearer " * 2000 + "...[truncated 1 chars]")
    assert time.perf_counter() - start < 2


def test_tracebacks_are_redacted_too():
    try:
        raise ConnectionError(f"connect to 192.0.2.147 failed, token {JWT}")
    except ConnectionError:
        import sys

        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "boom", (), sys.exc_info())
    out = RedactingFormatter("%(message)s").format(record)
    assert "192.0.2.147" not in out and JWT not in out and "x.x.x.147" in out


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (f"x-{JWT} ok", "x-[jwt redacted] ok"),  # right after a "-", inside a longer base64url run
        (f"eyJ-{JWT} ok", "[jwt redacted] ok"),  # the run's first "eyJ" starts it
        (f"eyJ-eyJ-eyJ {JWT}", "eyJ-eyJ-eyJ [jwt redacted]"),  # a run that isn't one, then one that is
        ("cfg_mqtt://user:hunter2@192.0.2.2", "cfg_mqtt://user:***@192.0.2.2"),  # the scheme is the whole word
        ("git+ssh://user:hunter2@192.0.2.2/r", "git+ssh://user:***@192.0.2.2/r"),
    ],
)
def test_secrets_inside_longer_runs(line, expected):
    assert redact_secrets(line) == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("mqtt://:hunter2@192.0.2.5:1883", "mqtt://:***@192.0.2.5:1883"),  # no user name
        ("mqtt://:hun/ter2@192.0.2.5:1883", "mqtt://:***@192.0.2.5:1883"),
        # An unescaped "/", "?" or "#" in the password, also right after digits that could be a port.
        ("mqtt://user:hun/ter2@broker:1883", "mqtt://user:***@broker:1883"),
        ("mqtt://user:hun?ter2@broker", "mqtt://user:***@broker"),
        ("mqtt://user:hun#ter2@broker", "mqtt://user:***@broker"),
        ("mqtt://user://hunter2@broker", "mqtt://user:***@broker"),
        ("mqtt://user:12/hunter2@broker.example.com", "mqtt://user:***@broker.example.com"),
        ("mqtt://user:12/hunter2!@broker.example.com", "mqtt://user:***@broker.example.com"),
        ("https://admin:2024#Summer!pw@nas.example.com/api", "https://admin:***@nas.example.com/api"),
        ("mqtt://user:12?x=nter2@host", "mqtt://user:***@host"),
        ("mqtt://user:12?x=ab@192.0.2.5", "mqtt://user:***@192.0.2.5"),
        # An unescaped "@": the password runs to the last one.
        ("mqtt://user:p@ss@192.0.2.5", "mqtt://user:***@192.0.2.5"),
        ("mqtt://user:p@ss.test/hunter2@host", "mqtt://user:***@host"),
        ("mqtt://user:p@ss&w=hunter2@host", "mqtt://user:***@host"),
        ("mqtt://user:p@ss,w=hunter2@192.0.2.5", "mqtt://user:***@192.0.2.5"),
        ("mqtt://user:P@ss.Test#1@broker:1883", "mqtt://user:***@broker:1883"),
        # ... and one in the user name.
        ("smtp://user@example.com:hunter2@smtp.example.com", "smtp://user@example.com:***@smtp.example.com"),
        # The URL ends at whitespace or a quote, and what follows it is kept.
        ("open 'mqtt://user:a/b@broker' for user@example.com", "open 'mqtt://user:***@broker' for user@example.com"),
        ('{"url":"http://nas:8123/","by":"user@example.com"}', '{"url":"http://nas:8123/","by":"user@example.com"}'),
        # A quote inside a password without "/", "?" or "#" is still part of it.
        ("tcp://192.0.2.5:1883/,backup=mqtt://user:pa'!ss@host", "tcp://192.0.2.5:1883/,backup=mqtt://user:***@host"),
        # Nothing to hide.
        ("mqtt://user:@broker", "mqtt://user:@broker"),
        ("http://nas.example.com:8123/media?sort=name#top", "http://nas.example.com:8123/media?sort=name#top"),
        ("https://git.example.com/org/repo@main", "https://git.example.com/org/repo@main"),
        ("ssh://git@git.example.com:22", "ssh://git@git.example.com:22"),
        # A ":" after the host's "/" or "?" doesn't make what precedes it a user name.
        ("http://nas/go?to=https://user@example.com/x", "http://nas/go?to=https://user@example.com/x"),
        ("http://nas/log?at=12:30:00&by=user@example.com", "http://nas/log?at=12:30:00&by=user@example.com"),
        ("docker://example.com/org/img:1.2@sha256:abcd", "docker://example.com/org/img:1.2@sha256:abcd"),
        ("http://nas/setup?broker=mqtt://user:hunter2@host", "http://nas/setup?broker=mqtt://user:***@host"),
        ("https://example.com/x,mqtt://user:hunter2@host", "https://example.com/x,mqtt://user:***@host"),
        # An IP address and a port: a host, not a user name and the start of a password.
        ("http://192.0.2.5:8123/media/song@home.test", "http://192.0.2.5:8123/media/song@home.test"),
        ("http://[2001:db8::5]:8123/media/song@home.test", "http://[2001:db8::5]:8123/media/song@home.test"),
        ("http://192.0.2.5:80/?to=mqtt://user:a/b@host", "http://192.0.2.5:80/?to=mqtt://user:***@host"),
    ],
)
def test_url_passwords_with_unescaped_characters(line, expected):
    assert redact_secrets(line) == expected
    assert redact_secrets(expected) == expected
    assert redact(redact(line)) == redact(line)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        # Each could as well be a user name and a password, so what may be the password is hidden.
        ("https://git.example.com:8443/org/repo@main", "https://git.example.com:***@main"),
        ("mqtt://broker:1883/home/user@example.com", "mqtt://broker:***@example.com"),
        ("http://admin:hunter2@nas:8123/users/user@example.com", "http://admin:***@example.com"),
        ("tcp://broker:1883,backup=mqtt://user:pa'!ss@host", "tcp://broker:***@host"),
    ],
)
def test_a_url_that_may_hold_a_password_is_hidden_to_its_last_at_sign(line, expected):
    assert redact_secrets(line) == expected


def test_the_url_rule_leaves_no_part_of_another_secret_with_an_at_sign(custom_patterns):
    register_custom_pattern(r"(serial=)\S+", r"\1***")
    assert redact_secrets("http://nas:8123/x?token=abc@def") == "http://nas:8123/x?token=***"
    assert redact_secrets("mqtt://broker:1883/x;MQTT_PASSWORD=p@ss'!x") == "mqtt://broker:1883/x;MQTT_PASSWORD=***"
    assert redact_secrets("mqtt://broker:1883/x;serial=abc@def") == "mqtt://broker:1883/x;serial=***"
    for url in ("tcp://:1883", "tcp://broker:1883"):  # compact JSON: no whitespace ends the URL
        assert redact_secrets(f'{{"url":"{url}","password":"ab@cd"}}') == f'{{"url":"{url}","password":"***"}}'
        assert redact_secrets(f"ADDR={url};MQTT_PASSWORD=ab@cd") == f"ADDR={url};MQTT_PASSWORD=***"


@pytest.mark.parametrize(
    ("unfinished", "kept"),
    [
        ("mqtt://user:h@un/te", "mqtt://user:***"),
        ("mqtt://user:12/hun/te", "mqtt://user:***"),
        ("mqtt://user@example.com:hun/te", "mqtt://user@example.com:***"),
        ("https://example.com/a?time=12:30:00&page=lib/so", "https://example.com/a?time=12:30:00&page=lib/"),
        ("mqtt://:hunte", "mqtt://:***"),
        ("mqtt://user:hun'te", "mqtt://user:***"),
        ("http://192.0.2.5:8123/media/so", "http://192.0.2.5:8123/media/"),  # an IP address and a port
    ],
)
def test_a_url_password_cut_part_way_leaves_nothing(unfinished, kept):
    out = logsafe._redact_cuts(f"see {unfinished}...[truncated 9 chars] ok")
    assert re.sub(r"\d+ chars", "N chars", out) == f"see {kept}...[truncated N chars] ok"


@pytest.mark.parametrize("unit", ["a://a:", "a://a/", "a://b/a:", "a://192.0.2.5:1/", "a://[a:", "a:"])
@pytest.mark.parametrize("end", ["", "@", "@ ", "...[truncated 1 chars]"])
def test_the_url_password_rule_is_linear(unit, end):
    line = unit * (60_000 // len(unit)) + end
    start = time.perf_counter()
    redact_secrets(logsafe._redact_cuts(line))
    assert time.perf_counter() - start < 1.0


def test_pem_blocks_end_at_the_next_end_line():
    cert = "-----BEGIN CERTIFICATE-----\nMIIBCgKCAQEA\n-----END CERTIFICATE-----"
    assert redact_secrets(f"chain:\n{cert}\n{cert}\nok") == "chain:\n[pem redacted]\n[pem redacted]\nok"
    # A BEGIN line with no END line after it is left alone.
    assert redact_secrets(f"{cert} -----BEGIN X-----tail") == "[pem redacted] -----BEGIN X-----tail"


@pytest.mark.parametrize(
    "line",
    [
        "a" * 50_000,  # every position of a run of letters could start a URL scheme
        "a" * 25_000 + "://" + "b" * 25_000,  # ... and each would read the whole host
        "eyJ-" * 12_500,  # every "eyJ" could start a JWT that runs to the end of the run
        "-----BEGIN A" * 4_000,  # every BEGIN line could look for an END line to the end of the text
    ],
)
def test_redaction_is_linear_in_the_line_length(line, custom_patterns):
    # A client decides how long some logged lines are (a request path, a JWT's kid), and the
    # formatter runs in the event loop, so no rule may do work in the square of a line's length.
    start = time.perf_counter()
    assert redact(line) == line
    assert time.perf_counter() - start < 1.0


def _fill(head: str, unit: str) -> str:
    """``head`` and then ``unit`` repeated, MAX_LOG_CHARS long: the most of a line any rule sees."""
    return (head + unit * logsafe.MAX_LOG_CHARS)[: logsafe.MAX_LOG_CHARS]


@pytest.mark.parametrize(
    "line",
    [
        # _AUTHORIZATION: the whitespace between the separator and the scheme
        pytest.param(_fill("authorization:", " "), id="authorization-colon-spaces"),
        pytest.param(_fill("authorization=", "\n"), id="authorization-equals-newlines"),
        pytest.param(_fill("Proxy-Authorization:", "\t"), id="proxy-authorization-tabs"),
        pytest.param(_fill('Authorization: "', " "), id="authorization-quote-spaces"),
        pytest.param(_fill("'authorization': ", "\n "), id="authorization-dict-key"),
        # _HEADER_SECRET: every line start, and the whitespace after a name
        pytest.param(_fill("", "\n"), id="header-newlines"),
        pytest.param(_fill("", "\n \n"), id="header-newline-space-mix"),
        pytest.param(_fill("", "\r\n"), id="header-crlf"),
        pytest.param(_fill("token:", "\n"), id="header-name-then-newlines"),
        pytest.param(_fill("token", " \n"), id="header-name-then-blank-lines"),
        # Fixed earlier (_redact_pem, _redact_jwts); here so they stay fixed at the cap.
        pytest.param(_fill("", "-----BEGIN A"), id="pem-begin-lines"),
        pytest.param(_fill("", "eyJ-"), id="jwt-starts"),
    ],
)
@pytest.mark.parametrize("rules", [redact, redact_secrets])
def test_each_rule_is_linear_at_the_line_cap(line, rules):
    # The formatter cuts a line to MAX_LOG_CHARS and then redacts it in the event loop, so a line of
    # that length is the worst case a client can buy. A rule that backtracks over the whitespace in
    # it takes seconds there; a linear one takes a few milliseconds even on a slow runner.
    assert len(line) == logsafe.MAX_LOG_CHARS
    start = time.perf_counter()
    assert rules(line) == line
    assert time.perf_counter() - start < 0.5


@pytest.mark.parametrize(
    "line, expected",
    [
        ("  x-api-key: S3CRET", "  x-api-key: ***"),  # indented
        ("\tpassword:\tS3CRET", "\tpassword:\t***"),
        ("token : S3CRET", "token : ***"),  # space before the colon
        # A header dump: one value each. The value runs to the "\n", so a CRLF dump loses its "\r"s.
        (
            "Host: h\r\nCF-Access-Client-Secret: S3CRET\r\nX-Api-Key: S3CRET\r\n",
            "Host: h\r\nCF-Access-Client-Secret: ***\nX-Api-Key: ***\n",
        ),
        ("\n\n  token: S3CRET\nnext", "\n\n  token: ***\nnext"),  # after blank lines
        ("token:\nnext line", "token:\nnext line"),  # a name with no value: the next line is its own
        ('Authorization: "Basic S3CRET"', 'Authorization: "Basic [redacted]"'),
        ("authorization =  basic S3CRET", "authorization =  basic [redacted]"),
        ("Authorization:\tBearer S3CRETS3CRET", "Authorization:\tBearer [redacted]"),
    ],
)
def test_header_and_authorization_shapes(line, expected):
    assert redact_secrets(line) == expected
    assert redact(line) == expected


def test_mask_ip():
    # IPv4 LAN addresses
    assert mask_ip("192.0.2.60") == "x.x.x.60"
    assert mask_ip("192.0.2.20") == "x.x.x.20"
    assert mask_ip("10.0.0.1") == "x.x.x.1"
    assert mask_ip("172.16.0.5") == "x.x.x.5"

    # IPv6 addresses
    assert mask_ip("2001:db8::1") == "x:x::1"
    assert mask_ip("2001:0db8:85a3:0000:0000:8a2e:0370:7334") == "x:x::7334"
    assert mask_ip("fe80::1") == "x:x::1"
    assert mask_ip("fe80::1%eth0") == "x:x::1%eth0"
    # Dotted IPv6 forms embed a whole IPv4 address after the last ":"; it must not come through whole
    assert mask_ip("::ffff:192.0.2.5") == "x:x::x.x.x.5"
    assert mask_ip("64:ff9b::192.0.2.5") == "x:x::x.x.x.5"

    # Loopback and unspecified preserved
    assert mask_ip("127.0.0.1") == "127.0.0.1"
    assert mask_ip("127.0.0.2") == "127.0.0.2"
    assert mask_ip("0.0.0.0") == "0.0.0.0"
    assert mask_ip("::1") == "::1"
    assert mask_ip("::") == "::"

    # Hostnames & non-IPs preserved
    assert mask_ip("localhost") == "localhost"
    assert mask_ip("myhub.local") == "myhub.local"
    assert mask_ip("harmony-hub") == "harmony-hub"
    assert mask_ip("") == ""
    assert mask_ip("x.x.x.60") == "x.x.x.60"  # already masked


def test_mask_host_port():
    assert mask_host_port("192.0.2.100:1883") == "x.x.x.100:1883"
    assert mask_host_port("192.0.2.20:5222") == "x.x.x.20:5222"
    assert mask_host_port("127.0.0.1:8000") == "127.0.0.1:8000"
    assert mask_host_port("localhost:1883") == "localhost:1883"
    assert mask_host_port("[2001:db8::1]:1883") == "[x:x::1]:1883"
    assert mask_host_port("[::1]:8000") == "[::1]:8000"
    assert mask_host_port("192.0.2.100") == "x.x.x.100"
    assert mask_host_port("") == ""


def test_mask_url():
    assert mask_url("http://192.0.2.50:8480/") == "http://x.x.x.50:8480/"
    url_with_query = "http://192.0.2.50:8480/api/v1?device=tv#section"
    assert mask_url(url_with_query) == "http://x.x.x.50:8480/api/v1?device=tv#section"
    assert mask_url("http://user:pass@192.0.2.50:8480/") == "http://user:pass@x.x.x.50:8480/"
    assert mask_url("http://[2001:db8::1]:8480/") == "http://[x:x::1]:8480/"
    assert mask_url("http://localhost:8480/") == "http://localhost:8480/"
    assert mask_url("http://127.0.0.1:8000/healthz") == "http://127.0.0.1:8000/healthz"
    assert mask_url("mqtt://192.0.2.200:1883") == "mqtt://x.x.x.200:1883"
    assert mask_url("") == ""
    assert mask_url("not-a-url") == "not-a-url"
    # A helper for log paths must never raise: urlsplit().port does for these, so the port text is
    # kept as written and only the host is masked.
    assert mask_url("http://192.0.2.5:abc/") == "http://x.x.x.5:abc/"
    assert mask_url("http://192.0.2.5:70000/x") == "http://x.x.x.5:70000/x"
    assert mask_url("http://[::ffff:192.0.2.5]:80/") == "http://[x:x::x.x.x.5]:80/"


# hypothesis is optional for the siblings (it isn't in their dev dependencies): without it only
# this test is skipped, never the module.
try:
    import hypothesis
    import hypothesis.strategies as st
except ImportError:  # pragma: no cover
    hypothesis = None  # type: ignore[assignment]

if hypothesis is not None:

    @hypothesis.settings(max_examples=300, deadline=None, suppress_health_check=list(hypothesis.HealthCheck))
    @hypothesis.given(st.ip_addresses(v=6))
    def test_mask_ip_hides_every_ipv6_but_the_last_group(ip):
        hypothesis.assume(not (ip.is_loopback or ip.is_unspecified))
        masked = mask_ip(str(ip))
        assert masked.startswith("x:x::")
        if ip.ipv4_mapped is not None:  # the "::ffff:a.b.c.d" form
            assert str(ip.ipv4_mapped) not in masked

    @hypothesis.settings(max_examples=300, deadline=None, suppress_health_check=list(hypothesis.HealthCheck))
    @hypothesis.given(st.text(alphabet=st.sampled_from("abc:/[]@?#.0123456789%"), max_size=30))
    def test_mask_url_never_raises(tail):
        mask_url("http://" + tail)
