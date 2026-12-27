# Browser ChatGPT gateway

ChatGPT is the reasoning engine. Aidford is the deterministic execution, memory,
coordination and evidence layer. No API model, subscription or swarm invocation
is required by this gateway.

## Connect ChatGPT

ChatGPT needs an account with custom MCP write access; [check eligibility](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)
first. Set the project up as the [README](../README.md) says, then, on Windows:

1. Create a private tunnel in [OpenAI Platform settings](https://platform.openai.com/settings/organization/tunnels), associated with your ChatGPT workspace.
2. Download [tunnel-client](https://github.com/openai/tunnel-client/releases/latest). Configure your runtime API credential locally (Tunnels Read + Use), following the [official guide](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels).
3. Run in PowerShell, replacing YOUR_TUNNEL_ID:

```powershell
$mcp = (Get-Command aidford-mcp).Source
$repo = "C:\work\my-app"
$data = "$HOME\.aidford-mcp\my-app"
$cmd = "`"$mcp`" --repo `"$repo`" --project my-app --data `"$data`" serve --session chatgpt1"
tunnel-client init --sample sample_mcp_stdio_local --profile aidford --tunnel-id YOUR_TUNNEL_ID --mcp-command $cmd
tunnel-client doctor --profile aidford --explain
tunnel-client run --profile aidford
```

4. In ChatGPT: **Plugins → + → Add custom MCP server → Tunnel**. Select your tunnel, configure authentication, create the plugin.
5. Start a chat with the plugin enabled: "Call aidford_context and identify my project."

Keep the tunnel running. This connection has not been tested on a new ChatGPT account.

## Start a new chat
1. Call aidford_projects, then aidford_context(project, query).
2. Read only relevant code using aidford_files, aidford_read, aidford_search and aidford_grep.
3. Use the existing contract tools for formal scoped tasks. For owner-authorized
   direct engineering workflows, use aidford_run or aidford_batch.
4. Poll aidford_status with the same job ID and next_offset. On transport failure,
   inspect the same ID; do not issue another ID for a possibly completed action.
5. Save aidford_checkpoint(run_id, summary, next_steps, job_ids,
   expected_revision=0) and use the returned revision on subsequent writes.
   A new chat can discover runs via aidford_runs and call aidford_resume with run_id and project.
6. Use aidford_finish and independent release evidence to verify completion.
   An empty contract list is not proof that a project is complete.

## Owner configuration
Existing stdio and loopback HTTP startup remain compatible. The default does not
expose an arbitrary shell. The owner can select a trusted local session using
serve --trusted-runtime, which executes with the local OS user's privileges and
is not a sandbox. Only expose it to a trusted, authenticated client. Do not
share this profile or its credentials with other users. Keep the regular
observer/scoped profile for other clients and preserve existing approval and
permission mechanisms for sensitive operations.

Optional serve --registry PATH loads a local JSON object mapping additional
project names to {"repo": "...", "data": "..."}. Each data folder must be
separate from its repo, and the owner must explicitly select all entries.
Example: {"Second": {"repo": "C:/work/second", "data": "C:/aidford-data/second"}}
Use the existing --repo/--project/--data as the default workspace.
Project selection is per call, not a global mutable switch.

## Execution
For browser connections run the owner-configured independent host in a separate process before connecting the MCP transport:

```powershell
aidford-mcp --repo C:/work/my-app --project MyApp --data C:/aidford-data/my-app runtime-host
```

Use the same workspace arguments and optional registry for `serve --trusted-runtime`. Default runtime mode is `host`; `--runtime-mode local` is for direct local use, where closing the MCP transport may terminate child processes. The host must be started independently by the owner, not as a child of the MCP client.

Jobs survive a disconnected MCP client when the independent runtime host is running. They have durable IDs, bounded log
reads, explicit cancellation and a timeout; batches stop on failure. Same ID and
same arguments return the original result. Same ID with different arguments is
rejected. One active job per project by default, with explicit parallel=true
for independent operations. Distinct projects can run independently.
A missing heartbeat is reported as unknown, not success. Never automatically
repeat a possibly executed external action. A host power failure is not an
automatic restart of the command. Inspect actual state before recovery.
Output is best-effort redacted, not a guarantee against sensitive data leakage.
Do not print credentials or put them into command strings or checkpoints.

## Scope and rollout
This release adds a browser-first engineering gateway; existing contract tools
remain scoped to the default project. The new cross-project context and runtime
tools are not a replacement for Core's authenticated personal-space API.
The shared remote tunnel, device/GUI adapters, full cross-product ACL integration
and actual ChatGPT custom connector cutover require separate live acceptance.
Keep legacy JARVIS MCP active until the new connector has been exercised by an
actual browser ChatGPT session, including reconnect and no-duplicate checks.
