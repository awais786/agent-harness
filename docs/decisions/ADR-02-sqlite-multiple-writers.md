# ADR-02: SQLite with multiple writer processes

**Status:** Accepted
**Date:** 2026-12-09

**Decision.**
- WAL journal mode, `busy_timeout` of 5 s, `synchronous=NORMAL` (FULL for the write-ahead `EXECUTING` commit).
- Short transactions; no transaction held across an `await` on external I/O.
- Migrations: a small in-house runner, not Alembic. Migrations are numbered plain-SQL files (`0001_initial.sql`, `0002_...sql`) shipped inside the package. On startup the runner applies, in order, each file newer than the version recorded in a `schema_version` table, one transaction per file. No SQLAlchemy in core. A later PostgreSQL backend brings its own migration set.
- Storage interface defined so a PostgreSQL backend can be added. Move to PostgreSQL when several hosts need the same data or write contention shows up in tests.

**Test plan.** Three processes (agent, CLI, API) writing concurrently for 60 s: no lost writes, no `database is locked` errors.
