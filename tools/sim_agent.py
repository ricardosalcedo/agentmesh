"""A stand-in for a real agent CLI (like `claude -p`), used by tools/swarm.py as agent.ask.

Reads the prompt on stdin and prints a deterministic answer, so the simulator can check
results without calling any model (zero API cost). Latency and failures are simulated:
    SIM_AGENT_MIN_MS / SIM_AGENT_MAX_MS   random think time (default 50-400 ms)
    SIM_AGENT_FAIL_RATE                   chance of exiting non-zero (default 0.1)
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
    lo, hi = int(os.environ.get("SIM_AGENT_MIN_MS", "50")), int(os.environ.get("SIM_AGENT_MAX_MS", "400"))
    time.sleep(random.uniform(lo, hi) / 1000)  # noqa: S311 - simulated latency, not security
    if random.random() < float(os.environ.get("SIM_AGENT_FAIL_RATE", "0.1")):  # noqa: S311 - simulated crash
        print("sim-agent: simulated crash", file=sys.stderr)
        sys.exit(3)
    print(answer(prompt))


if __name__ == "__main__":
    main()
