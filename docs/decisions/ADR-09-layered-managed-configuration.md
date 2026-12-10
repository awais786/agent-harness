# ADR-09: Layered, managed configuration

**Status:** Accepted 2026-12-10, amended 2026-12-10 (see "Amendment" below). Built: layers (H-30), `config_hash` (H-31), `deny_actions` (H-32).
**Date:** 2026-12-10

**Threat.**
- An agent with file tools (Claude Code, for example) can edit a `harness.yaml` that sits in the repo, and loosen its own limits.
- A developer can loosen a limit in a commit that nobody notices.
- An organization wants the same floor in every project, such as "nothing runs more than 10 actions per run" or "the security team approves", and today each project's file stands alone.
- Nothing records which configuration a run used, so a change between two runs leaves no trace.

**Decision.**
- **Four layers,** read in this order. Each layer can only tighten the layers above it:

  | Layer | Where | Who owns it |
  |---|---|---|
  | 1. Built-in floor | The code (exists today) | The harness: `default_action: deny`, `require_policy: true`, `redact_secrets: true` can't be switched off |
  | 2. Managed | A fixed system path (below) | An admin. The agent's OS user can only read it. |
  | 3. Project | `harness.yaml` in the repo | The project, changed by review (CODEOWNERS) |
  | 4. Local | `<name>.local.yaml` next to it (`harness.yaml` → `harness.local.yaml`), git-ignored, same format as the managed file | One developer, for tightening only (e.g. shorter timeouts while testing) |

- **The managed file's path is fixed and can't be redirected:**
  - macOS: `/Library/Application Support/AgentHarness/managed.yaml`
  - Linux: `/etc/agent-harness/managed.yaml`
  - Windows: `C:\ProgramData\AgentHarness\managed.yaml` (fixed: the `ProgramData` environment variable is not read)

  There is no environment variable or CLI flag to point elsewhere, because an agent can set those. Tests pass a path to `Harness.from_config(..., managed_path=...)`. The agent never calls that function; the application does.
- **What the managed file may contain (v1):**
  ```yaml
  ceilings:            # numbers no lower layer may exceed
    max_executions: 10
    max_action_calls: 50
    max_duration_seconds: 900
    approval_timeout_seconds: 600
  approvers: [security-team, alice]   # the most a project may allow
  deny_actions: ["delete_*", wire_abroad]
  ```
- **Merge rules, one per kind of setting:**
  - Ceilings: the effective value is the smallest value set in any layer. A layer that sets a larger value is an error, not silently clamped.
    - An unset project value takes the managed ceiling. Only an **explicitly** set larger value is an error: the built-in default doesn't count (a managed `approval_timeout_seconds: 200` with the project unset gives 200, not an error about the default 300). An explicit `null` (unlimited) is larger than any ceiling.
    - The local file may not set a value above what the layers above give.
  - `approvers`: if the managed file lists approvers, a project's list must be a subset of it, and the effective list is the project's list. With no managed list, the project's list stands, as today. A local list must be a subset of the project's list, and then it is the effective list.
  - `deny_actions`: the union of every layer. The project file may list them too. Each entry is a glob over action names (letters, digits, `_`, `-` and `* ? [ ] !`), matched against the whole name and case-sensitively (`fnmatchcase`). The gateway checks them on every call, **before** it asks the policy evaluator, at call time.
    - On a match the call is DENIED and recorded as a policy decision named `managed_deny` (policy names allow no `:`), so `runs inspect` shows why. The evaluator is never asked.
    - Why in the gateway: actions are registered after the config is loaded, so the globs can't be expanded into per-action policies at load time. An application may also pass its own `policy=` evaluator, which would skip a deny list kept inside `PolicyEngine`. In the gateway, no evaluator can allow a denied action.
- **Loosening fails closed.** A lower layer that would loosen a higher one stops startup. The error names the setting and both layers, and never echoes a value.
- **Every run records the configuration it used.**
  - The harness computes `config_hash`: SHA-256 of the canonical JSON of the merged settings, plus each registered policy's name and version. It is computed when a run is created, not when the config loads, because policies are registered after loading. With a custom `policy=` evaluator, the policies part is left out.
  - It is stored on the run (a new optional field of the run record, kept in its JSON `data` column, so no migration) and in the `run.started` payload, with `config_layers` (the files that were read) and `config_warnings`. ADR-03 allows these without a new schema version, since they are new optional fields.
  - `runs inspect` shows it. `config validate` does not: it can't see the policies, which are registered in application code, so any hash it printed would never match a run's.
  - `config_layers` makes a vanished managed file visible even when the merged settings happen to be identical (an empty managed file and no managed file give the same settings).
  - If two runs show different hashes, something changed in between, whether a file or a policy version.
