# Contributing

Thanks for helping! The short version:

1. Set up: `pip install -e ".[dev]" && pre-commit install` (details in [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)).
2. Make your change with a test. `pre-commit run --all-files && pytest --cov` must pass.
3. Open a pull request and fill in the checklist. CI must be green before merge.

## Rules of the codebase

- **Minimal dependencies**: the standard library plus `cryptography`. Anything else goes behind an extra (`[llm]`).
- **Never weaken transport security**: no plain HTTP, no unpinned calls (`client.http` requires a pin).
- **Typed**: mypy runs in strict mode.
- **Small functions**: complexity is capped at 10 per function.
- **No duplication**: shared logic gets one helper (CI fails on 6+ duplicated lines).
- **Secure by default**: new skills must be safe to expose, or default to off.
  Treat everything from the network as untrusted.
- **Protocol changes** update [docs/PROTOCOL.md](docs/PROTOCOL.md) and `PROTOCOL_VERSION`.
- **Suppressions** are per-line, name the rule, and explain why (see DEVELOPMENT.md).

## Security issues

Please report privately, as described in [SECURITY.md](SECURITY.md).
