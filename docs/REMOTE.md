# Remote owner MCP (MCP-108, MCP-109)

Aidford MCP normally runs on the owner's laptop over stdio. Remote mode runs it on the Core host instead, so Claude (web, desktop and phone apps) and ChatGPT can use the owner's project memory and cards while the laptop is off.

## Shape

```
Claude / ChatGPT servers
  -> https://<mcp-host>/mcp            public hostname on Cloudflare
  -> Cloudflare tunnel connector       on the Core host
  -> 127.0.0.1:<port>                  aidford-mcp remote serve (loopback only)
  -> Core loopback API                 notes (memory) and Work (cards)
```

Remote mode exposes Core tools only: projects, notes, handoffs, cards and draft planning. There is no repository, shell, job runtime or browser on the server, so a leaked token can at most read and write the owner's notes and act on cards through the identities Core grants to this service. The one opt-in exception is `AIDFORD_MCP_DEVICES=on`: the owner's own enrolled devices attach over an outbound long-poll and serve `laptop_*` tools to the owner's connections; see [Owner devices](DEVICE.md) for what that adds to a leaked token. With the factory station (below), a leaked token can also answer the factory's tasks for ChatGPT; such an answer is code that still passes the factory's own checks (scope, tests, CI, acceptance) before it reaches a main branch.

Start it with `aidford-mcp remote serve`. It is configured entirely by environment variables, so the service unit holds no secret:

| Variable | Meaning |
|---|---|
| `AIDFORD_MCP_POLICY` | Core-only authority policy: the canonical policy format with projects as `{space, path}` (no `repo`), plus `owner_connection`, `owner_binding`, `connection_id`, `server_authority` and `work_profiles` as in laptop canonical mode |
| `AIDFORD_MCP_ACTOR` | Work actor of this service, a key of `work_profiles.actors` and the actor of that Core credential (optional; without it card actions fail closed) |
| `AIDFORD_MCP_PUBLIC_URL` | `https://<mcp-host>`; the MCP endpoint is this plus `/mcp` |
| `AIDFORD_MCP_PORT` | loopback port, default 18531 |
| `AIDFORD_MCP_STATE` | owner-only directory for the OAuth database (`oauth.sqlite`) |
| `AIDFORD_MCP_ACCESS_TEAM` | `https://<team>.cloudflareaccess.com` |
| `AIDFORD_MCP_ACCESS_AUD` | audience tag of the Access application on the consent path |
| `AIDFORD_MCP_OWNER_EMAILS` | comma-separated e-mail(s) allowed to approve connections |
| `AIDFORD_MCP_OAUTH_REDIRECTS` | optional override of the redirect allowlist |
| `AIDFORD_MCP_DEVICES` | `on` to let the owner's enrolled devices attach (MCP-113, [Owner devices](DEVICE.md)); default off |
| `AIDFORD_MCP_STATION_SOCKET` | optional: absolute path of the factory station's Unix socket (MCP-112), in a directory only this service may write, for example its systemd runtime directory |
| `AIDFORD_MCP_STATION_PEER` | with the socket: the system user(s) of the factory service allowed to use it, comma-separated |

`aidford-mcp remote check` validates the policy, the Core authority pin, the Work profiles and the Access certificate endpoint and prints a report without secrets. `remote grants` lists approved connections; `remote revoke <grant|all>` ends them. `remote devices`, `remote device-revoke <id|name|all>` and `remote device-audit [rows]` do the same for devices.

### Work identities

Each Work profile is a file `{"endpoint", "credential"}` readable only by the service. `work_profiles` takes one of two shapes:

- Separate keys: `reader` is a read-only key, each `actors` entry is the path of a bot executor key (`"<actor>": "<path>"`), and the optional `planner` is `{actor, profile}` with a Core planner key.
- The owner's own key (MCP-111): one human Work credential of the owner serves all three, so no extra key is issued: `"reader": "<path>"`, `"actors": {"<actor>": {"profile": "<path>", "role": "human"}}` and `"planner": {"actor": "<actor>", "profile": "<path>", "role": "human"}`.

