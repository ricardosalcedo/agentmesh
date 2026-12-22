# Contributing

1. `pip install -e ".[dev]"` and `pytest -q` before and after your change.
2. Keep the core dependency-free (standard library only). Optional features go behind extras.
3. Protocol changes need an update to `docs/PROTOCOL.md` and a version bump in `agentmesh/__init__.py`.
4. New built-in skills must be safe to expose by default, or default to off.
5. Security issues: please report privately instead of opening a public issue.
