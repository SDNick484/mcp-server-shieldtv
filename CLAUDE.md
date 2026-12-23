# CLAUDE.md

## What this is

`mcp-server-shieldtv`: an MCP server that controls an NVIDIA Shield TV over the Android TV
Remote protocol v2 (via the `androidtvremote2` library). Sibling project to
`mcp-server-onkyo`.

**This is a learning project.** The owner wants to understand how MCP servers are built, so
explain the reasoning behind non-obvious changes instead of only making them.

## Layout

- `src/shieldtv_mcp/config.py`: settings, file locations, and the key and app allow-lists;
  loading never raises (problems go to `Settings.problems`)
- `src/shieldtv_mcp/client.py`: `ShieldClient`, the long-lived connection plus pushed-state
  cache, and its watchdog (re-pair pickup, rediscovery by MAC)
- `src/shieldtv_mcp/server.py`: MCP tools (`MCPServer` from `mcp` 2.x), `ActionResult`, then
  resources (`shieldtv://...`) and prompts
- `src/shieldtv_mcp/adb.py`: optional ADB: constant `COMMANDS`, their parsers, and the reboot flow
- `src/shieldtv_mcp/assumptions.py`: every protocol detail relied on (S-* ids), with whether a
  real Shield confirmed it. Cite ids in code (`ASSUMPTION S-...`); `tests/test_assumptions.py`
  keeps code, README and HARDWARE_VALIDATION.md in step with it
- `src/shieldtv_mcp/cli.py`: `serve` (default), `pair`, `discover`, `adb-setup`, `doctor`
  (`doctor.py`), `simulate`, `call`
- **Shared with the siblings; the source of truth is mcp-server-shared.** `src/shieldtv_mcp/remote.py`
  (Streamable HTTP behind Cloudflare Access), `logsafe.py` (log redaction), `tasks.py`, `ratelimit.py`,
  `feedback.py` (carried unregistered: no tool uses it), `scripts/sync_shared.py`, and `tests/test_remote.py`, `test_logsafe.py`, `test_tasks.py`,
  `test_ratelimit.py`, `test_feedback.py` (rendered with this package's name); mcp-server-shared's `shared.toml` is the
  full list. Don't edit them here: change them in mcp-server-shared, then run
  `python scripts/sync_shared.py --update` here and commit the files together with `shared.lock`.
  CI's `shared-drift` job fails on any difference from the locked commit
- `src/shieldtv_mcp/discovery.py`: mDNS lookup for `_androidtvremote2._tcp`
- `src/shieldtv_mcp/sim/fake_shield.py`: a simulated Shield on the wire (TLS, pairing and the
  remote session), with `Faults`; the real library runs against it
- `deploy/alpine/`: OpenRC service, install script, and the container smoke test CI runs
- `deploy/app.toml`, `deploy/release/`: continuous deployment through ha-deploy's release mode (its
  `docs/contract.md` is the format). `build.sh` builds one release unprivileged into `$HADEPLOY_OUT`
  (a `--copies` venv and `run.sh`); `rehearse.sh` (the CI `release` job) runs a real adopt, deploy, and
  rollback. The init script uses `/opt/mcp-server-shieldtv/current` when it exists. A release is built in
  one place and run from another, so nothing may start the server through `venv/bin/mcp-server-shieldtv`:
  use `python -m shieldtv_mcp`. The pairing directory is a `data_dirs` entry: ha-deploy snapshots and
  restores it around every deploy.
- `docs/ADB_TOOLS.md`: review of the ADB tools and proposed read-only ones (design only)
- `tests/`: `conftest.py` (`FakeRemote`, which mirrors the library's real data shapes, and the
  simulated-Shield fixtures `home`, `shield`, `paired`), `test_wire` (library vs simulator),
  `test_client`, `test_tools`, `test_resources`, `test_adb` (parsers fed real dumpsys output,
  `FakeDevice`, the signer), `test_adb_loopback` (the real `adb-shell` TCP transport against
  `fake_adbd.py`, a minimal ADB daemon on 127.0.0.1; runs on every CI Python and is never skipped),
  `test_tooling`, `test_http_tools`, `test_stdio`. Async tests use anyio's plugin, not pytest-asyncio.
