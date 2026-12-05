# Runtime recovery (ARC-05)

A job ID and its command digest identify one immutable intent. Repeating an ID
with the same arguments returns its existing state; conflicting arguments
are rejected. A queued intent remains queued if the external host is offline,
and may be cancelled durably even when no worker is running.

A worker claims the intent and records its PID in one SQLite transaction.
Only the actual claiming worker's observed exit is immediate crash evidence.
The Windows virtual-environment launcher can have a different PID; its
exit alone does not prove the worker stopped. Loss of the worker heartbeat
beyond 45 seconds is a conservative uncertainty signal, not proof of death.

An interrupted running intent becomes durably unknown, with an execution
barrier for subsequent jobs in that workspace. It is never silently
resubmitted. Late worker writes cannot overwrite its terminal receipt.
Other already-running explicit parallel jobs are not retroactively cancelled.
A subprocess may outlive a killed worker; its effects must be reconciled.

After an operator independently verifies that all processes for the uncertain
job stopped and inspects partial effects, record that evidence locally:

    python -m aidford_mcp.gateway acknowledge-uncertain <existing-gateway-jobs-directory> <job-id> "<evidence>"

This does not mark the old job successful, replay it, or kill a process.
It releases only that job's barrier; all other unresolved barriers remain.
There is intentionally no remote MCP action to acknowledge uncertainty.
Existing databases are migrated additively on Runtime initialization. Old
historical unknown receipts are not retroactively classified as active barriers.
