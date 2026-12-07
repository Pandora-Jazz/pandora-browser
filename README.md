# Pandora Browser

Give a native Codex CLI session a real browser on an Ubuntu 24.04 x86-64 VPS. The default is isolated Chromium for project QA. A separate, opt-in browser keeps its own sign-in and lets an operator take control through an SSH tunnel.

## Install and try it

Pandora Browser is in pre-release. Isolated QA and persistent session recovery were exercised on Ubuntu 24.04. The noVNC page timed out in one container run. A separate viewer WebSocket test verified keyboard and mouse input, handback, and persistence after restart.

Use an ordinary Linux user. Install the Chromium system libraries with the VPS package manager. The persistent mode also uses a running systemd user manager and Ubuntu's `xvfb`, `xauth`, `x11vnc`, `novnc`, `websockify`, `libx11-6` and `libxss1` packages. Install [Codex CLI](https://learn.chatgpt.com/docs/extend/mcp?surface=cli) and sign in through its normal flow.

```bash
git clone https://github.com/Pandora-Jazz/pandora-browser.git
cd pandora-browser
./install.sh
~/.local/bin/pandora-browser doctor
cd examples/fixture
python3 server.py --port 8765
```

In another terminal from `examples/fixture`, start `codex` and accept project trust if appropriate. Ask it to use the `pandora-browser` MCP to exercise the form at `http://127.0.0.1:8765`, check desktop and mobile, inspect console and requests, and capture evidence. The example contains an intentional console error and a failing synthetic request. Read [the acceptance guide](examples/fixture/README.md) for the full flow and verifiers.

On a minimal Ubuntu 24.04 install, the distribution packages used for Chromium were:

```bash
sudo apt-get install ca-certificates python3 libasound2t64 libatk1.0-0t64 \
  libatk-bridge2.0-0t64 libatspi2.0-0t64 libcairo2 libcups2t64 libdbus-1-3 \
  libdrm2 libgbm1 libglib2.0-0t64 libnspr4 libnss3 libpango-1.0-0 libx11-xcb1 \
  libxcb1 libxcomposite1 libxdamage1 libxext6 libxfixes3 libxkbcommon0 \
  libxrandr2 fonts-liberation
```

The installer uses the official Node 24.23.0 archive with a fixed SHA-256, installs npm dependencies from the lockfile and downloads the matching Chromium. A full first installation includes those downloads. A repeat installation verifies and reuses the release. `doctor` reports the installed release, executable, versions, capacity and free space. If Ubuntu AppArmor denies the Chromium user namespace, follow the [scoped AppArmor setup](docs/runtime.md#ubuntu-apparmor) before running the demo. The bundled browser requires its sandbox.

## Enable in your project

```bash
~/.local/bin/pandora-browser codex init --project /path/to/project
cd /path/to/project
codex
```

The command adds two named MCP entries to the project's `.codex/config.toml` and installs its skill in `.agents/skills/pandora-browser`. It keeps existing configuration and stops if an entry or skill of the same name differs. Review project trust in Codex. The configuration uses an absolute path to the local installation. Each collaborator can enable it for their own checkout. `./install.sh --skip-demo` installs only the runtime.

For task-scoped scripts, `run` supplies Playwright CLI on the child path and closes the session after the script finishes.

```bash
~/.local/bin/pandora-browser run --task example -- bash -c '
  playwright-cli open http://127.0.0.1:8765
  playwright-cli snapshot
  playwright-cli close
'
```

Use your project's Playwright Test dependency for deterministic E2E. See [runtime contracts](docs/runtime.md) for process ownership, capacity and installation paths.

## Dedicated browser and human handback

Start the optional session as the installing user. It reserves one of this user's two slots while running.

```bash
~/.local/bin/pandora-browser session start
~/.local/bin/pandora-browser session status
```

For a VPS with an authorized SSH login, forward only the viewer and bind the local end to loopback.

```bash
ssh -NT -L 127.0.0.1:16083:127.0.0.1:16083 your-ssh-host
```

Open the viewer at `http://127.0.0.1:16083/vnc.html?autoconnect=true&resize=scale`. To use the persistent MCP for one Codex invocation, supply a task identity that the operator can use from their terminal.

```bash
codex -c mcp_servers.pandora-browser.enabled=false \
  -c mcp_servers.pandora-browser-persistent.enabled=true \
  -c 'mcp_servers.pandora-browser-persistent.env.PANDORA_BROWSER_TASK="fixture-login"'
```

To take over, request pause and wait for the command to return before sending input to the viewer. After finishing, wait at least 15 seconds without input and explicitly return control. During the pause the agent's actions and captures are refused.

```bash
~/.local/bin/pandora-browser session pause --task fixture-login
# Complete the authorized interaction in the viewer and wait for input to settle.
~/.local/bin/pandora-browser session resume --task fixture-login --human-finished
```

Close the controller with `browser_close` or end its MCP client to release it. To stop the browser itself, use `session stop` after release and handback. If a controller died abruptly, verify `session status` and run `session recover` only after the prior owner and upstream exited. A persistent profile survives a browser stop and later start. Closing the VPS login can stop a systemd user manager without linger. Persistent operation across SSH logout is supported when the administrator enables user linger for that operator.

## Upgrades and evidence

Use `./install.sh` from the newer source tree. The stable launcher selects the activated release for new invocations. Existing browser processes keep their release. Use `./install.sh --rollback` to switch to the previous installed release, or `./install.sh --uninstall` after closing active browsers to remove the launcher and user unit. Uninstall preserves project configuration, cached releases, private profiles and evidence. Remove the two project MCP tables and the installed skill from a project when you no longer want to use them.

Evidence is private state. `pandora-browser cleanup` reaps eligible inactive evidence after seven days and preserves task directories marked `.keep`. Keep artifacts containing project or login data under the same access controls as the original application. Run the fixture acceptance with a new evidence directory to obtain shareable synthetic artifacts.

This candidate targets one trusted operator on a Linux VPS. Slots and pauses coordinate cooperating clients. All local accounts with access to the VPS loopback interfaces must be trusted. [Security and distribution status](SECURITY.md)

## License

Pandora Browser is distributed under the [MIT License](LICENSE). Upstream dependencies retain their own licenses. [Contribution guide](CONTRIBUTING.md) · [Security policy](SECURITY.md)
