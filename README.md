# Aidford MCP

Give Claude a memory for your project and a safe way to change its code. It runs on your computer, for one Git project at a time.

- **Memory:** notes, decisions, task cards and handoffs that every new chat can read, so work continues where the last chat stopped.
- **Tasks with proof:** Claude proposes a change and its test, you approve it, Claude writes it in a separate copy, and the tests must fail before the change and pass after it.
- **Independent acceptance:** a second chat, not the one that wrote the code, accepts or rejects the result. Only you merge it.

No Aidford account, server or paid service is needed. Other MCP clients that start a local program work too, ChatGPT included.

**Setting this up with Claude?** Give it [docs/SETUP-WITH-CLAUDE.md](docs/SETUP-WITH-CLAUDE.md) and it will do the steps below with you.

## 1. Install

You need [Git](https://git-scm.com/downloads) and [uv](https://docs.astral.sh/uv/getting-started/installation/). The same command works on Windows, macOS and Linux:

```
uv tool install "aidford-mcp @ git+https://github.com/aidford/mcp#subdirectory=aidford-mcp"
```

If the `aidford-mcp` command is not found afterwards, run `uv tool update-shell` and open a new terminal. `pipx install` with the same address works as well.

On Linux, verified tasks also need the bubblewrap sandbox, for example `sudo apt install bubblewrap`.

## 2. Set up your project

In the folder of your Git project:

```
aidford-mcp setup
```

It creates `~/.aidford-mcp/<project>` for the notes and task state, indexes the code and prints how to connect Claude. It changes nothing in your project. When the project has a `.venv` with pytest, the tests of your tasks run with it.

## 3. Connect Claude

**Claude Code:** run the `claude mcp add` command that setup printed, in the project folder, and start a new chat.

**Claude Desktop:** copy the `aidford` entry from `~/.aidford-mcp/<project>/claude-worker.json` into `mcpServers` of its configuration file and restart it.

Then ask: "Call aidford_context and tell me what you know about this project."

## 4. A task from start to finish

1. Ask Claude: "Propose a contract named `retry-fix` that stops duplicate orders when a payment is retried, with a failing pytest test and the smallest scope."
2. Read the proposal and approve exactly that version:

   ```
   aidford-mcp proposal retry-fix
   aidford-mcp approve retry-fix DIGEST
   ```

   Approval commits the new test to your current branch. Your project must have no uncommitted changes.
3. Ask Claude: "Claim retry-fix, implement it, submit it and save a handoff." It works in a separate copy of the project.
4. Open a second chat with the reviewer command that setup printed and ask: "Review retry-fix against its goal." That chat has only the reviewing server, so it cannot be the one that wrote the code. You can also review it yourself: `aidford-mcp review retry-fix SHA --reason "Read the diff and the tests"`.
5. Merge it: `aidford-mcp integrate retry-fix`.

`aidford-mcp status` shows all tasks and their state.

## Limits

- Tasks are verified with Python and pytest only. Memory, search and reading work for any language.
- The tests a model wrote run in a bubblewrap sandbox on Linux, without network or your files. On Windows and macOS there is no sandbox: they run with your user's rights and a cleaned environment, so read a proposal before you approve it.
- Notes are plain Markdown files on your disk. What a chat reads through this server goes to the AI service you use. Do not store passwords or keys in notes; obvious ones are refused.
- `serve --trusted-runtime` gives the client a shell with your user's rights. It is off by default.

## Update and remove

```
uv tool upgrade aidford-mcp
claude mcp remove aidford
uv tool uninstall aidford-mcp
```

Your notes stay in `~/.aidford-mcp`. Delete that folder yourself if you no longer want them.

## More

- [ChatGPT and several projects](docs/BROWSER-CHATGPT.md): the tunnel connection, long jobs, checkpoints and resume.
- **Local HTTP client:** set a random `AIDFORD_MCP_HTTP_TOKEN` of at least 32 characters, never commit it, and run `aidford-mcp serve --transport streamable-http --port 8000`. The client connects to `http://127.0.0.1:8000/mcp` with that bearer token. It listens on this computer only. Use a separate instance, port and token for each client.
- **Syntax index for TypeScript, JavaScript, Rust and Kotlin:** install `aidford-mcp[analysis]` instead of `aidford-mcp`.
- [Browser tools](aidford-mcp/BROWSER.md), optional.
- [Remote owner server](docs/REMOTE.md), [owner devices](docs/DEVICE.md) and [owner mode](docs/OWNER.md) are the maintainers' own setup. The remote server and owner mode need a private Aidford Core service.

MIT licensed.
