# ADR-03: Event schema v1

**Status:** Accepted
**Date:** 2026-12-09

**Decision.** Every event has:

```json
{
  "event_id": "uuid",
  "seq": 42,
  "schema_version": 1,
  "type": "action.approved",
  "timestamp": "2026-12-09T00:00:00Z",
  "run_id": "uuid",
  "agent_id": "demo-agent",
  "action_execution_id": "uuid",
  "correlation_id": "uuid",
  "actor": {"kind": "human", "id": "awais", "channel": "cli"},
  "payload": {}
}
```

- `seq` is monotonic per run, assigned in the same transaction as the event. It is used for SSE `Last-Event-ID` resume.
- Payloads never contain secret values (ADR-05).
- The full event type list is in the harness spec, FR-11. Every management command has its own event type.
- Schema changes: new optional fields → same version; anything else → `schema_version + 1`, with the API serving both for one release.
