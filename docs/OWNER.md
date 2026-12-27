# Owner mode

For the maintainers' own setup, where an Aidford Core service holds the notes and cards of many projects. It needs the
private `aidford-core` package at `CORE_REVISION`, installed next to this one, and starts only when a policy file or
environment variable asks for it. Standalone use never needs it.

An owner-provided canonical-memory-authority.json binds each configured repository to an exact Core space and project path, registry identity and epoch. On the deployed tunnel the policy is required; missing or changed policy fails closed. Credentials remain in the existing owner connection configuration, never in the policy or job output. Legacy default-workspace memory/task tools are disabled in canonical mode. Use explicit aidford_memory, aidford_cards, aidford_card, aidford_run_task and aidford_report_task; ordinary standalone mode remains available without the owner policy. Bound jobs record card/actor/lease identity before dispatch, recheck the live lease before each step and during execution, and report observed results through Projects FSM. Generic shell jobs remain visibly unbound; a trusted owner shell is not a sandbox. Old processes must reconnect after cutover. No local note write fallback.

Canonical remote mode requires separately administrator-provisioned Work reader and actor profiles. Existing memory credentials are not Work grants. The owner policy must provide work_profiles.reader and work_profiles.actors; missing profiles fail closed. Explicit session identity is required for mutation. Do not replace an active installation until these bindings are ready.

Optional card planning: configure work_profiles.planner as {actor, profile}, pointing to a separately administrator-enrolled Core planner credential (Core server 0.4.3+). aidford_plan_card creates and edits drafts; no executor grants, no automatic approvals, no raw writes. The configured scope is enforced by Core.
