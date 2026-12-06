# Aidford MCP

Give ChatGPT access to your local Git project, persistent project memory, and tools to edit code and run tests. Changes are isolated until you review and merge them.

**Requires:** Windows, Git, Python 3.11+, and a ChatGPT account with custom MCP write access. [Check eligibility](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt) first: Free is not supported by the documented full MCP integration. A compatible local stdio client is an alternative.

## 1. Install

```powershell
git clone https://github.com/aidford/mcp.git
cd mcp
powershell -NoProfile -File .\aidford-mcp\install.ps1
$mcp = "$env:LOCALAPPDATA\AidfordMCP\venv\Scripts\aidford-mcp.exe"
```

The installer installs the canonical Core revision from CORE_REVISION using existing Git access. Alternatively pass -CoreSource pointing to a clean checkout of that revision. No vendored Core copy is maintained.

## 2. Connect your project

```powershell
$repo = "C:\work\my-app"
$data = "C:\work\my-app-memory"
& $mcp --repo $repo --project MyApp --data $data init
& $mcp --repo $repo --project MyApp --data $data index
```

Use a trusted Git repository and a separate memory folder.

## 3. Connect ChatGPT

1. Create a private tunnel in [OpenAI Platform settings](https://platform.openai.com/settings/organization/tunnels), associated with your ChatGPT workspace.
2. Download [tunnel-client](https://github.com/openai/tunnel-client/releases/latest). Configure your runtime API credential locally (Tunnels Read + Use), following the [official guide](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels).
3. Run in PowerShell, replacing YOUR_TUNNEL_ID:

```powershell
$cmd = "`"$mcp`" --repo `"$repo`" --project MyApp --data `"$data`" serve --session chatgpt1"
tunnel-client init --sample sample_mcp_stdio_local --profile aidford --tunnel-id YOUR_TUNNEL_ID --mcp-command $cmd
tunnel-client doctor --profile aidford --explain
tunnel-client run --profile aidford
```

4. In ChatGPT: **Plugins → + → Add custom MCP server → Tunnel**. Select your tunnel, configure authentication, create the plugin.
5. Start a chat with the plugin enabled: "Call memory_brief and identify my project."

Keep the tunnel running. If custom MCP is unavailable, use a compatible local MCP client with the same subprocess command. Tunnel setup on a new ChatGPT account remains untested.

## 4. Example: fix a production race condition

Send ChatGPT:

> Inspect concurrent payment retries. Propose a contract named retry-fix to prevent duplicate orders, with a failing pytest test and the smallest source scope. Do not edit the checkout.

Review the proposed code and exact digest locally:

```powershell
& $mcp --repo $repo --project MyApp --data $data proposal retry-fix
& $mcp --repo $repo --project MyApp --data $data approve retry-fix PROPOSAL_DIGEST
```

Then tell ChatGPT:

> Claim retry-fix. Implement the fix without changing the API or tests. Start candidate verification, poll candidate_status, report RED/GREEN evidence and save a handoff.

The MCP can search code and notes, edit a scoped worktree, verify tests and retain progress across sessions. After reviewing the actual candidate diff and evidence:

```powershell
& $mcp --repo $repo --project MyApp --data $data review retry-fix CANDIDATE_SHA --reason "Reviewed diff and tests"
& $mcp --repo $repo --project MyApp --data $data integrate retry-fix
```

**Preview:** one trusted Git project per instance, Python/pytest gates, local owner approval. Tests run with local user permissions, not in a security sandbox. The development example is illustrative; local MCP-to-Git and asynchronous verification were tested, but the ChatGPT connection was not.

## Local HTTP clients (optional)

The default transport is stdio. To connect a local Streamable HTTP client, set a
random ASCII bearer credential of at least 32 characters in your local
AIDFORD_MCP_HTTP_TOKEN environment variable (never commit it), then run
the same serve command with --transport streamable-http --port 8000.
Configure the client with http://127.0.0.1:8000/mcp and that bearer credential.
Use a separate instance, port, credential and session ID for each client identity.
The listener is loopback-only; this is not a public OAuth endpoint. For remote
ChatGPT use a supported secure tunnel with its own authorization and stdio.
session_ping, session_registry and session_events expose confirmed activity
and cursor-based events, not inferred online presence.

## Canonical owner memory

An owner-provided canonical-memory-authority.json binds each configured repository to an exact Core space and project path, registry identity and epoch. On the deployed tunnel the policy is required; missing or changed policy fails closed. Credentials remain in the existing owner connection configuration, never in the policy or job output. Legacy default-workspace memory/task tools are disabled in canonical mode. Use explicit aidford_memory, aidford_cards, aidford_card, aidford_run_task and aidford_report_task; ordinary standalone mode remains available without the owner policy. Bound jobs record card/actor/lease identity before dispatch, recheck the live lease before each step and during execution, and report observed results through Projects FSM. Generic shell jobs remain visibly unbound; a trusted owner shell is not a sandbox. Old processes must reconnect after cutover. No local note write fallback.

Canonical remote mode requires separately administrator-provisioned Work reader and actor profiles. Existing memory credentials are not Work grants. The owner policy must provide work_profiles.reader and work_profiles.actors; missing profiles fail closed. Explicit session identity is required for mutation. Do not replace an active installation until these bindings are ready.
\nOptional card planning: configure work_profiles.planner as {actor, profile}, pointing to a separately administrator-enrolled Core planner credential (Core server 0.4.3+). aidford_plan_card creates and edits drafts; no executor grants, no automatic approvals, no raw writes. The configured scope is enforced by Core.\n

### Recover work from a canonical card

Start with `aidford_context(project=...)` and the canonical card list. To recover a task in a new model or session, call `aidford_card(project=..., path=..., operation="resume")` with the exact card path. It returns the current Core card, its readiness, and the last canonical command ID. The card contains the task material, decisions, checkpoints, results, review and FSM state; it does not require a previous chat or local run ID.

A trusted runtime also returns paged **local** job observations for the exact registry, epoch, project, card and policy. Previous-lease jobs are distinguishable from current-lease jobs. Unknown outcomes remain unknown. No command text or raw logs are included. An observer receives no runtime jobs. These observations are not a global execution history or acceptance evidence by themselves.

Use `aidford_card(operation="receipt", command_id=...)` for a canonical receipt. If a report response was lost, retry with the same job IDs, action and command ID. A confirmed matching receipt is reconciled without a second transition. New execution still requires the authorized actor, current card version and live lease. Recovery does not claim, approve, execute or accept a task.

### Discover ready work

Use `aidford_cards(project=..., limit=20, include_readiness=True)` to read a page of canonical cards with Core-derived readiness. The default compact list does not make per-card readiness requests. Readiness is advisory and bound to each returned card version; retry on conflict. It preserves board order, does not acquire a lease, change priorities, approve drafts or launch work. Use the existing scoped planner for draft material (goal, scope/non-goals, dependencies, acceptance and evidence requirements in the card), the owner-approved FSM start/plan transitions for execution, and independent review for acceptance.

### Record a recoverable task report

Use `aidford_report_task` with actual terminal job IDs, a stable command ID, and concise `summary`, `next_steps`, and `references` when handing work to another session. The optional narrative and reported references are persisted together with observed runtime states in the existing Core checkpoint or submit transition. References supplied by a model are not independent verification; do not include secrets or raw logs. A submit still requires independent acceptance. After a lost response retry exactly the same report and command ID. The old jobs-only report remains compatible. This does not write a second journal or replace Core-owned project HANDOFF projection.