- **A writable managed file is reported.** If the running process's user can write the managed file, the harness still starts (on a single-user laptop that's expected), and the warning is:
  - printed by `config validate`;
  - logged at startup and kept in `Harness.config_warnings`;
  - stored in each run's `run.started` payload as `config_warnings`, next to `config_hash` (H-31). That's a new optional field, allowed by ADR-03.
- **For a whole organization:** the managed file is per machine, so IT pushes the same file to every machine that runs agents, with tools it already has: MDM on laptops, config management on servers, a baked-in or read-only mounted file in containers, a read-only ConfigMap in Kubernetes. Every project on those machines then gets the same floor. The harness never fetches the file over the network: that would add a network dependency and a question of who serves the file and how it is verified, which those tools already answer.
- **Out of scope here:**
  - Different managed rules per project or team on one machine (for example, a section per project name in the managed file).
  - A central, org-wide view of runs. Each project keeps its own database; a shared view needs event export or the server.
  - Declarative (YAML) policies, so that an org can write rules beyond `deny_actions`.
  - Hooks such as `on_event`, `on_approval_requested` and `before_call`.
  - Pinning the storage path.

  Each needs its own ADR.

**Limits, stated plainly.**
- A managed file protects anything only if the agent's OS user can't write it. This is the same boundary as ADR-06.
- On a laptop where the agent, the developer and the approver are one OS user, layers 2–4 are defaults, not enforcement.
- The project file is protected by review (CODEOWNERS, branch protection) and by keeping it out of the agent's file tools, for example with a Claude Code deny rule. The harness itself can't prevent an edit.
- `config_hash` covers policy names and versions, not policy code. Changing a rule without bumping its `version` changes behavior without changing the hash, so bump the version (as ADR-05's binding hash already requires).
- The hash makes a change **visible**. It does not make one impossible.

**Tests.**
- A project ceiling above the managed ceiling: startup refused, naming the setting and both layers.
- A local file that loosens the project: refused. One that tightens it: the smaller value is used.
- A project approver who isn't in the managed list: refused.
- An action matching `deny_actions`: denied, even when a project policy allows it, and even with a custom `policy=` evaluator that allows everything. The decision is recorded as `managed_deny`, and no approval is requested even when the evaluator would ask.
- An action registered after the config was loaded and matching a glob: denied.
- No managed file: behavior is exactly as today.
- `config_hash`: identical for identical settings and policies (in any registration order); different after a ceiling, an approver, a policy version or a new policy; stored on the run and in `run.started`. A vanished managed file shows in `config_layers`.
- A managed file writable by the current user: `config validate` warns, the harness logs it, and (H-31) `run.started` carries it.
- An unset value takes the ceiling; the built-in default above a ceiling is not an error; an explicit `null` is.
- An environment variable naming another managed path: ignored.

**Amendment (2026-12-10, while building H-30).**
- No `config.warning` event: every event belongs to a run (ADR-03: `run_id`, a per-run `seq`), and a startup warning has no run. The warning is printed, logged, and carried in `run.started` instead.
- `deny_actions` is refused until H-32 enforces it, instead of being parsed earlier: a deny rule that is accepted but not enforced would fail open.
- Clarified: the local file has the managed file's format; an unset value takes the ceiling and only an explicit larger value is an error; local approvers narrow the project's list; the Windows path is fixed.

**Amendment (2026-12-10, while building H-31).** No migration: the run record already keeps its fields as JSON, so `config_hash` is a new optional field there. `config validate` doesn't show a hash (it can't see the policies). `run.started` also records `config_layers`.

**Amendment (2026-12-10, while building H-32).** The decision is named `managed_deny`, since policy names allow only letters, digits, `_` and `-`. The project file may list `deny_actions` too (added to the others). Globs are matched case-sensitively, the same on every platform.
