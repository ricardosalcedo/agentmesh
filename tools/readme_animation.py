"""Generate the animated mesh shown at the top of the README.

    python tools/readme_animation.py

writes docs/images/mesh-light.svg and docs/images/mesh-dark.svg. The README picks one with
<picture>, so it follows the reader's GitHub theme. The animation is plain CSS inside the
SVG (GitHub serves README images without scripts), it loops every 14 s, and readers who
ask for less motion see a still frame of the first stage. A fixed seed keeps the output
identical between runs; tests/test_readme_animation.py checks the files are up to date.

Stages: five robot agents, one colour per harness, pass tasks (teal) and results (violet)
along direct links; the view widens to a crowd of robots; then to a mesh of tiny agents.
"""

from __future__ import annotations

import math
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "images"
W, H, CX, CY = 680, 320, 340, 150
LOOP = "14s"
TASK, RESULT = "#1D9E75", "#7F77DD"

# (head, body, mouth): one colour per robot, so harnesses are told apart
TINTS = [
    ("#D85A30", "#F0997B", "#4A1B0C"),  # coral
    ("#378ADD", "#85B7EB", "#042C53"),  # blue
    ("#D4537E", "#ED93B1", "#4B1528"),  # pink
    ("#BA7517", "#EF9F27", "#412402"),  # amber
    ("#639922", "#97C459", "#173404"),  # green
]
FIVE = [  # (x, y, label, label anchor x, label y)
    (110, 160, "Claude Code", 110, 204),
    (290, 80, "Cursor", 352, 48),
    (290, 230, "Codex", 290, 274),
    (490, 90, "Teammate", 490, 54),
    (570, 215, "CI runner", 570, 259),
]
FIVE_LINKS = [(0, 1), (0, 2), (1, 2), (1, 3), (2, 4), (3, 4)]
FIVE_PACKETS = [(0, 1, 3.4, 0.0), (2, 4, 4.0, 0.6), (3, 1, 4.4, 1.2)]  # task a->b; the result returns
CAPTIONS = [
    ("capA", "Your agents and your team's, talking directly"),
    ("capB", "Every machine is a peer"),
    ("capC", "No central server: the mesh grows one pairing at a time"),
]
THEMES = {
    "light": {"text": "#57606a", "line": "#d0d7de", "stem": "#57606a"},
    "dark": {"text": "#9198a1", "line": "#3d444d", "stem": "#9198a1"},
}

STYLE = """
.sB,.sC,.capB,.capC,.mv,.tw{opacity:0}
.sA,.sB,.sC{transform-box:view-box;transform-origin:%(cx)dpx %(cy)dpx}
text{font:12px -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif;fill:%(text)s}
@media (prefers-reduced-motion:no-preference){
.sA{animation:sA %(loop)s ease-in-out infinite}
@keyframes sA{0%%,32%%{transform:scale(1);opacity:1}
46%%{transform:scale(.3);opacity:1}
52%%,95%%{transform:scale(.3);opacity:0}
96%%{transform:scale(1);opacity:0}
100%%{transform:scale(1);opacity:1}}
.sB{animation:sB %(loop)s ease-in-out infinite}
@keyframes sB{0%%,42%%{transform:scale(1);opacity:0}
50%%,62%%{transform:scale(1);opacity:1}
78%%,100%%{transform:scale(.22);opacity:0}}
.sC{animation:sC %(loop)s ease-in-out infinite}
@keyframes sC{0%%,68%%{opacity:0;transform:scale(1.6)}
82%%,93%%{opacity:1;transform:scale(1)}
99%%,100%%{opacity:0;transform:scale(1)}}
.mv{animation:mv var(--d) ease-in-out var(--dl) infinite both}
@keyframes mv{0%%{transform:translate(var(--x1),var(--y1));opacity:0}
10%%{opacity:1}
50%%{transform:translate(var(--x2),var(--y2));opacity:1}
56%%,100%%{transform:translate(var(--x2),var(--y2));opacity:0}}
.eye{transform-box:fill-box;transform-origin:center;animation:blink 4s infinite var(--dl)}
@keyframes blink{0%%,92%%,100%%{transform:scaleY(1)}95%%{transform:scaleY(.1)}}
.tw{animation:tw 2.4s ease-in-out var(--dl) infinite both}
@keyframes tw{0%%,100%%{opacity:0}50%%{opacity:1}}
.capA{animation:cA %(loop)s infinite}@keyframes cA{0%%,40%%{opacity:1}46%%,96%%{opacity:0}100%%{opacity:1}}
.capB{animation:cB %(loop)s infinite}@keyframes cB{0%%,46%%{opacity:0}52%%,66%%{opacity:1}72%%,100%%{opacity:0}}
.capC{animation:cC %(loop)s infinite}@keyframes cC{0%%,74%%{opacity:0}82%%,93%%{opacity:1}98%%,100%%{opacity:0}}
}
"""


def _n(v: float) -> str:
    return f"{v:.1f}".rstrip("0").rstrip(".")


def robot(x: float, y: float, tint: tuple[str, str, str], stem: str, *, scale: float = 1, blink: float = 0) -> str:
    head, body, mouth = tint
    d = f"--dl:{_n(blink)}s"
    return (
        f'<g transform="translate({_n(x)} {_n(y)}) scale({_n(scale)})">'
        f'<line x1="0" y1="-30" x2="0" y2="-22" stroke="{stem}" stroke-width="2"/>'
        f'<circle cx="0" cy="-32" r="3.5" fill="{head}"/>'
        f'<rect x="-18" y="-22" width="36" height="27" rx="9" fill="{head}"/>'
        f'<rect x="-13" y="7" width="26" height="15" rx="5" fill="{body}"/>'
        f'<circle class="eye" style="{d}" cx="-7" cy="-9" r="3.6" fill="#fff"/>'
        f'<circle class="eye" style="{d}" cx="7" cy="-9" r="3.6" fill="#fff"/>'
        f'<rect x="-5" y="-1" width="10" height="2" rx="1" fill="{mouth}"/></g>'
    )


