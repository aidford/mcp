# ICG persistent MCP

MCP, Runtime and the OpenAI tunnel run as three independent, supervised
non-root processes on ICG. Laptop and Kotyk are optional agents. The server
must use the same canonical Core authority, not a new notes database.

Prerequisites: tested Linux release at /opt/aidford-mcp-current with core,
mcp/aidford-mcp, lib, and bin/tunnel-client; dedicated unprivileged
aidford-mcp account; writable /var/lib/aidford-mcp; Git project checkouts
and workspace directories; explicit owner-approved /etc/aidford/mcp/authority.json
and projects.json mapping the same projects to ICG paths. Do not enable a
trusted runtime without its validated Core binding.

The HTTP bearer and OpenAI runtime credential are provisioned locally by the
authorized owner, as private credential files. Do not put keys in Git, chat,
logs or command arguments. Configure tunnel.yaml with the authorized tunnel
and the loopback HTTP target http://127.0.0.1:18591/mcp, using official
tunnel-client configuration. Keep MCP authentication enabled. Configure
the corresponding app authorization before testing tool calls.

Install units, verify with systemd-analyze verify, and start only after all
prerequisites exist. Start runtime, then HTTP MCP, then the tunnel. Confirm
doctor/readiness and actual tool discovery/calls; stop the old laptop tunnel
only after the new one passes. Test laptop offline, service restart, and
same-ID job recovery. Restart does not replay uncertain writes. If the
handover fails, retain or restore the old transport. Never change canonical
authority to an empty local fixture to make a health check pass.

The units intentionally fail closed if the owner configuration is absent.
The SDK2 HTTP sessionless option avoids transport-process initialization
affinity, but it does not authenticate distinct ChatGPT chats by itself.
