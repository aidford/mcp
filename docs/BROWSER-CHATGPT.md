# Browser ChatGPT gateway (0.3.0)

ChatGPT is the reasoning engine. Aidford is the deterministic execution, memory,
coordination and evidence layer. No API model, subscription or swarm invocation
is required by this gateway.

## Start a new chat
1. Call aidford_projects, then aidford_context(project, query, chat_id). Use one stable opaque chat ID per conversation. Pass the same project and chat ID with jobs and checkpoints.
2. Read only relevant code using aidford_files, aidford_read, aidford_search and aidford_grep.
3. Use the existing contract tools for formal scoped tasks. For owner-authorized
   direct engineering workflows, use aidford_run or aidford_batch.
4. Poll aidford_status with the same job ID and next_offset. On transport failure,
   inspect the same ID; do not issue another ID for a possibly completed action.
5. Save aidford_checkpoint(run_id, summary, next_steps, job_ids,
   expected_revision=0) and use the returned revision on subsequent writes.
   A new chat can discover runs via aidford_runs and call aidford_resume with run_id and project.
6. Use aidford_finish and independent release evidence to verify completion.
   Read aidford_cards(project) and its status totals independently of the context budget. An empty contract list or a project registered without a board is not evidence of completion.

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
rejected. Jobs queue within each project by default; the execution timeout starts when a worker claims the job. Use parallel=true only for independent work. Distinct projects can run independently.
A missing heartbeat is reported as unknown, not success. Never automatically
repeat a possibly executed external action. A host power failure is not an
automatic restart of the command. Inspect actual state before recovery.
Output is best-effort redacted, not a guarantee against sensitive data leakage.
Do not print credentials or put them into command strings or checkpoints.

## Background execution on Windows

For the persistent Windows scheduled tasks, launch `scripts/windows-background.py`
with the environment's `pythonw.exe`. Place the launcher and
`background-tasks.json` in the local installation directory. Store the previous
scheduled action's `Execute`, `Arguments`, and `WorkingDirectory` under
`runtime` and `tunnel`. The launcher keeps output in
`runtime-background.log` or `tunnel-background.log`.
Use `pythonw.exe` for the tunnel's stdio wrapper and `CREATE_NO_WINDOW` for
the Python process it starts. Keep its stdin and stdout connected to the tunnel.

## Scope and rollout
This release adds a browser-first engineering gateway; existing contract tools
remain scoped to the default project. The new cross-project context and runtime
tools are not a replacement for Core's authenticated personal-space API.
The shared remote tunnel, device/GUI adapters, full cross-product ACL integration
and actual ChatGPT custom connector cutover require separate live acceptance.
Keep legacy JARVIS MCP active until the new connector has been exercised by an
actual browser ChatGPT session, including reconnect and no-duplicate checks.
