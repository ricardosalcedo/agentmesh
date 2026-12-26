"""The README's animated mesh is generated: the committed SVGs must match the script."""

import sys
import xml.dom.minidom

from helpers import ROOT

sys.path.insert(0, str(ROOT / "tools"))
import readme_animation


def test_committed_svgs_match_the_generator():
    for theme in readme_animation.THEMES:
        committed = (ROOT / "docs" / "images" / f"mesh-{theme}.svg").read_text()
        assert committed == readme_animation.render(theme), "run: python tools/readme_animation.py"


def test_svgs_are_valid_small_and_script_free():
    for theme in readme_animation.THEMES:
        svg = readme_animation.render(theme)
        xml.dom.minidom.parseString(svg)  # noqa: S318 - our own generated file
        assert len(svg) < 200_000  # README images load on every visit
        assert "<script" not in svg
        assert "prefers-reduced-motion" in svg  # a still frame for readers who ask for less motion
