# Development

## Setup

```bash
git clone https://github.com/ricardosalcedo/agentmesh && cd agentmesh
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pre-commit install          # run the same checks before every commit
```

## Checks

Every check that CI runs also runs locally, with the same configuration from
`pyproject.toml`:

| Goal | Tool | Command |
|---|---|---|
| Correct, idiomatic code | Ruff (pycodestyle, pyflakes, bugbear, pyupgrade, simplify, pylint rules) | `ruff check .` |
| Consistent formatting | Ruff formatter | `ruff format --check .` |
| Clean, simple functions | Ruff McCabe complexity (max 10 per function) | included in `ruff check` |
| Type safety | mypy `--strict` | `mypy` |
| No copy-paste (DRY) | Pylint duplicate-code (6+ similar lines fail) | `pylint agentmesh tests` |
| Secure code | Bandit + Ruff `S` rules | `bandit -c pyproject.toml -r agentmesh` |
| Safe dependencies | pip-audit | `pip-audit --skip-editable` |
| Working code | pytest, 75% coverage minimum, including node subprocesses | `pytest --cov` |

Run everything at once:

```bash
pre-commit run --all-files && pytest --cov
```

### Suppressing a finding

Fix the code when you can. When a finding is a deliberate design choice, suppress
it **on that line only**, with the rule id, and explain why in a comment just
above it, for example:

```python
# The command comes from the owner's own config, never from the peer.
proc = subprocess.run(  # noqa: S603  # nosec B603
```

Never disable a rule for a whole file or the whole project without discussing it
in the pull request.

## CI pipeline

```mermaid
flowchart LR
    pr(["push / pull request"]) --> quality & security & test & codeql & deps
    quality["quality<br/>ruff · format · mypy · DRY"]
    security["security<br/>bandit · pip-audit"]
    test["test matrix<br/>Ubuntu + macOS<br/>Python 3.10 – 3.13<br/>coverage ≥ 75%"]
    codeql["CodeQL<br/>security-extended"]
    deps["dependency review<br/>(pull requests only)"]
    quality & security & test --> build["build<br/>wheel + sdist · twine check<br/>install smoke test"]
```

| Workflow | When | What |
|---|---|---|
| `ci.yml` | every push to `main` and every pull request | quality, security, test matrix (8 jobs), build |
| `codeql.yml` | push, pull request, weekly | GitHub's semantic security analysis of the Python code and the workflows |
| `dependency-review.yml` | pull requests | fails if a change adds a dependency with a moderate-or-worse known vulnerability |
| Dependabot | weekly | grouped update PRs for Python packages and GitHub Actions |

To make these checks mandatory, turn on branch protection for `main` in the
repository settings and require the `CI` jobs and `CodeQL`.

## Tests

- `tests/test_units.py`: fast, in-process, no network.
- `tests/test_mesh.py`: end to end. Each test starts real nodes as subprocesses,
  each with its own `AGENTMESH_HOME` and port, and drives them through the CLI.
  LLM skills are disabled with `AGENTMESH_DISABLE_LLM=1`, so tests never call an API.

Coverage includes the node subprocesses (`patch = ["subprocess"]` in
`pyproject.toml`). Nodes stop on SIGTERM cleanly, so their coverage is saved.

## Releasing

1. Bump `version` in `pyproject.toml` and `__version__` in `agentmesh/__init__.py`
   (and `PROTOCOL_VERSION` if the wire format changed).
2. Merge to `main` with green CI.
3. Tag `vX.Y.Z`; the `build` job's `dist` artifact is the release package.