def packet(a: tuple[float, float], b: tuple[float, float], colour: str, *, dur: float, delay: float, r: float) -> str:
    style = f"--x1:{_n(a[0])}px;--y1:{_n(a[1])}px;--x2:{_n(b[0])}px;--y2:{_n(b[1])}px;--d:{_n(dur)}s;--dl:{_n(delay)}s"
    return f'<circle class="mv" style="{style}" r="{_n(r)}" fill="{colour}"/>'


def stage_a(t: dict[str, str]) -> str:
    out = [f'<g stroke="{t["line"]}" stroke-width="1">']
    out += [f'<line x1="{FIVE[a][0]}" y1="{FIVE[a][1]}" x2="{FIVE[b][0]}" y2="{FIVE[b][1]}"/>' for a, b in FIVE_LINKS]
    out.append("</g>")
    for a, b, dur, delay in FIVE_PACKETS:
        pa, pb = FIVE[a][:2], FIVE[b][:2]
        out.append(packet(pa, pb, TASK, dur=dur, delay=delay, r=6))
        out.append(packet(pb, pa, RESULT, dur=dur, delay=delay + dur / 2, r=6))
    for i, (x, y, *_rest) in enumerate(FIVE):
        out.append(robot(x, y, TINTS[i], t["stem"], blink=i * 0.7))
    for _x, _y, label, lx, ly in FIVE:
        out.append(f'<text x="{lx}" y="{ly}" text-anchor="middle">{label}</text>')
    return '<g class="sA">' + "".join(out) + "</g>"


def stage_b(t: dict[str, str], rng: random.Random) -> str:
    pts = [
        (60 + gx * 70 + (rng.random() - 0.5) * 24, 40 + gy * 58 + (rng.random() - 0.5) * 18)
        for gy in range(5)
        for gx in range(9)
    ]
    links = [(a, b) for i, a in enumerate(pts) for b in pts[i + 1 :] if math.dist(a, b) < 80 and rng.random() < 0.55]
    out = [f'<g stroke="{t["line"]}" stroke-width="0.7">']
    out += [f'<line x1="{_n(a[0])}" y1="{_n(a[1])}" x2="{_n(b[0])}" y2="{_n(b[1])}"/>' for a, b in links]
    out.append("</g>")
    for k in range(14):
        a, b = links[rng.randrange(len(links))]
        colour = RESULT if k % 2 else TASK
        out.append(packet(a, b, colour, dur=2.4 + rng.random() * 2, delay=rng.random() * 3, r=3.2))
    out += [robot(x, y, rng.choice(TINTS), t["stem"], scale=0.42, blink=rng.random() * 4) for x, y in pts]
    return '<g class="sB">' + "".join(out) + "</g>"


def stage_c(rng: random.Random) -> str:
    dots = []
    for _ in range(1500):
        a, d = rng.random() * math.tau, math.sqrt(rng.random())
        dots.append((CX + math.cos(a) * d * 320, CY + math.sin(a) * d * 135, rng.choice(TINTS)[0]))
    out = [f'<g stroke="{RESULT}" stroke-width="0.35" opacity=".35">']
    for _ in range(600):
        a = rng.choice(dots)
        b = min((rng.choice(dots) for _ in range(12)), key=lambda c: math.dist(a[:2], c[:2]) or 1e9)
        if 2 < math.dist(a[:2], b[:2]) < 40:
            out.append(f'<line x1="{_n(a[0])}" y1="{_n(a[1])}" x2="{_n(b[0])}" y2="{_n(b[1])}"/>')
    out.append("</g>")
    out += [f'<circle cx="{_n(x)}" cy="{_n(y)}" r="1.3" fill="{c}"/>' for x, y, c in dots]
    for _ in range(60):
        x, y, _c = rng.choice(dots)
        delay = _n(rng.random() * 2.4)
        out.append(f'<circle class="tw" style="--dl:{delay}s" cx="{_n(x)}" cy="{_n(y)}" r="2.6" fill="{TASK}"/>')
    return '<g class="sC">' + "".join(out) + "</g>"


def render(theme: str) -> str:
    t = THEMES[theme]
    rng = random.Random(7)  # noqa: S311 - artwork, not security
    style = STYLE % {"cx": CX, "cy": CY, "loop": LOOP, "text": t["text"]}
    captions = "".join(f'<text class="{c}" x="{CX}" y="306" text-anchor="middle">{s}</text>' for c, s in CAPTIONS)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" role="img" '
        'aria-labelledby="t d">'
        '<title id="t">AgentMesh: agents talking peer to peer</title>'
        '<desc id="d">Five robot agents, one per tool, pass tasks and results along direct links. '
        "The view widens to a crowd of agents, then to a large mesh with no central server.</desc>"
        f"<style>{style}</style>{stage_c(rng)}{stage_b(t, rng)}{stage_a(t)}{captions}</svg>\n"
    )


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for theme in THEMES:
        path = OUT / f"mesh-{theme}.svg"
        path.write_text(render(theme))
        print(f"{path.relative_to(ROOT)}: {path.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main()
