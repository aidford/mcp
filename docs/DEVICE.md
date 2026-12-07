# Owner devices on the remote MCP (MCP-113)

The remote MCP runs on the Core host and has no shell. Sometimes the owner needs one anyway: a chat in an ordinary ChatGPT tab made a change and cannot push it. A **device** closes that gap. The owner's laptop runs the same `aidford-mcp` package as an attached runtime, and while it is attached the owner's own connectors can run a command on it, read and write a file and list a folder, through the one connector they already use.

This is a deliberate bypass for the owner. Card work still goes through the regular factory route.

## Shape

```
ChatGPT / Claude, owner's OAuth connection
  -> https://<mcp-host>/mcp          laptop_* tools (device_relay.py)
       audit row written, then the call waits for the device
  <- https://<mcp-host>/device/poll  outbound long-poll from the laptop (25 s)
  -> aidford-mcp device run          on the laptop (device.py)
       PowerShell 7 / Git Bash / files, as the owner's user
  -> https://<mcp-host>/device/result
       audit row closed, result returned to the connector
```

The laptop only makes outbound HTTPS requests to the MCP hostname. It opens no port, on the internet or a private network, and needs no tunnel of its own. A phone agent app can attach the same way later.

Why not a forward from the server to a port on the laptop over a private network (a VPN mesh, say): that needs a listener on the laptop that every node of that network can reach, a new shared secret between server and laptop, and the laptop on that network. The long-poll needs none of these and works from any network the laptop is on.

## Enrollment (once per device)

1. On the laptop: `aidford-mcp device enroll --server https://<mcp-host>` (the install script does this). The device makes an Ed25519 key pair in its own folder and sends only the public key. It prints an approval link, a code like `K7QD-3MXP` and the key fingerprint, and opens the link.
2. The link is the consent page `/oauth/consent?device=<id>`, behind the same Cloudflare Access application as connector approval, so the owner signs in exactly as for adding a connector. The page shows the device name, platform, key fingerprint and when it asked. The owner types the code the laptop shows and clicks Approve. Five wrong codes end the enrollment.
3. The device sees the approval and stores it. From then on it signs every request with its key.

No bearer secret is minted. The server keeps the public key only, and revoking it on the server ends the device. Pending enrollments live 10 minutes, at most 10 wait at a time (the oldest give way) and at most 10 devices can be approved.

## Device requests

`POST /device/enroll` is unauthenticated and bounded (4 KiB, a valid Ed25519 public key, a name of at most 40 printable characters). Every other device request (`/device/status`, `/device/poll`, `/device/result`) carries `Authorization: AidfordDevice <JWT>`:

- EdDSA, signed by the device key; `kid` is the device ID;
- `aud` is `https://<mcp-host>/device`, lifetime at most 120 s (60 s leeway for clock skew);
- `htm`/`htu` bind it to POST and the exact path, `bh` to the SHA-256 of the body;
- `jti` is single use.

A pending device may only ask for its status; only an approved device can poll or post results. Result bodies are capped at 4 MiB, other device bodies at 4 KiB.

## Tools

| Tool | What it does |
|---|---|
| `laptop_status` | attached or not, busy, work folder, shells, the last calls with state and connector |
| `laptop_run_command(command, cwd, shell, timeout)` | `pwsh` (PowerShell 7, default) or `bash` (Git Bash); returns stdout, stderr, exit code, duration |
| `laptop_read_file(path, offset, max_bytes)` | UTF-8 text, or base64 for binary; paged, at most 256 KiB per call |
| `laptop_write_file(path, content, mode, encoding)` | overwrite (atomic, default), create or append; at most 1 MiB |
| `laptop_list_dir(path, limit)` | name, type, size, modification time |

Relative paths and the default `cwd` start in the device's work folder (`--workdir` at enrollment, `AIDFORD_DEVICE_WORKDIR`, else `C:\work` when it exists, else the user's home). Each tool takes an optional `device` name when several devices are attached.

The tools are listed for the owner's connections once a device is enrolled, not only while it is attached. ChatGPT keeps the tool list it read when the connector was created or refreshed, so tools that appear only while attached would vanish from ChatGPT whenever the laptop happened to sleep at that moment. A call while no device is attached fails at once with "not attached" and nothing runs. Connections whose OAuth subject is not the owner never see the tools, and their calls are refused (and audited).

## Rails

On the laptop, out of the server's reach:

