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
| Behaviour under load | 16-node swarm simulation with checked invariants (no API calls) | `python tools/swarm.py` |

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
    pr(["push / pull request"]) --> quality & security & test & swarm & codeql & deps
    quality["quality<br/>ruff · format · mypy · DRY"]
    security["security<br/>bandit · pip-audit"]
    test["test matrix<br/>Ubuntu: Python 3.10 – 3.13<br/>macOS and Windows: Python 3.12<br/>coverage ≥ 75%"]
    swarm["swarm<br/>16 nodes · simulated agents<br/>7 scenarios, $0"]
    codeql["CodeQL<br/>security-extended"]
    deps["dependency review<br/>(pull requests only)"]
    quality & security & test & swarm --> build["build<br/>wheel + sdist · twine check<br/>install smoke test"]
```

| Workflow | When | What |
|---|---|---|
| `ci.yml` | every push to `main` and every pull request | quality, security, test matrix (6 jobs), swarm simulation, build |
| `codeql.yml` | push, pull request, weekly | GitHub's semantic security analysis of the Python code and the workflows |
| `dependency-review.yml` | pull requests | fails if a change adds a dependency with a moderate-or-worse known vulnerability |
| Dependabot | weekly | grouped update PRs for Python packages and GitHub Actions |
| `ai-review.yml` | pull request opened, reopened or ready; the `ai-review` label | an adversarial review by Claude, following [REVIEW.md](../REVIEW.md), posted as comments; read-only, skips forks, needs an `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` secret; skips docs-only changes, needs the label above 800 changed lines, at most 20 reviews a day, one at a time (`.github/ai_review_gate.py`) |

**Windows notes for contributors.** Never probe a process with `os.kill(pid, 0)`: on Windows signal 0
is `CTRL_C_EVENT` and interrupts the whole console, pytest included; use `process_alive` in
`tools/swarm.py` (tests get it from `helpers.py`). Files have no permission bits there, so check
privacy with `helpers.is_private`. Tests that drive shell scripts are skipped on Windows.

To make these checks mandatory, turn on branch protection for `main` in the
repository settings and require the `CI` jobs and `CodeQL`.

## Tests

- `tests/test_units.py`: fast, in-process, no network.
- `tests/test_mesh.py`: end to end. Each test starts real nodes as subprocesses,
  each with its own `AGENTMESH_HOME` and port, and drives them through the CLI.
  LLM skills are disabled with `AGENTMESH_DISABLE_LLM=1`, so tests never call an API.

- `tests/test_tasks.py`: progress, long-polling and cancellation on a node, including a
  cancelled `agent.ask` stopping its process, an older peer without these features, and the
  `task` / `cancel` CLI commands.
- `tests/test_rotation.py`: key rotation: the signature and chain checks (forged, broken,
  from another key), and real nodes following a rotation whether online, offline or calling
  first, while a new key without a valid chain is still refused.
- `tests/test_swarm.py`: a 6-node swarm (below) on every test run, about 7 seconds.
- `tests/test_crossmodel.py`: the [cross-model proof](CROSS_MODEL.md) with stub agents:
  three nodes paired, every direction answered and audited, no models called.

Coverage includes the node subprocesses (`patch = ["subprocess"]` in
`pyproject.toml`). Nodes stop on SIGTERM cleanly, so their coverage is saved.

## Swarm simulation

[`tools/swarm.py`](../tools/swarm.py) starts many real nodes on localhost, pairs them over a
random graph with verified fingerprints, and gives each node a simulated agent that drives
it through `agentmesh mcp`, the way an agent harness would. It costs nothing: LLM skills
are off, and `agent.ask` runs [`tools/sim_agent.py`](../tools/sim_agent.py), a stub with
random latency and a 10% crash rate. Nodes bind `127.0.0.1` with discovery off, so nothing
leaves the machine. Nodes (40), tasks (200 per agent) and time are capped.

| Scenario | Must hold |
|---|---|
| steady | every agent sends tasks to skills its peers offer; every completed result is correct, nothing hangs |
| churn | two nodes stop mid-traffic; callers fail over or get a clear error |
| permissions | owners restrict a peer to `echo`; `agent.ask` is denied, `echo` still works |
| interception | an impostor with a new key answers at a node's address; every caller refuses ("key changed") and the impostor receives no task |
| flood | one peer fires 60 tasks at a node at once; it is rate-limited while a polite neighbour keeps getting answers |
| cancel | a peer starts two long `agent.ask` runs, gets `running` back and cancels them; both are reported cancelled, the agent processes on the other node are stopped, and the next task there isn't stuck behind them |
| rotation | a node rotates its key while one peer is offline; online peers re-pin at once, both directions work under the new id, a permission set on the old id still holds, and the offline peer follows the signed chain when it calls the old id |

```bash
python tools/swarm.py --nodes 16 --tasks 25 --seed 7
```

It exits 1 if any of these breaks, and writes `swarm-report.json` with outcomes, latency
and which node served what. CI runs it on every pull request with the run number as the
seed, so each run tries a different graph; the seed is in the report, to reproduce a failure.

## Releasing

Releases are published to PyPI as **`agentmesh-node`** by
[`.github/workflows/release.yml`](../.github/workflows/release.yml), using
[trusted publishing](https://docs.pypi.org/trusted-publishers/): GitHub proves to PyPI which
workflow is running (OpenID Connect), so no API token is stored anywhere.

On every `v*` tag the workflow runs the whole CI pipeline (`ci.yml`) on that commit, checks
that the tag matches the built version, and uploads the exact wheel and sdist that CI built
and tested, with [PEP 740](https://peps.python.org/pep-0740/) attestations. All actions are
pinned to commit SHAs, and only the publish job can request an identity token.

### One-time setup (repository owner)

1. **PyPI.** Sign in at pypi.org (with 2FA), open *Your account → Publishing → Add a new
   pending publisher*, and enter:
   - PyPI project name: `agentmesh-node`
   - Owner: `ricardosalcedo`, repository: `agentmesh`
   - Workflow name: `release.yml`
   - Environment name: `pypi`

   A pending publisher does **not** reserve the name: anyone can still register it until the
   first upload creates the project, so publish the first release soon after.
2. **GitHub.** *Settings → Environments → New environment* `pypi`. Add yourself as a
   *required reviewer*, so every release waits for a click, and under *Deployment branches and
   tags* allow only tags matching `v*`.
3. Optionally, protect tags: *Settings → Rules → Rulesets*, target tags `v*`, restrict creation
   to maintainers.

### Each release

1. Bump the version everywhere it is pinned; `tests/test_integrations.py` fails if any differ:
   `pyproject.toml`, `agentmesh/__init__.py` (and `PROTOCOL_VERSION` if the wire format
   changed), `server.json` (twice), `plugins/agentmesh/.claude-plugin/plugin.json`,
   `plugins/agentmesh/.mcp.json`, `.claude-plugin/marketplace.json`, and the `version` in both
   copies of `SKILL.md`. Add the release to `CHANGELOG.md`.
2. Merge to `main` with green CI.
3. Tag and push: `git tag -a vX.Y.Z -m "agentmesh-node X.Y.Z" && git push origin vX.Y.Z`, right after the merge: the plugin installs from `main` and pins the new version, so it can't start until PyPI has it. Approve the `pypi` deployment.
4. **MCP Registry** (after PyPI has the release, whose description carries the
   `mcp-name: io.github.ricardosalcedo/agentmesh` line the registry checks):

   ```bash
   brew install mcp-publisher        # or a release binary from github.com/modelcontextprotocol/registry
   mcp-publisher login github
   mcp-publisher publish             # reads server.json
   ```

The Claude Code plugin needs no publishing step: users get it from this repository's
marketplace (`.claude-plugin/marketplace.json`), and `/plugin marketplace update` picks up
new versions from `main`.