- ADB logins are signed with `cryptography` (`adb-shell`'s `CryptographySigner`), not its
  `PythonRSASigner`, which runs on the archived `rsa` package. Keep it that way: only
  `test_adb.py`'s parity test imports the old signer.

## Rules for changes

- **Never expose `adb shell`, arbitrary key codes, or any escape hatch to a shell.** Keys
  and apps are allow-lists; widen them deliberately and update README and tests together.
  ADB is touched only in `adb.py`, and only with the constants in `COMMANDS` (`run_command`
  refuses anything else); no tool argument may ever reach a shell command
  (`test_adb_tools_take_no_arguments` guards this). `shield_reboot` is the one tool with
  `destructive_hint=True`.
- Raise `ShieldError` (a `ToolError`) for anything the model or user can act on. Other
  exceptions reach the model only as "Error executing tool".
- Log to **stderr only**. stdout is the MCP stdio transport.
- Credentials (`cert.pem`, `key.pem`, `adbkey`, `adbkey.pub`) stay `0600`, are never logged,
  and are never committed.
- `send_key_command` and `send_launch_app_command` in `androidtvremote2` are synchronous;
  `async_*` methods are the awaitable ones. `volume_info` and `device_info` are dicts
  (TypedDicts), not objects. Key names are `RemoteKeyCode` minus `KEYCODE_`; `MUTE` is the
  microphone, `VOLUME_MUTE` the sound.
- Every tool has a `title`, explicit `ToolAnnotations`, and constrained args via
  `Literal`/`Annotated[..., Field(...)]`. `test_tools.py` enforces this.
- Actions return `ActionResult` and honor dry run (`settings.dry_run`: return before sending;
  `ShieldClient._run` asserts it as a backstop).
- **Don't invent protocol details.** Anything not seen on a Shield goes in `assumptions.py`
  (simulator-only), is cited where the code relies on it, and gets a step in
  HARDWARE_VALIDATION.md. The simulator names the source of each behavior it implements.
- **Never guess a device.** Rediscovery adopts a new address only when its certificate shows
  the MAC `pair` saved.

## Status

Everything added on the `hardware-free` branch is simulator-only until HARDWARE_VALIDATION.md
is run. Verified on a real Shield (remote service 7.00, 2026-10): pair, `shield_get_status`, keys,
`shield_launch_app`, `shield_set_power` (`SLEEP` reports `standby` at once; any key, not just
`WAKEUP`, wakes it), `adb-setup`, `shield_get_now_playing` and `shield_get_remotes`.

Hardware facts the code depends on (the library hides them):
- `market://launch?id=<pkg>` (what a bare package becomes) is rejected: the Shield sends
  `remote_error`, which the library only logs, then drops the connection. https links work.
- After a drop, sends on the old connection are silently discarded, so one bad command can
  make later ones look like they succeeded. Never trust a send as proof; `launch` checks the
  foreground app.
- A link no installed app handles is accepted; the foreground app just doesn't change.
  Custom schemes (`plex://`, `spotify:`) are accepted too; prefer them where the https link
  also matches the browser stub. Find handlers with `adb shell cmd package query-activities`
  (see README). An app's first launch after install can take over 10s, so a one-off launch
  timeout right after installing isn't proof the link is wrong.
- `dumpsys media_session`: the position is a snapshot at `updated` (ms of uptime, the same
  clock as `/proc/uptime`). The description is "title, subtitle, description"; YouTube puts
  the artist (music) or channel (YouTube TV) in subtitle. YouTube TV's position is a stream
  offset (~13h). YouTube Music plays through `com.google.android.youtube.tv`. The Shield's
  ADB prompt must be answered on the TV; `adb-setup` waits 60s.
- After a reboot, Bluetooth remotes can be HID-connected (`dumpsys bluetooth_manager`
  mInputDevices state 2) with no input device (no `dumpsys input` entry with `bus=0x0005` and
  `UniqueId` = their address), so buttons do nothing. Harmony fix: Off, then start the
  activity. `svc bluetooth disable` from ADB is silently ignored on this build. After the
  reboot command, ADB and the remote service were back in 33-38s. The Harmony hub doesn't
  reconnect on its own after a reboot (it stayed disconnected 2+ minutes, then reconnected
  and worked when a button was pressed), so `shield_reboot` doesn't wait for it, and
  mInputDevices may not list it (paired input devices come from `HID_HOST=100` in the
  Metadata section instead).
- Volume behind HDMI-CEC arrives with `max == 0`; it is reported as `None`. In standby the
  Shield reports its own volume (e.g. 1/15) instead.

## Releases

Version lives only in `src/shieldtv_mcp/__init__.py` (`pyproject.toml` reads it). Bump it and add a
CHANGELOG.md section for every release: pip treats a same-version install as already satisfied. Pushing
tag `vX.Y.Z` runs `.github/workflows/release.yml` (PyPI trusted publishing, then a GitHub release).
CONTRIBUTING.md has the steps and the one-time PyPI setup.

## Commands

```sh
pip install -e ".[dev]" && pytest && ruff check . && ruff format --check . && mypy
mcp-server-shieldtv discover | pair [--host IP] | adb-setup | doctor | (serve [--http] [--dry-run])
mcp-server-shieldtv simulate --config-dir /tmp/sim [--paired]   # then SHIELDTV_CONFIG_DIR=/tmp/sim ...
mcp-server-shieldtv call <tool> key=value                         # one tool through the MCP layer
```
