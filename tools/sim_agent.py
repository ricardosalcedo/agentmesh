"""A stand-in for a real agent CLI (like `claude -p`), used by tools/swarm.py as agent.ask.

Reads the prompt on stdin and prints a deterministic answer, so the simulator can check
results without calling any model (zero API cost). Latency and failures are simulated:
    SIM_AGENT_MIN_MS / SIM_AGENT_MAX_MS   random think time (default 50-400 ms)
    SIM_AGENT_FAIL_RATE                   chance of exiting non-zero (default 0.1)
A prompt starting with "sleep:N" thinks for N seconds instead and never fails; with
SIM_AGENT_PID_DIR set, it first writes its process id there, so a test can check that
cancelling the task really stopped it.
"""

import os
import random
import sys
import time


def answer(prompt: str) -> str:
    words = prompt.split()
    return f"sim-agent: {len(words)} words; reversed: {' '.join(reversed(words))}"


def main() -> None:
    prompt = sys.stdin.read()
    if prompt.startswith("sleep:"):
        pid_dir = os.environ.get("SIM_AGENT_PID_DIR")
        if pid_dir:
            with open(os.path.join(pid_dir, f"{os.getpid()}.pid"), "w") as f:
                f.write(str(os.getpid()))
        time.sleep(float(prompt.split()[0].removeprefix("sleep:")))
        print(answer(prompt))
        return
    lo, hi = int(os.environ.get("SIM_AGENT_MIN_MS", "50")), int(os.environ.get("SIM_AGENT_MAX_MS", "400"))
    time.sleep(random.uniform(lo, hi) / 1000)  # noqa: S311 - simulated latency, not security
    if random.random() < float(os.environ.get("SIM_AGENT_FAIL_RATE", "0.1")):  # noqa: S311 - simulated crash
        print("sim-agent: simulated crash", file=sys.stderr)
        sys.exit(3)
    print(answer(prompt))


if __name__ == "__main__":
    main()
