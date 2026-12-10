# PyPI readiness for agentic-harness-core (short design)

**Intent.** Publish `agentic-harness-core` on PyPI as a library any team can install to put a harness around its own agents. A stranger meets it on its PyPI page, with no one to ask.

**Promise of the first release:** a single-machine library that states its limits clearly (chosen 2026-12-10).

## Goals
- The PyPI page is correct, standalone and tested: what it is, install, one working example, limits, links.
- The wheel ships the license.
- The names users need import from the top-level package, so internal paths are not part of the public API.
- The version is set in one place.

## Non-goals
- Several machines sharing one harness (a shared store, remote approvals).
- Connectors (MCP is #32, separate work).
- Python below 3.12, or a sync API.
- Actually publishing (the release, #38, comes after the agents trial).

## Anti-goals
- A PyPI page that promises more than the library does, or hides the limits.
- Breaking the existing import paths (`agentic_harness_core.core.models` keeps working).

## Approaches
- **A. A separate PyPI page in `harness/README.md` (chosen).** Written for installers; its example is run by the README test. Two READMEs, for two readers.
- B. Move the package to the repo root so the main README is the PyPI page: every path, CI step and test changes, and the links still need rewriting.
- C. Generate the PyPI page from the main README at release, with a CI check: tooling to maintain, and the result reads like a repo README.

Chosen by Claude when asked for its view: A serves both readers with the least churn.

## Decisions
- `harness/README.md`, rewritten:
  - a one-paragraph pitch;
  - `pip install agentic-harness-core` (with a note that until the release it installs from GitHub);
  - the flight example and its output, tested by `test_readme.py`;
  - a **Limits** section: one machine (one SQLite file); approvals through the CLI by the OS user, with no notifications; the agent must run as a different OS user from the approvers (ADR-06); Python 3.12+; async API;
  - absolute GitHub links to the guide, the ADRs and the issues.
- The main README gets the same Limits section, briefly.
- `harness/LICENSE`: a copy of the root `LICENSE`, declared with `license-files` in `pyproject.toml` (uv_build doesn't pick it up on its own).
- Top-level exports added to `agentic_harness_core`: `Policy`, `ArgumentLimit`, `PolicyOutcome`, `StaticPolicy`, `PolicyVerdict`, the exceptions a user catches when loading a config (`ConfigError`), and `Secret` and `GatewayResult`, which the docs and examples use (builder's call). The README, the guide and the examples import from the top level.
- `__version__` comes from `importlib.metadata.version("agentic-harness-core")`; `pyproject.toml` is the only place the version is written.
- One GitHub issue and one PR.

## Left to the builder
- The exact wording of the PyPI page.
- Whether any other name deserves a top-level export, as long as the list stays short and every name in it is used in the docs.
- A test that the built wheel contains `LICENSE` and that `__version__` matches the metadata.
