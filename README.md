# Aidford MCP

**Give your AI chat a real engineering workspace.**

Standalone local Model Context Protocol server. Persistent project memory, Git-scoped changes, strict task contracts, and evidence-based acceptance. No Aidford Studio, Code Engine, JARVIS or Obsidian installation required.

> Developer preview. The local stdio-to-Git workflow was tested on Windows. Connecting a new ChatGPT account through Secure MCP Tunnel has not yet been verified. Full custom MCP actions are subject to account eligibility; this does not unlock paid ChatGPT features.

## What you get

| Capability | Benefit |
|---|---|
| Project understanding | Read permitted tracked source files and project briefs. |
| Persistent memory | Versioned Markdown/YAML notes, search, task cards and handoffs across chats. |
| Controlled coding | Claim an owner-approved task and change files in an isolated Git worktree. |
| Real verification | Run pytest RED/GREEN and regression gates; protect acceptance tests and contract scope. |
| Recovery | Persistent leases, events and task state after interruptions. |
| Review | Inspect candidate commit and test evidence; independently approve and integrate locally. |

Current scope: Python/pytest gates, one owner-selected Git repository per instance. No arbitrary shell execution, self-approval, automatic deployment, or autonomous model swarm. Git worktrees isolate file changes, not process privileges; tests run as your local user. Only connect trusted projects.

## 1. Install on Windows

Install Git and Python 3.11+ first. In PowerShell:

~~~powershell
git clone https://github.com/aidford/mcp.git
cd mcp
powershell -NoProfile -File .\aidford-mcp\install.ps1
$mcp = "$env:LOCALAPPDATA\AidfordMCP\venv\Scripts\aidford-mcp.exe"
& $mcp --help
~~~

If private, accept the GitHub invitation first. The installer creates an independent virtual environment. It does not modify other AI clients. Running the local MCP package itself does not require a paid inference service.

## 2. Prepare your first project

Use a disposable, trusted repository with a committed source file and a committed failing pytest acceptance test. For an existing project, make sure the owner checkout is clean.

~~~powershell
$repo = "C:\work\my-project"
$data = "C:\work\my-project-memory"
& $mcp --repo $repo --project Demo --data $data init
& $mcp --repo $repo --project Demo --data $data contract t1 --goal "Fix the failing test" --scope src --test tests/test_app.py
& $mcp --repo $repo --project Demo --data $data status
~~~

Adjust paths to match your repository. The memory directory must be outside the repository. The owner creates the acceptance test and approves its scope before the agent starts.

## 3. Connect to ChatGPT (supported accounts)

As of December 3, 2026, OpenAI's official help page lists full custom MCP support for Business and Enterprise/Edu. Free access is not guaranteed. Check your account before spending money. The private tunnel supports stdio, so no public web server or inbound port is required.

1. In your own OpenAI Platform organization, open tunnel settings and create a private tunnel. Associate it with the target ChatGPT workspace.
2. Obtain a runtime credential with Tunnels Read + Use permission. Creation requires Read + Manage. Keep credentials out of chat, source control and logs.
3. Download the official [tunnel-client](https://github.com/openai/tunnel-client/releases/latest). Run its quickstart and follow the official [Secure MCP Tunnel guide](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels).
4. Configure a named local stdio profile with the tunnel ID and the command below. Quote each path that contains spaces. Supply the runtime credential locally through the supported credential mechanism, not in the command string.
5. Run the doctor check, then start the tunnel-client and keep it running.

~~~powershell
# The MCP subprocess command, using your actual paths:
& $mcp --repo $repo --project Demo --data $data serve --session chatgpt1
# tunnel-client profile verification and startup:
tunnel-client doctor --profile aidford --explain
tunnel-client run --profile aidford
~~~

Use the subprocess command as the stdio configuration, not as a separate process competing for the same connection. For the profile creation syntax, consult the official quickstart for your installed version (sample_mcp_stdio_local, profile aidford, your tunnel ID, MCP command).

6. In ChatGPT web, open Plugins, select +, choose Add custom MCP server, and select Tunnel. Choose the matching tunnel, configure required authentication, and review the permission warning before creating the plugin.
7. Open a new conversation with the plugin enabled. Try: "Call memory_brief and tell me which project is connected. Do not change anything."
8. Confirm that the actual tool result identifies your project. Do not treat a textual model claim as proof of connection.

The tunnel has a 120-second request deadline according to current OpenAI documentation. Long-running test calls may time out; the current implementation does not yet provide asynchronous candidate submission. Use a local client for longer test suites. Do not expose this preview on a public endpoint.

If custom MCP creation is unavailable on your account, use a compatible local stdio MCP client. A tunnel does not bypass subscription or workspace restrictions.

Official documentation: [Custom MCP servers in ChatGPT](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt).

## 4. Local MCP alternative

Configure the executable as the stdio command and these separate arguments in your compatible MCP client:

~~~json
{
  "command": "C:/Users/YOU/AppData/Local/AidfordMCP/venv/Scripts/aidford-mcp.exe",
  "args": ["--repo", "C:/work/my-project", "--project", "Demo", "--data", "C:/work/my-project-memory", "serve", "--session", "developer1"]
}
~~~

Client configuration wrappers vary. Use your client's documented MCP configuration format.

## 5. Suggested prompts

**Start a session:** "Use memory_brief, inspect open contracts, and summarize the next task. Do not change anything."

**Implement a task:** "Claim contract t1. Read the relevant files, respect scope and immutable tests, implement the smallest fix, then submit the candidate and show real test evidence. Do not approve or integrate your own work."

**Resume:** "Read the project brief and last handoff. Check the current contract state before taking any action."

**Finish:** "Record a concise handoff with the result, evidence, blockers and next step."

## 6. Owner review and integration

After reviewing the exact diff and evidence locally, use the candidate SHA returned by MCP:

~~~powershell
& $mcp --repo $repo --project Demo --data $data review t1 YOUR_CANDIDATE_SHA --reason "Reviewed diff and tests"
& $mcp --repo $repo --project Demo --data $data integrate t1
~~~

The owner checkout must remain clean and at the expected base. Do not approve a change you have not reviewed.

## 7. Troubleshooting and limits

- No tools: check account eligibility, workspace permissions and tunnel health.
- Stale lease: inspect status and reclaim only when eligible; do not reuse an old fence.
- Stale file hash: reread the file before editing.
- Test failure: inspect real output and fix the implementation, not the acceptance test.
- No new ChatGPT account was used for acceptance. This is not a promise of free ChatGPT write access or a replacement for every Claude Code feature.

## Development

~~~powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -e ./aidford-core[test] -e ./aidford-mcp
& .\.venv\Scripts\python.exe -m pytest aidford-core/tests aidford-mcp/tests -q
~~~

MIT. The shared core is included as source for independent installation.
