# Tunnel ownership and isolated handover

One tunnel ID may have only one active owner. Two hosts polling the same ID
are not a failover protocol: calls and job-status requests can reach
different runtimes and separate job stores. The existing laptop tunnel is
reserved for the laptop until the owner explicitly approves a different
deployment. Never test a second host with that ID.

Install tunnel_guard.py as root-owned /usr/local/libexec/aidford-mcp-tunnel-guard
(mode 0755), install 30-tunnel-ownership.conf in the tunnel unit drop-in
directory, and install PyYAML for /usr/bin/python3. The owner provisions
/etc/aidford/mcp/tunnel-ownership.json (root:aidford-mcp 0640), schema:

    {"schema":1,"host":"icg-micro-2","reserved_fingerprints":["<full SHA-256 of laptop tunnel ID>"],"approved_fingerprint":null}

Fingerprints are SHA-256 of the exact tunnel ID, not of any secret.
Set approved_fingerprint only for a distinct independently provisioned
server tunnel after explicit owner approval. Keep the original laptop
fingerprint reserved even after approval. The guard rejects duplicate YAML
keys, unapproved IDs, other hosts, overrides and non-loopback MCP targets.
It is an ExecCondition, not an automatic registration tool.

Server runtime, HTTP MCP and tunnel remain stopped and disabled while
developing. Test the guard directly under the service account; do not
start the production tunnel during preparation. Existing sessions stay
on their laptop endpoint. A future server connector must be independently
identified and separately accepted; no silent routing/fallback. The host
target and durable job receipt must remain tied to the same execution
environment. Core remains the common authority.
