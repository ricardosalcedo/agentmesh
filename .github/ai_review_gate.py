"""Decide whether the AI review should run, to keep its cost under control.

Run by .github/workflows/ai-review.yml before the review. It writes `run=true` or
`run=false` to $GITHUB_OUTPUT and explains a skip in a workflow notice.

Rules, in order:
1. Docs only: a pull request that changes only documentation or images is not reviewed.
2. Size: a pull request with more than MAX_LINES changed lines (outside docs) is reviewed
   only when someone adds the review label; the job says so in one comment. A change to
   security-sensitive code is always reviewed, so padding can't hide it.
3. Daily cap: at most DAILY_CAP reviews start per UTC day, counting every review that ran.
4. One at a time: if another review is running, wait for it (up to WAIT_SECONDS).

Adding the label skips rules 1 and 2, never 3. Standard library only. The workflow runs
this file as it is on the base branch, never the pull request's copy.
"""

from __future__ import annotations

import fnmatch
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone

API = "https://api.github.com"
MARKER = "<!-- ai-review-size-notice -->"
DOC_EXTENSIONS = (".md", ".png", ".svg", ".gif", ".jpg", ".jpeg")
DOC_NAMES = ("LICENSE", "llms.txt")
# Instructions that reviewers or agents follow, and CI itself: never treated as docs.
ALWAYS_REVIEW = (
    "REVIEW.md",
    "SECURITY.md",
    "AGENTS.md",
    "CLAUDE.md",
    "*/CLAUDE.md",
    ".claude/*",
    "plugins/*",
    "skills/*",
    ".claude-plugin/*",
    ".github/*",
)
# Security-sensitive code (see REVIEW.md): a change here is reviewed whatever its size.
SENSITIVE = (
    "agentmesh/server.py",
    "agentmesh/client.py",
    "agentmesh/identity.py",
    "agentmesh/invites.py",
    "agentmesh/rotation.py",
    "agentmesh/discovery.py",
    "agentmesh/mcp.py",
    ".github/*",
)


def matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(path, p) for p in patterns)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def api(path: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method)  # noqa: S310 - fixed https host
    req.add_header("Authorization", f"Bearer {env('GH_TOKEN')}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
        return json.load(resp)


def is_doc(path: str) -> bool:
    if matches(path, ALWAYS_REVIEW):
        return False
    return path.lower().endswith(DOC_EXTENSIONS) or path in DOC_NAMES


def changed_files(repo: str, pr: str) -> list[dict]:
    files: list[dict] = []
    for page in range(1, 31):  # GitHub lists at most 3000 files
        batch = api(f"/repos/{repo}/pulls/{pr}/files?per_page=100&page={page}")
        files += batch
        if len(batch) < 100:
            break
    return files


def review_step(repo: str, run_id: int) -> dict:
    jobs = api(f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=20")["jobs"]
    for job in jobs:
        for step in job.get("steps") or []:
            if step.get("name") == "Review":
                return step
    return {}


def reviews_today(repo: str, workflow: str, me: int) -> int:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    runs = api(f"/repos/{repo}/actions/workflows/{workflow}/runs?created=>={today}&per_page=100")
    started = 0
    for run in runs["workflow_runs"]:
        if run["id"] == me:
            continue
        step = review_step(repo, run["id"])
        if step.get("status") in ("in_progress", "completed") and step.get("conclusion") != "skipped":
            started += 1
    return started


def others_running(repo: str, workflow: str, me: int) -> bool:
    runs = api(f"/repos/{repo}/actions/workflows/{workflow}/runs?status=in_progress&per_page=50")
    return any(
        run["id"] != me and review_step(repo, run["id"]).get("status") == "in_progress" for run in runs["workflow_runs"]
    )


def size_notice(repo: str, pr: str, lines: int, limit: int, label: str) -> None:
    comments = api(f"/repos/{repo}/issues/{pr}/comments?per_page=100")
    if any(MARKER in (c.get("body") or "") for c in comments):
        return
    body = (
        f"{MARKER}\nThe AI review skipped this pull request automatically: it changes {lines} lines outside "
        f"the docs, and automatic reviews stop at {limit}. Add the `{label}` label to review it anyway."
    )
    api(f"/repos/{repo}/issues/{pr}/comments", "POST", {"body": body})


def decide() -> tuple[bool, str]:
    repo, pr, workflow = env("REPO"), env("PR"), env("WORKFLOW", "ai-review.yml")
    me, label = int(env("RUN_ID", "0")), env("REVIEW_LABEL", "ai-review")
    manual = env("EVENT_ACTION") == "labeled" and env("EVENT_LABEL") == label
    limit, cap = int(env("MAX_LINES", "800")), int(env("DAILY_CAP", "20"))

    if not manual:
        code = [f for f in changed_files(repo, pr) if not is_doc(f["filename"])]
        if not code:
            return False, "only docs or images changed"
        lines = sum(f.get("additions", 0) + f.get("deletions", 0) for f in code)
        sensitive = any(matches(f["filename"], SENSITIVE) for f in code)
        if lines > limit and not sensitive:
            size_notice(repo, pr, lines, limit, label)
            return False, f"{lines} changed lines is over the automatic limit of {limit}; add the {label} label"

    started = reviews_today(repo, workflow, me)
    if started >= cap:
        return False, f"the daily cap of {cap} reviews is reached ({started} today, UTC); add the label again tomorrow"

    deadline = time.monotonic() + int(env("WAIT_SECONDS", "1200"))
    while others_running(repo, workflow, me):
        if time.monotonic() > deadline:
            return False, "another review was still running after the wait; add the label to retry"
        print("waiting for another review to finish", flush=True)
        time.sleep(30)
    return True, "manual review (label)" if manual else "automatic review"


def main() -> None:
    try:
        run, reason = decide()
    except Exception as e:  # never review when the budget cannot be checked
        run, reason = False, f"could not check the review budget: {type(e).__name__}: {e}"
    print(f"::notice::AI review {'runs' if run else 'skipped'}: {reason}")
    with open(env("GITHUB_OUTPUT", os.devnull), "a", encoding="utf-8") as out:
        out.write(f"run={'true' if run else 'false'}\n")


if __name__ == "__main__":
    sys.exit(main())
