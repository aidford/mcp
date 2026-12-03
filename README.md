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

For a private repository, accept the GitHub invitation before cloning.

## 2. Connect your project

```powershell
$repo = "C:\work\my-app"
$data = "C:\work\my-app-memory"
& $mcp --repo $repo --project MyApp --data $data init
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

Suppose your Python application's concurrent payment retries create duplicate orders. Commit a failing acceptance test before delegating the fix, then approve the contract:

```powershell
& $mcp --repo $repo --project MyApp --data $data contract retry-fix --goal "Prevent duplicate orders during concurrent retries" --scope src --test tests/test_idempotency.py
```

Send ChatGPT:

> Claim retry-fix. Trace the request handler, persistence layer and retry logic. Make concurrent requests with the same idempotency key create exactly one order. Preserve the existing API and acceptance tests. Submit the candidate, report RED/GREEN evidence and save a handoff.

Expected tool sequence (illustrative, not a recorded ChatGPT run):

```text
memory_brief → claim_contract("retry-fix")
→ read_file / context_packet → write_file
→ submit_candidate → memory_handoff
```

Review the exact diff and test results. Then, locally:

```powershell
& $mcp --repo $repo --project MyApp --data $data review retry-fix CANDIDATE_SHA --reason "Reviewed diff and tests"
& $mcp --repo $repo --project MyApp --data $data integrate retry-fix
```

**Preview limitations:** one project per instance; Python/pytest gates; owner-approved contracts and integration; tests run as your user, not in a security sandbox. Tunnel calls have a 120-second deadline; use local stdio for longer tests. Local MCP-to-Git integration has been tested, not the payment example or live ChatGPT connection.
