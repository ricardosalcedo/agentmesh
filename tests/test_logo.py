"""The logo files stay small, valid and script-free."""

from pathlib import Path
from xml.dom import minidom

import pytest

IMAGES = Path(__file__).resolve().parent.parent / "docs" / "images"


@pytest.mark.parametrize("name", ["logo.svg", "logo-dark.svg"])
def test_logo_svg_is_small_valid_and_script_free(name: str) -> None:
    path = IMAGES / name
    text = path.read_text(encoding="utf-8")
    minidom.parseString(text)  # noqa: S318 - our own committed file, not untrusted input
    assert "<script" not in text.lower()
    assert path.stat().st_size < 4096


def test_readme_shows_both_logo_variants() -> None:
    readme = (IMAGES.parent.parent / "README.md").read_text(encoding="utf-8")
    assert "docs/images/logo.svg" in readme
    assert "docs/images/logo-dark.svg" in readme
