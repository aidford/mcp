# Remote owner MCP (MCP-108, MCP-109, MCP-114)

Aidford MCP normally runs on the owner's laptop over stdio. Remote mode runs it on the Core host instead, so Claude (web, desktop and phone apps) and ChatGPT can use the owner's project memory and cards while the laptop is off.

## Shape

```
Claude / ChatGPT servers
  -> https://<mcp-host>/mcp            public hostname on Cloudflare
  -> Cloudflare tunnel connector       on the Core host
  -> 127.0.0.1:<port>                  aidford-mcp remote serve (loopback only)
  -> Core loopback API                 notes (memory) and Work (cards)
```

Remote mode exposes Core tools only: projects, notes, handoffs, cards and planning. There is no repository, shell, job runtime or browser on the server, so a leaked token can at most read and write the owner's notes and do in Core what the identities Core grants to this service can do; with the owner's own Work key (below) that is what the owner can do in Projects. The one opt-in exception is `AIDFORD_MCP_DEVICES=on`: the owner's own enrolled devices attach over an outbound long-poll and serve `laptop_*` tools to the owner's connections; see [Owner devices](DEVICE.md) for what that adds to a leaked token. With the factory station (below), a leaked token can also answer the factory's tasks for ChatGPT; such an answer is code that still passes the factory's own checks (scope, tests, CI, acceptance) before it reaches a main branch.

Start it with `aidford-mcp remote serve`. It is configured entirely by environment variables, so the service unit holds no secret:

| Variable | Meaning |
|---|---|
| `AIDFORD_MCP_POLICY` | Core-only authority policy: the canonical policy format with projects as `{space, path}` (no `repo`; the map may be empty), plus `owner_connection`, `owner_binding`, `connection_id`, `server_authority` and `work_profiles` as in laptop canonical mode. Optional: `discover` (default `true`), `exclude`, `inbox` and `home_space` (MCP-114), and `rules_note` |
| `AIDFORD_MCP_ACTOR` | Work actor of this service, a key of `work_profiles.actors` and the actor of that Core credential (optional; without it card actions fail closed) |
| `AIDFORD_MCP_PUBLIC_URL` | `https://<mcp-host>`; the MCP endpoint is this plus `/mcp` |
| `AIDFORD_MCP_PORT` | loopback port, default 18531 |
| `AIDFORD_MCP_STATE` | owner-only directory for the OAuth database (`oauth.sqlite`) |
| `AIDFORD_MCP_ACCESS_TEAM` | `https://<team>.cloudflareaccess.com` |
| `AIDFORD_MCP_ACCESS_AUD` | audience tag of the Access application on the consent path |
| `AIDFORD_MCP_OWNER_EMAILS` | comma-separated e-mail(s) allowed to approve connections |
| `AIDFORD_MCP_OAUTH_REDIRECTS` | optional override of the redirect allowlist; add the literal `http://127.0.0.1:*/mcp/oauth/callback` to allow Freebuff Desktop's ephemeral loopback port (1024–65535). All existing callbacks must stay listed. |
| `AIDFORD_MCP_DEVICES` | `on` to let the owner's enrolled devices attach (MCP-113, [Owner devices](DEVICE.md)); default off |
| `AIDFORD_MCP_STATION_SOCKET` | optional: absolute path of the factory station's Unix socket (MCP-112), in a directory only this service may write, for example its systemd runtime directory |
| `AIDFORD_MCP_STATION_PEER` | with the socket: the system user(s) of the factory service allowed to use it, comma-separated |

`aidford-mcp remote check` validates the policy, the Core authority pin, the Work profiles and the Access certificate endpoint and prints a report without secrets. `remote grants` lists approved connections; `remote revoke <grant|all>` ends them. `remote devices`, `remote device-revoke <id|name|all>` and `remote device-audit [rows]` do the same for devices.

### Work identities

Each Work profile is a file `{"endpoint", "credential"}` readable only by the service. `work_profiles` takes one of two shapes:

- Separate keys: `reader` is a read-only key, each `actors` entry is the path of a bot executor key (`"<actor>": "<path>"`), and the optional `planner` is `{actor, profile}` with a Core planner key.
- The owner's own key (MCP-111): one human Work credential of the owner serves all three, so no extra key is issued: `"reader": "<path>"`, `"actors": {"<actor>": {"profile": "<path>", "role": "human"}}` and `"planner": {"actor": "<actor>", "profile": "<path>", "role": "human"}`.