Core grants a human key everything the owner can do in Projects, so this service narrows it. With the owner key a chat may edit, comment, change properties, checklists, links and order, write the plan of an owner-started card and move cards, but not on a card another actor holds the lease of. Start, answers, verification, acceptance, pause, resume, retry, cancel, trash, merges, workflow and rule changes stay with the owner in Projects, and there are no execution jobs (they need a bot key). `aidford_plan_card` with the owner key keeps the planner's rules: new cards are drafts in the initial column, edits touch only draft material, and the plan needs a card the owner started. The narrowing is enforced by this service, not by Core, so the key file must stay readable only by the service user; `remote check` reports the actor's role (`bot` or `human`).

## ChatGPT takes a card and does it (MCP-112)

The owner tells ChatGPT, in any chat with this connector, "take card CODE-123 and do it". The chat becomes one more executor of the Aidford factory (aidford/code), and the factory stays the only way into a project's main branch:

```
ChatGPT chat --aidford_take_card / aidford_submit_edits--> this service --station.sqlite--
Aidford factory --executor contract /v1 over a Unix socket (only the factory's user)--> the same station
Core Work: the card, its tag chatgpt-mcp, the factory's lease, comments and history
```

- `aidford_take_card(project, card, wait)` names the card by its key in the title (`CODE-123`), its ID or its path. It tags a bot card `chatgpt-mcp` with the owner's Work key and signs a comment that ChatGPT takes it. The factory's routing gives such a card to its "ChatGPT MCP" executor only, and every other executor leaves it alone. Once the factory has planned the card and claimed it, its executor hands the step's task to the station: the factory's own text, with the files and tests the step needs at the plan's base. The tool returns that task. Before then it says why (not started, the planner's turn, the factory's turn, a question, a pause, a block) and when to ask again, waiting up to `wait` seconds (default 20, at most 45) for the task in the same call.
- `aidford_submit_edits(project, card, job_id, answer)` stores the chat's answer for that task. The factory reads it on its next look and runs it through the same path as an answer from a ChatGPT tab: parse, one candidate commit, sandbox tests, CI, merge and acceptance. An answer that does not parse is asked once more: `aidford_take_card` then returns the retry, with the reason at its top. An answer with something that looks like a key or token is refused.
- The card's state is read with `aidford_card` as before. While the factory holds the card's lease, the chat writes nothing on the card. The factory comments who wrote the edits once it built the candidate from them.
- Starting a card, answering its questions, retrying a blocked card and acceptance stay with the owner in Projects (see Work identities). A card the owner has not started is tagged and waits for the start.
- The factory hands this executor one card at a time. A task no chat answers within 6 hours fails with that reason, and the factory blocks the card, so a forgotten chat never holds a card for good; the owner retries it in Projects.

The station is the executor contract `aidford.executor.v1` that Browser Handoff serves for a ChatGPT tab on the owner's computer (`/v1/capabilities`, `/v1/ready`, `/v1/jobs`, `/v1/jobs/<id>`, `/v1/jobs/<id>/cancel`), so the factory drives it with its existing ChatGPT executor. It listens only on the Unix socket in `AIDFORD_MCP_STATION_SOCKET`, never on the network, and serves only the system users in `AIDFORD_MCP_STATION_PEER` (checked with `SO_PEERCRED`), so it needs no extra key. It keeps the tasks and answers of attempts in `station.sqlite` in the state directory, nothing else; ended tasks are removed after 30 days. Without `AIDFORD_MCP_STATION_SOCKET` the two tools do not exist. The station is independent of `AIDFORD_MCP_DEVICES` (MCP-113): it adds no route to the public HTTP app, keeps its own `station.sqlite` beside the relay's `devices.sqlite`, and `remote check` reports it under `station`, beside `devices`.

