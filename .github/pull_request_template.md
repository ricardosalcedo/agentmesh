## What and why

<!-- What does this change, and why? Link the issue if there is one. -->

## Checklist

- [ ] `pre-commit run --all-files` passes (ruff, mypy, bandit)
- [ ] `pytest --cov` passes and coverage did not drop
- [ ] New behaviour has a test
- [ ] Protocol changes are reflected in `docs/PROTOCOL.md` and the version in `agentmesh/__init__.py`
- [ ] New skills are safe to expose by default, or default to off
