# Synthetic browser acceptance

Run these checks as an ordinary user on an installation dedicated to testing. The server listens on loopback and uses fixed synthetic inputs. The fixture server stays up across a browser restart so the cookie and browser storage observations refer to the same origin and server instance.

## Repeatable QA and session checks

From the repository root, set `PANDORA_ACCEPTANCE_BROWSER` to the absolute path of the standalone `pandora-browser` launcher. Use a new private output directory for each invocation.

```sh
umask 077
python3 -B tests/acceptance.py --browser "$PANDORA_ACCEPTANCE_BROWSER" \
  --output "$(mktemp -d)/evidence"
```

Add `--upstream-mcp /absolute/release/node_modules/@playwright/mcp/cli.js` for a comparison with the same installed upstream version and Chromium. The report includes the elapsed time to the first screenshot, observed navigation and snapshot timings, captured evidence bytes and sampled sum of process RSS. RSS can count shared pages more than once. The timings are observations from the fixture run. They do not estimate model tokens.

Add `--disposable-persistent` on an isolated installation whose persistent browser is offline and whose disposable profile is safe for the test to start and restart. Run this from an operator shell outside Codex so the disposable controller has its own process owner. This path confirms a scripted handback, abrupt controller recovery, persistence and isolation. Use the manual portion below as a separate real-human test.

Run the fixture's automated Playwright oracle from this directory. Use the Chromium path from `doctor`. You can use the Node pinned by Pandora Browser even when the VPS has no system Node.

```sh
fixture_node=$("$PANDORA_ACCEPTANCE_BROWSER" doctor | python3 -c 'import json, sys; print(json.load(sys.stdin)["nodeExecutable"])')
fixture_chromium=$("$PANDORA_ACCEPTANCE_BROWSER" doctor | python3 -c 'import json, sys; print(json.load(sys.stdin)["chromiumExecutable"])')
"$fixture_node" "$(dirname "$fixture_node")/../lib/node_modules/npm/bin/npm-cli.js" ci --ignore-scripts
PANDORA_FIXTURE_CHROMIUM="$fixture_chromium" "$fixture_node" node_modules/@playwright/test/cli.js test
```

## Fresh native Codex proof

In one shell in this directory, run `python3 -B server.py --port 8765`. In another shell, trust the fixture project through Codex's normal review and start a fresh run using its project-local `pandora-browser` MCP and skill. The ordinary Codex login and permissions apply.

```sh
umask 077
mkdir -p .acceptance
codex exec --ephemeral --json - > .acceptance/native-events.jsonl <<'PROMPT'
Use the project-local Pandora Browser skill and only native pandora-browser MCP
browser actions against http://127.0.0.1:8765/checkout. In 1280x800, fill
Order name with Native Desk, click Place order and take a new snapshot of
the confirmation. Save the current viewport as .acceptance/native-desktop.png.
Resize to 390x844, repeat with Native Mobile, and snapshot the confirmation
and Mobile layout. Save the viewport as .acceptance/native-mobile.png. Read
the console errors and network requests through the MCP tools. Report any
visible failure and its HTTP status, then close the browser using native MCP.
PROMPT
python3 -B ../../tests/acceptance_native.py .acceptance/native-events.jsonl \
  .acceptance/native-desktop.png .acceptance/native-mobile.png
```

The verifier checks actual native tool events, fixture markers and screenshot dimensions. `doctor`, server discovery and a text summary alone are insufficient evidence of native browser use.

## Human takeover in the disposable profile

1. Leave the fixture running. Start the persistent session with `pandora-browser session start` and choose a unique task name such as `fixture-human`. Start Codex with the persistent MCP enabled for this run and `mcp_servers.pandora-browser-persistent.env.PANDORA_BROWSER_TASK` set to that name, as shown in the [runtime guide](../../README.md). Ask the persistent MCP to navigate to the fixture's `/login` and leave that tab selected. Keep the controller open for the pause and resume checks. Use the same task ID for its reservation and operator commands.
2. Run `pandora-browser session pause --task fixture-human` from an operator shell and wait for acknowledgement. A snapshot and a capture requested through the attached controller must receive `SESSION_PAUSED`.
3. Read the viewer port from `pandora-browser session status`. From the operator machine, use the existing SSH route with `ssh -N -L 127.0.0.1:16083:127.0.0.1:16083 user@your-vps` if the reported remote viewer port is `16083`. Open the reported viewer path on local port 16083. Log in with account `fixture` and passphrase `test-only`. Wait for the page to confirm cookie authentication, local storage and IndexedDB. Close the viewer tab and wait for 15 seconds without display input.
4. Explicitly hand back control with `pandora-browser session resume --task fixture-human --human-finished`. Have the controller verify the three markers, then disconnect with `browser_close`. Check that `session status` shows no lease and the same browser process.
5. Reconnect to `/account` with a new controller. After it disconnects, restart only this disposable browser with `session stop` and `session start`. Check the three markers again, then open `/account` in a new isolated MCP session and observe `Sign in required`. Stop the disposable browser and close the SSH tunnel after the last controller disconnects.

Keep only synthetic evidence and report the operator's takeover and handback separately from scripted checks.