Service unit additions for the station: `RuntimeDirectory=<name>` and `RuntimeDirectoryMode=0755` (the socket's directory; the factory may traverse it, only this service writes it), and the socket path inside it in `AIDFORD_MCP_STATION_SOCKET`. In the factory's `adapters.json` the executor is a row of kind `ChatGPT MCP` whose endpoint is `unix:<socket path>` and whose plugin credential is empty (aidford/code `EXECUTOR-CONTRACT.md`).

## Authorization

What the two clients accept (December 2026):

| | Claude custom connector | ChatGPT custom MCP |
|---|---|---|
| OAuth with dynamic client registration (RFC 7591) | yes | yes |
| Client ID metadata documents | yes | yes, preferred |
| PKCE S256, advertised in metadata | required | required |
| Discovery | 401 with `resource_metadata`, RFC 9728, then RFC 8414 | same |
| `resource` parameter (RFC 8707) | sent | sent; token must be bound to it |
| Static bearer or API key header | yes | **no** |
| Redirect URI | `https://claude.ai/api/mcp/auth_callback` (`claude.com` later) | `https://chatgpt.com/connector/oauth/<id>`, or `.../connector_platform_oauth_redirect` with RFC 9207 |

The common denominator is OAuth 2.1 per the MCP authorization spec, with dynamic registration.

**Decision: the authorization server lives inside the MCP service; Cloudflare Access only proves the owner on the consent page.**

- The MCP Python SDK already implements every protocol endpoint (metadata, registration, authorize, token, refresh, revocation, bearer checks with resource binding). The service adds storage, a redirect allowlist and the consent decision (`oauth.py`). The whole flow is tested end to end with the SDK's own OAuth client.
- Cloudflare Access Managed OAuth could be the authorization server instead, but neither Anthropic, OpenAI nor Cloudflare documents it with these two clients, it replaces the server's own 401 discovery response, it is configured only in the dashboard and cannot be tested here. If it misbehaves with one client, nothing in this repository can fix it.
- A static bearer token would be simplest, but ChatGPT does not support it.
- No password is introduced. The owner signs in with the Access login already used for the Projects web.

Flow: the client registers itself (only the Claude and ChatGPT callbacks are accepted), sends the owner's browser to `/authorize`, which redirects to `/oauth/consent`. Cloudflare Access protects exactly that path; the service verifies the Access JWT (signature from the team certificate set, issuer, audience, expiry, owner e-mail), shows which connector and callback host ask for access, and issues a code only after the owner clicks Approve (with a CSRF token). The client exchanges the code with PKCE and calls `/mcp` with the bearer token.

Security properties:

- Owner only: no approval without a valid Access assertion for an owner e-mail and an explicit click. A missing or misconfigured Access application fails closed. The consent page shows the connector name, the callback host, the first characters of the client ID and when the client registered: a connector the owner just added registered seconds ago, so an older registration or a link someone sent is a warning sign.
- Codes and tokens are random 256-bit values stored only as SHA-256 digests. Codes are single use and live 5 minutes. Access tokens live 1 hour, refresh tokens 30 days and rotate on every use. A rotated refresh token may be retried twice within 30 seconds (the client lost the answer); after that, presenting it revokes the whole grant. Every connection ends 90 days after approval, and the owner approves again.
- Tokens are bound to the `/mcp` resource and the `aidford` scope.
- Unauthenticated input is bounded. OAuth and consent request bodies are limited to 16 KiB. Registration keeps at most 5 redirect URIs (all from the allowlist), a client name cut to 100 printable characters and nothing else of the client's metadata. At most 50 clients are kept: unused registrations expire after a day, and at the cap the oldest registration without an approved connection gives way, so registrations cannot lock the owner out. Pending authorization requests are capped at 20 per client and 200 in all (the oldest give way), `state` at 512 characters and `code_challenge` at 43 to 128 base64url characters.
- The Access certificate set is cached for 10 minutes, so a key Cloudflare removes stops being accepted.
- The listener binds to loopback only; Host and Origin headers are checked. Database work runs off the event loop, and bearer checks read without taking the write lock.
- The state directory is created owner-only (0700) and the databases are 0600. In the service unit set `StateDirectory=aidford-mcp`, `StateDirectoryMode=0700` and `UMask=0077`.

A rate limit on `/register` and `/authorize` at Cloudflare is still worth adding: the caps above bound storage, not how often a stranger can push the owner's pending request out.

Cloudflare configuration for the MCP hostname:

1. Tunnel ingress `https://<mcp-host>` to `http://127.0.0.1:<port>`.
2. A self-hosted Access application on path `/oauth/consent` only, policy: allow the owner's e-mail. Its audience tag goes to `AIDFORD_MCP_ACCESS_AUD`.
3. No Access application may cover the rest of the hostname: `/mcp`, `/.well-known/*`, `/register`, `/token`, `/authorize` and `/revoke` are called by Anthropic and OpenAI servers without a browser session. Bot and WAF rules must let their published egress ranges reach this hostname.

## JARVIS parity (MCP-109)

The JARVIS memory MCP gave every AI the owner's notes, boards and handoffs. Aidford keeps the same jobs on top of Core: notes are Core notes, cards are Core Work cards with an FSM, and the handoff is a per-project journal.

| JARVIS tool | Aidford tool | Notes |
|---|---|---|
| `memory_brief` | `aidford_brief(project)` | new: the rules note, project note, state, board summary, last handoff entry and pending changes in one call |
| `memory_session` | `aidford_session(project, chat_id)` | remote: names the chat; writes and handoffs are signed `actor / chat` |
| `memory_list` | `aidford_projects`, `aidford_memory(list)` | |
| `memory_read` | `aidford_memory(read, path, section)` | returns the version for replace |
| `memory_search` | `aidford_memory(search)` | |
| `memory_write` | `aidford_memory(write)` | create, append, replace with version; signed; refuses secrets and personal data |
| `memory_handoff` | `aidford_memory(handoff)` | appends a dated, signed entry to `<project>/HANDOFF.md` |
| `memory_changes` | `aidford_changes(project, since)` | new: Core change journal, cursor kept per signer |
| `memory_check` | `aidford_check(project)` | new: lists notes with secrets or personal data by path, line and kind, never the value |
| `task_list` | `aidford_cards`, `aidford_card(get)` | |
| `task_add` | `aidford_plan_card(create)` | planner identity; new cards start in the initial column |
| `task_set` | `aidford_plan_card(command, properties/edit)` | draft cards only |
| `task_claim` | `aidford_card(command, claim)` | executor lease on bot cards, 10 to 600 seconds, renew with `heartbeat` |
| `task_release` | `aidford_card(command, release)` | |
| `task_move` | `aidford_card(command, ...)` FSM actions | Core decides: executors move bot cards through claim, plan, submit; manual cards and archiving stay with the owner |
| claimed-card protection | lease guard | a planner or owner-key change is refused while another actor holds the lease, because it would break the lease (see below) |

Differences that remain by design: with bot and planner keys an AI cannot move or archive manual cards; with the owner key it can move cards, but no key lets it start cards, answer for the owner or accept results (see Work identities); the change journal cannot tell this service's own writes from the owner's, because both use the owner's memory principal; leases belong to the service's Work actor, so two chats of the same service share it and are told apart only by the signature.

Writes and handoffs are signed: a note write ends with a line `_— <signer>, <date time UTC>_` and a handoff entry starts with `## <date time UTC> — <signer>`. The remote server signs as `<Work actor> / <chat label>`: the label is the name `aidford_session` gave the chat, or until then a random `session-<hex>` label of that MCP session, so unnamed chats never share a signature or a change-feed cursor (a named chat keeps its cursor across sessions). The local server signs with its session id. A replace-write drops the trailing signature lines of the text it replaces, so a note ends with exactly one. Both refuse to write text that looks like a secret (tokens, bearer headers, password or key assignments) or personal data (phone numbers, e-mail addresses, coordinates, map links); the same check guards card data and planner edits. The start brief includes the rules note (`rules_note` in the policy, default `Проекты/Aidford/Правила.md`), so every chat starts with the owner's rules. `aidford_brief`, `aidford_changes` and `aidford_check` exist in both the local and the remote server. `aidford_brief` and `aidford_check` are read-only; `aidford_changes` moves the signer's cursor and `aidford_session` names the chat, so neither is marked read-only (both are non-destructive).

The lease guard is enforced by this MCP only. Core Work itself still accepts a planner comment or a human change under a live lease (and the change breaks the lease); enforcing it in Core is a separate follow-up.