Core grants a human key everything the owner can do in Projects, and since MCP-114 this service passes that on: the owner's own connections have the owner's full access (the owner's decision of 7 December 2026). With the owner key a chat takes every card action Core allows a human (edit, comment, properties, checklists, links, order, move, start, answer, verify, reject, accept, pause, resume, retry, cancel, reopen, hand over, take back, trash, restore, merges), creates cards in any column, creates projects, changes a project's workflow and settings and sends the autopilot the owner's commands. Core checks each action exactly as for Projects: the human key's actor is the one Projects uses, so Core cannot tell the two apart, and the card history names the chat only through the signed comments. Two guards stay in this service: a change to a card another actor holds the lease of waits for that lease to end (it would break it), except `pause` and `cancel`, which stop that executor on purpose; and there are no execution jobs (they need a bot key). The instructions tell a chat to take the owner's decisions (start, answers, acceptance, approval, trash, settings) only when the owner asks for them in that chat. Key values (Core «Ключи») are not served at all. `remote check` reports the actor's role (`bot` or `human`) and `owner_access`. The key file must stay readable only by the service user.

## Projects from Core, new projects and the common inbox (MCP-114)

**Projects.** The policy's `projects` map is no longer the whole list. The server also serves every project the Work reader key reaches in Core: Core's Work `catalog` for that key, which for the owner's key is its explicit `work_projects` plus every project space the owner owns (`work_owned_projects`). A project created in Projects or with `aidford_project_create` is served at once: `aidford_projects` reads the catalog again after 60 seconds, and an unknown name reads it again at most every 5 seconds. No policy edit or restart is needed. A found project is named by its folder; when that name is taken by a policy project or appears in more than one space, it gets the first 8 characters of its space ID (`Name · 1a2b3c4d`). The safety checks are unchanged: the Core authority stays pinned, the policy digest and owner connection are checked on every call, a found project is a `{space, path}` that Core itself listed, and Core checks each call. `"exclude": ["Проекты/<folder>", ...]` keeps folders out of the catalog in every space (case-insensitive), for projects a chat on a cloud model must never see; the policy's own projects stay. `"discover": false` goes back to the policy's projects only. Set `exclude` before the owner's key reaches more folders: a Core change that opens the whole vault to the owner's key (PRJ-123) puts every project of the vault into the catalog, and so into this server.

Notes of a found project go through the memory key, as before. That key reaches a fixed set of spaces (on the owner's server, the main vault), so a project in its own space (a project created through Work) has cards here but no notes: `aidford_projects` marks it `"notes": "unreachable"`, `aidford_brief` shows its board without notes, and the note tools say why. Opening those spaces' notes needs a Core change (an owner grant for the notes of owned project spaces).

The rules note (`rules_note`, default `Проекты/Aidford/Правила.md`) is read from the memory key's own space when it is in no served project: `home_space` in the policy, else the one space all policy projects share.

**New projects.** `aidford_project_create(title, command_id)` calls Core `project_create` with the owner's key: a new project in its own Core space, owned by the owner, with a board, shown in Projects. The same `command_id` returns the same project.

**The common inbox.** A card without a clear project goes to `aidford_inbox(title, command_id, description, mode)`: the project «Входящие» in its own space, created by the first call (Core `project_create` with one fixed command ID, so concurrent first calls get the same space). Projects shows its cards in «Входящие» with every other project's inbox cards. Why this shape: it is Core-native (an owned project space, the shape `project_create` makes), the owner's key reaches it through `work_owned_projects` with no change to any credential, Projects needs no change, and it belongs to the owner alone. A folder in the main vault instead would need an administrator to add it to the key's explicit `work_projects`. `inbox` in the policy names another served project as the inbox instead.

**Moving a card.** `aidford_move_card(project, path, version, to_project, command_id)`: Core has no move between spaces, so the server copies the card into the target project with Core `snapshot_create` (title, description, checklist, tags, fields, priority, dates and assignee; it starts in the target's first column, and a not-started autopilot card is handed over again) and archives the original with a signed comment naming the copy; the copy says where it came from. Comments, history, links and attachments stay with the original. A card the autopilot runs or another actor leases is refused. Every step has its own ID derived from `command_id`, so a retry finishes an interrupted move without doing anything twice.

**The autopilot buttons and settings.** `aidford_card_flow(project, path, step, version, command_id)` does what the card's autopilot buttons in Projects do, with the same checks: `hand_over` («Отдать автопилоту»), `start` («Запустить»: the owner's start and the move to the queue), `approve` («Одобрить план»: the owner's comment with the plan's approval mark, for a card tagged only-with-the-owner or a plan a board asked approval for) and `take_back` («Вернуть в ручные»). `aidford_project_settings` reads the workflow and settings and changes them (Core `set_workflow` and `settings`). `aidford_autopilot_feed` and `aidford_autopilot_command` read the autopilot feed and send a board the owner's commands (Core `/v1/autopilot`). These tools exist only when the server's actor is the owner's own key.

## ChatGPT takes a card and does it (MCP-112)

The owner tells ChatGPT, in any chat with this connector, "take card CODE-123 and do it". The chat becomes one more executor of the Aidford factory (aidford/code), and the factory stays the only way into a project's main branch:

```
ChatGPT chat --aidford_take_card / aidford_submit_edits--> this service --station.sqlite--
Aidford factory --executor contract /v1 over a Unix socket (only the factory's user)--> the same station
Core Work: the card, its tag chatgpt-mcp, the factory's lease, comments and history
```

- `aidford_take_card(project, card, wait)` names the card by its key in the title (`CODE-123`), its ID or its path. It tags a bot card `chatgpt-mcp` with the owner's Work key and signs a comment that ChatGPT takes it. The factory's routing gives such a card to its "ChatGPT MCP" executor only, and every other executor leaves it alone. Once the factory has planned the card and claimed it, its executor hands the step's task to the station: the factory's own text, with the files and tests the step needs at the plan's base. The tool returns that task. Before then it says why (not started, the planner's turn, the factory's turn, a question, a pause, a block) and when to ask again, waiting up to `wait` seconds (default 20, at most 45) for the task in the same call.
- `aidford_submit_edits(project, card, job_id, answer)` stores the chat's answer for that task. The factory reads it on its next look and runs it through the same path as an answer from a ChatGPT tab: parse, one candidate commit, sandbox tests, CI, merge and acceptance. An answer that does not parse is asked once more: `aidford_take_card` then returns the retry, with the reason at its top. An answer with something that looks like a key or token is refused.
- `aidford_try_edits(project, card, answer, wait)` (CODE-194) lets the chat test a draft before it answers. The station keeps the draft; the factory reads the waiting drafts (`GET /v1/trials`), runs the card's acceptance tests on one in a free slot and posts the result (`POST /v1/trials/<id>`): which tests failed, the line where each stopped and the assertion lines. It spends nothing of the card's attempts and never runs the same draft twice; a draft the factory has not tested within 30 minutes fails with why. It works only while a ChatGPT attempt of the factory holds the card, so a factory workstation tab with this connector can use it too. ChatGPT reads the tool list when the connector is created or refreshed: refresh it once after this tool appears.
- `aidford_read_file(project, card, path, start_line, wait)` (CODE-201) lets the chat read any file or folder of the card's repository at the plan's base: a file the step's task does not show but must change too, or one it needs for exact SEARCH text. The factory takes edits beside the plan's files, except tests, build and dependency files and the owner's paths. The station keeps the request; the factory reads the waiting requests (`GET /v1/reads`), serves each in a free moment and posts the file, the folder's entries or why not (`POST /v1/reads/<id>`). A long file comes back in parts of about 40,000 characters (`start_line`, `next_line`); a served file is read in parts without asking the factory again. Paths only the owner may touch (CI, deploy, keys, the factory's own code) are not served. A request the factory has not served within 10 minutes fails with why. Read-only, like a trial; it works only while a ChatGPT attempt of the factory holds the card.
- `aidford_report_plan(project, card, job_id, problem)` (CODE-208) ends the task with a report instead of an answer, when the card's plan cannot be done as it stands: an acceptance test asserts what the code never does and should not do, or a file, name or policy the plan relies on does not exist. `problem` says what is wrong and where, at least 40 characters. The task fails with `Plan disputed by the executor: ` and those words; the factory parks the card and its planner returns it to the brain with them (at most twice per card brief, then the owner). Not for a draft that still fails.
- The card's state is read with `aidford_card` as before. While the factory holds the card's lease, the chat writes nothing on the card. The factory comments who wrote the edits once it built the candidate from them.
- Starting a card, answering its questions, retrying a blocked card and acceptance are the owner's decisions: in Projects, or in a chat when the owner asks for them there (see Work identities). A card the owner has not started is tagged and waits for the start.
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

## The owner's vault (MCP-115)

`aidford_memory` takes one more project name, `vault`: the owner's notes outside projects (for example `Знания/…`), anywhere in the memory key's own space (`home_space` in the policy, else the one space all policy projects share; with neither, `vault` is refused with that reason). It is no new key or grant: the memory key already reaches that space, and the owner's other assistants read and write it with his access. `vault` takes `read`, `search` and `write` (the same trusted check, signature and secret and personal-data guard as project notes). `list`, `brief` and `handoff`, cards, the change feed and `aidford_check` stay project-only, and `vault` refuses them with a clear message: listing the whole vault is too heavy, so notes are found with `search`, which is Core's full-text index of the space (every term, whole words) over its first 50 hits.

- Project notes stay bound to their project: a `Проекты/<folder>/…` path under `vault` is refused with the project name to use, and a project still reaches only its own folder, so the policy's `exclude` keeps working.
- Folders closed to AI are refused in every operation and left out of search: the top-level `System` folder (and the other hidden system folders Core never serves), `Ключи`, and a `Ключница` folder or note at any depth, as Core's vault API closes it.
- `aidford_projects` lists `vault` after the projects with its meaning (or why it is unavailable), and `aidford_session` accepts it so a chat working in the vault can name itself. The name is reserved: a policy project named `vault` is refused, and a Core folder of that name is served as `vault · <space ID prefix>`.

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
| `task_add` | `aidford_plan_card(create)`, `aidford_inbox` | a planner key creates drafts in the initial column, the owner key any card; `aidford_inbox` when the project is not clear |
| `task_set` | `aidford_plan_card(command, properties/edit)` | a planner key: draft cards only |
| `task_claim` | `aidford_card(command, claim)` | executor lease on bot cards, 10 to 600 seconds, renew with `heartbeat` |
| `task_release` | `aidford_card(command, release)` | |
| `task_move` | `aidford_card(command, ...)` FSM actions, `aidford_move_card` | Core decides: executors move bot cards through claim, plan, submit; manual cards and archiving need the owner key; `aidford_move_card` moves a card to another project |
| claimed-card protection | lease guard | a planner or owner-key change is refused while another actor holds the lease, because it would break the lease (see below) |

Differences that remain by design: with bot and planner keys an AI cannot move or archive manual cards; with the owner key it has the owner's Projects surface (see Work identities); the change journal cannot tell this service's own writes from the owner's, because both use the owner's memory principal; leases belong to the service's Work actor, so two chats of the same service share it and are told apart only by the signature.

Writes and handoffs are signed: a note write ends with a line `_— <signer>, <date time UTC>_` and a handoff entry starts with `## <date time UTC> — <signer>`. The remote server signs as `<Work actor> / <chat label>`: the label is the name `aidford_session` gave the chat, or until then a random `session-<hex>` label of that MCP session, so unnamed chats never share a signature or a change-feed cursor (a named chat keeps its cursor across sessions). The local server signs with its session id. A replace-write drops the trailing signature lines of the text it replaces, so a note ends with exactly one. Both refuse to write text that looks like a secret (tokens, bearer headers, password or key assignments) or personal data (phone numbers, e-mail addresses, coordinates, map links); the same check guards card data and planner edits. The start brief includes the rules note (`rules_note` in the policy, default `Проекты/Aidford/Правила.md`), so every chat starts with the owner's rules. `aidford_brief`, `aidford_changes` and `aidford_check` exist in both the local and the remote server. `aidford_brief` and `aidford_check` are read-only; `aidford_changes` moves the signer's cursor and `aidford_session` names the chat, so neither is marked read-only (both are non-destructive).

The lease guard is enforced by this MCP only. Core Work itself still accepts a planner comment or a human change under a live lease (and the change breaks the lease); enforcing it in Core is a separate follow-up.