- **Kill switch.** `aidford-mcp device disable` writes a flag file in the device folder. From then on the device stops polling (the server sees it detached), refuses any call that was already on its way and kills a running command within a second. `device enable` undoes it. `device stop` ends the process; `device-install.ps1 -Uninstall` also removes the autostart.
- **One call at a time**, by construction: the device runs a single loop. The server refuses a second call while one is in flight.
- **Timeout** per command: default 120 s, at most 600 s; on expiry the whole process tree is killed.
- **Output cap**: 64 KiB kept per stream (the first quarter and the last three quarters, with a marker for what was cut); size and SHA-256 cover the full stream.
- **No prompts**: stdin is closed, `GIT_TERMINAL_PROMPT=0` and `GCM_INTERACTIVE=never`, so a command that would wait for input fails instead of hanging.
- **The device folder** (key, config, kill switch, log) is off limits to the file tools and as `cwd`.
- Commands run as the owner's Windows user. This is not a sandbox: a command can do whatever the owner can, including changing the device's own files. The kill switch and `device stop` act on the local process and cannot be undone remotely while the device is disabled or stopped.

On the server: argument bounds before relaying (command 8000 characters, paths 1024, write 1 MiB, read 256 KiB, list 1000 entries); a call not picked up within 30 s fails as `undelivered` and is never sent later; a call with no result within its timeout plus 30 s is reported as `lost` (it may have run: check `laptop_status` before repeating it).

## Audit

Every call is written to `devices.sqlite` in the service state directory **before** it is sent (if that write fails the call is refused) and closed when it ends. Each row has: when, the connector (OAuth client name and ID, grant ID, the chat name from `aidford_session`), the OAuth subject, device, tool, `cwd` or path, the command (or for writes: mode, path, size and a content digest, never the content), state, exit code, duration, size and SHA-256 of stdout and stderr, and a redacted excerpt of at most 240 characters of each. Known secret shapes are redacted from commands and excerpts. Refused calls (not attached, busy, not the owner) are recorded too. States: `succeeded`, `failed`, `timed_out`, `killed`, `error`, `refused`, `undelivered`, `lost`, `cancelled`, and `late:<state>` for a result that arrived after the server stopped waiting.

Each event also goes as one line `aidford-device-audit {...}` to the service's standard error, so the systemd journal keeps a copy the service user cannot rewrite. No tool argument and no device message turns the audit off. The device keeps its own short log (`device.log` in its folder).

## Server setup

Device support is off unless the service environment has:

```
AIDFORD_MCP_DEVICES=on
```

Nothing else changes: the consent path is already behind Cloudflare Access, and `/device/*` must stay outside it like `/mcp` (the device signs its own requests). `aidford-mcp remote check` reports `devices`.

Owner commands on the server, run as the service user with the service environment like `remote grants`:

```
aidford-mcp remote devices                 # enrolled devices, status, fingerprint, last seen
aidford-mcp remote device-revoke <id|name|all>
aidford-mcp remote device-audit [rows]     # newest first, default 50
```

## Laptop setup

From a checkout of this repository:

```powershell
powershell -NoProfile -File .\aidford-mcp\device-install.ps1 -Server https://<mcp-host>
```

It creates `%LOCALAPPDATA%\AidfordMCP\device-venv` with only `httpx` and `PyJWT[crypto]` plus a copy of this package (no Core), enrolls the device (approve it in the browser), registers a windowless start at logon for the current user (`HKCU\...\Run`, `pythonw -m aidford_mcp.device run`; no administrator rights) and starts it. `-Workdir` sets the work folder, `-Name` the device name (default `laptop`), `-NoStart` skips starting it now. Run the script again after updating the checkout; it reinstalls and restarts the device. Day to day:

```powershell
$device = "$env:LOCALAPPDATA\AidfordMCP\device-venv\Scripts\python.exe"
& $device -m aidford_mcp.device status
& $device -m aidford_mcp.device disable   # kill switch; enable to resume
& $device -m aidford_mcp.device stop
```

## What a stolen owner connection could do

A token of one of the owner's connectors (ChatGPT, Claude) could, while a device is attached and enabled, run any command as the owner's user on that laptop: read and change files, push code, install software. Limits: nothing runs while the laptop sleeps, is offline or the kill switch is on; one call at a time, at most 600 s each; every attempt is audited on the server and in the journal with the connector and grant that made it; the owner ends it with `device disable` on the laptop, `remote revoke <grant>` for the connection or `remote device-revoke` for the device. Connector tokens live an hour, refresh tokens rotate and every connection ends after 90 days. ChatGPT asks the user to confirm calls of tools not marked read-only, which covers `laptop_run_command` and `laptop_write_file`, but that is a client behaviour, not a guarantee.

A stolen device key alone cannot run anything on the laptop. It could receive the calls meant for the device and answer them falsely; revoke the device on the server and enroll again.
