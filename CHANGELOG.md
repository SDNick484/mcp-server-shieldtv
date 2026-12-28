# Changelog

## [Unreleased]

### Added

- Continuous deployment with [ha-deploy](https://github.com/SDNick484/ha-deploy)'s release mode: `deploy/app.toml` (the manifest), `deploy/release/build.sh` (an unprivileged build of one release), and a CI `release` job (`deploy/release/rehearse.sh`) that runs a real adopt, deploy, and rollback in an Alpine container. `python -m shieldtv_mcp` now runs the command line.
- CI `audit` job: pip-audit scans the runtime dependencies for known vulnerabilities on every push, PR, and weekly run.
- `deploy/docker/`: the container now runs as a non-root user with the pairing files in a `/data` volume and `serve --http` as the default command, plus `.dockerignore` and a CI `docker` job that builds it and checks it serves (`smoke-test.sh`).
- `GET /shieldtv/mcp/healthz`, the health check under the MCP path (the only one a tunnel routing `/shieldtv/mcp` reaches), and both health routes report the installed `commit` and `repo` from `/opt/mcp-server-shieldtv/COMMIT`, which `deploy/alpine/install.sh` now writes (pinning the default source to `main`'s current commit first). `remote.py` and the new `deploy/alpine/commit.sh` synced from mcp-server-shared a48209b; the install needs `git`.
- Every tool now has an authorization tier (`read`, `power-off`, `everyday` or `costly`), from the shared `@tier` in `remote.py` (synced to mcp-server-shared f4719e3). `shield_set_power` is `power-off` for `off` and `everyday` for `on`. `shield_reboot` is `costly`: it asks the person to confirm in a prompt the model can't answer, and refuses where the app can't show the prompt (today, everything but the Claude Code CLI). It runs once per yes.
- `MCP_ALLOWED_SERVICE_TOKENS` (comma-separated Access service-token client IDs) and `MCP_AUTOMATION_TIERS` (what those callers may use; default `read,power-off`, never `costly`).

### Security

- ADB logins no longer run the archived `rsa` package: they are signed with `cryptography` (already a dependency through `pyjwt[crypto]`). `rsa` and `pyasn1` stay installed as `adb-shell`'s own requirements, but this server no longer imports them. Existing keys load unchanged.
- The Shield is now recognized by its certificate's fingerprint, saved by `pair` as `cert_sha256`, instead of by the MAC address in it. A new address is adopted only when the device there shows the same certificate, and each ADB connection first checks that the device at the address is the paired Shield. A pairing from an older version gets its fingerprint at the next successful connect (or from `adb-setup`); until then the ADB tools refuse. `doctor` checks it too.
- Raised the dependency floors past known advisories: `zeroconf>=0.149.16` (five mDNS parser and cache advisories, fixed by 0.149.16), `pyjwt[crypto]>=2.15.0` (GHSA-42vr-xj54-vc7v, a `RecursionError` in the Cloudflare Access key lookup), and `androidtvremote2>=0.3.3` (connect and reconnect cleanup fixes).

### Changed

- The minimum `mcp` is now 2.4 (was 2.3), the release the tests run on, so an upgrade of an existing install moves to it.
- The Alpine service starts the server with `python -m shieldtv_mcp` from the venv beside `run.sh`, and uses `/opt/mcp-server-shieldtv/current` when it exists (release mode). A plain `install.sh` install behaves as before.
- **Behavior change:** a Cloudflare Access service token now gets 403 unless its client ID is in `MCP_ALLOWED_SERVICE_TOKENS`, and an admitted token gets only the tiers in `MCP_AUTOMATION_TIERS` (default `read,power-off`). People's logins are unaffected, except that `shield_reboot` now asks first.

- `shield_send_key` caps `VOLUME_UP` at 20 presses in any 5 minutes, counted across calls. The key reaches the TV or receiver over HDMI-CEC, which can't report the level, so the receiver's and TV's own `max_volume` never saw these presses. Over the limit, the call is refused whole and points to the receiver's or TV's own volume tool. Volume down and mute are never limited. `"volume_up_limit"` in `config.json` or `SHIELDTV_VOLUME_UP_LIMIT` lowers the cap (1-20). Uses the shared `WindowLimit` (shared `ratelimit.py` synced).

- ADB logins are signed with `adb-shell`'s `CryptographySigner` instead of `PythonRSASigner` (the same signature for the same key, proven by a parity test). An ADB key that can't be loaded (missing, truncated, not PEM, encrypted, or not RSA) now gives an error that says to delete both key files and re-run `adb-setup`, instead of an unhandled exception. New `tests/test_adb_loopback.py` runs the real `adb-shell` TCP transport against a small fake ADB daemon on loopback, on every Python in the CI matrix.

### Fixed

- `pair` says it lost the Shield, instead of crashing, when the Shield goes away while the code is being typed on Python 3.14.11.
- The docs use the tools' real names (`shield_get_status`, `shield_reboot`, ...). The documented `call` commands failed with
  "Unknown tool", and the README tool table listed names that do not exist. A test now checks both.
- Error messages, warnings, and resource titles name the tools in full (`shield_set_power`, not `set_power`), so the model is
  pointed at a tool that exists.

## [0.1.0]

First release on PyPI.

### Added

- MCP server for the NVIDIA Shield TV over the Android TV Remote protocol v2 (`androidtvremote2`): status, now playing, allow-listed keys and apps, power, and the Bluetooth remotes' state.
- Optional ADB tools (a fixed set of read-only commands, plus reboot), never a shell.
- CLI: `serve` (stdio, or `--http` behind Cloudflare Access), `pair`, `discover`, `adb-setup`, `doctor`, `call` and `simulate` (a simulated Shield on the wire, no hardware needed).
- `deploy/alpine/`: OpenRC service and install script.
