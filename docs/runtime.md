# Runtime contracts

```mermaid
flowchart LR
    P[Trusted Codex project] -->|stdio MCP or managed CLI| Q[Isolated Chromium]
    P -->|Explicit stdio MCP| L[Exclusive controller]
    L -->|Local CDP| C[Chromium and durable profile]
    U[Operator] -->|SSH tunnel| V[noVNC and Xvfb]
    V --> C
    Q --> S[Two slots in private user state]
    C --> S
```

An isolated MCP client reserves capacity on its first browser action. A managed CLI session belongs to its project, task and attempt. An active persistent Chromium owns one slot for its lifetime. New persistent MCP clients attach to that Chromium with the Playwright and Node versions from its running release. The client releases control on `browser_close` or disconnect. Chromium stays open until the operator stops it. An orderly stop flushes browser data before any signal fallback.

Before interacting through noVNC, the operator waits for a successful pause acknowledgement, which comes after the current tool finishes or the controller terminates. Pause blocks subsequent actions and captures. Explicit handback for the paused task requires at least 15 seconds without input. Recovery preserves pauses and validates the identity and exit of the former owner and upstream. A browser that is offline must be started explicitly.

The installation writes source and locked dependencies under `$XDG_DATA_HOME/pandora-browser` (default `~/.local/share/pandora-browser`). It stores profiles, capacity, logs and evidence under `$XDG_STATE_HOME/pandora-browser` (default `~/.local/state/pandora-browser`). It places the launcher in `~/.local/bin`, and the optional service in the user systemd configuration directory. A single activation record selects the immutable release for new launchers. Project activation adds local Codex configuration and a skill. Project tests and their dependency versions remain in the project.

Use `pandora-browser doctor` to locate an installed Chromium and `pandora-browser session status` for current persistent ownership. `SESSION_BUSY` signals a competing controller or operation. `SESSION_PAUSED` signals human control. `SESSION_OFFLINE` signals absence of the dedicated browser. `BROWSER_CAPACITY` signals that both managed slots are occupied. Independent E2E test runners are outside the managed capacity limit.

## Ubuntu AppArmor

Ubuntu can deny unprivileged user namespaces for downloaded Chromium executables. This can surface as `No usable sandbox` during the first launch. The VPS administrator can apply a policy for the exact executable paths reported by the verified release. Keep the Chromium sandbox and the host's user namespace restriction enabled. [Ubuntu AppArmor guidance](https://ubuntu.com/blog/ubuntu-23-10-restricted-unprivileged-user-namespaces)

Generate a profile as the installing user and have the administrator review it before loading it.

```bash
profile_file=$(mktemp)
~/.local/bin/pandora-browser doctor | python3 -c '
import json, pathlib, re, sys
info = json.load(sys.stdin)
release = pathlib.Path(info["release"])
headed = pathlib.Path(info["chromiumExecutable"])
headless, = (release / "browsers").glob("chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell")
print("abi <abi/4.0>,\ninclude <tunables/global>")
for label, executable in [("headed", headed), ("headless", headless)]:
    path = str(executable)
    if not re.fullmatch(r"/[a-zA-Z0-9_ ./-]+", path):
        sys.exit("Ask the administrator to quote this installation path explicitly.")
    print(f"profile pandora-browser-{release.name}-{label} {json.dumps(path)} flags=(unconfined) {{\n  userns,\n}}")
' > "$profile_file"
cat "$profile_file"
```

When the output contains both reviewed profile declarations, an administrator can install it for this release. Run these commands in the same shell that generated the file.

```bash
release_name=$(~/.local/bin/pandora-browser doctor | python3 -c 'import json,pathlib,sys; print(pathlib.Path(json.load(sys.stdin)["release"]).name)')
sudo install -o root -g root -m 0644 "$profile_file" "/etc/apparmor.d/pandora-browser-$release_name"
sudo apparmor_parser --replace "/etc/apparmor.d/pandora-browser-$release_name"
rm -- "$profile_file"
```

Each updated executable path needs its own reviewed profile on affected hosts. Keep the previous release's profile while it still serves a browser or is a rollback target. The administrator owns removal of obsolete profiles.
