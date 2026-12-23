"""How a caption group is split into rows, pinned across the renderers (issue #71).

With ``lines > 1`` a group no longer than one row of a full caption stays on one
row when it fits the caption width; every other group is sliced evenly. The cases
live in ``fixtures/row_split_cases.json`` and are read by all three renderers:

* Pillow, the source of truth: ``video_render.wrap_rows``;
* the HTML/GSAP runtime: the emitted ``CAPTION_RUNTIME_JS``, run in node through
  the harness ``test_rsvp_html_layout.py`` uses;
* Canvas: ``splitIntoRows``, in ``src/renderer/src/lib/overlayGeometry.test.ts``.
"""

from __future__ import annotations

import json
import shutil
from itertools import groupby
from pathlib import Path

import pytest

from backend.exporters.layout_scan import scan_layout
from backend.exporters.video_render import _get_font, wrap_rows
from backend.models.schemas import VideoRenderConfig
from backend.tests.test_rsvp_html_layout import Report, group_of, run_runtime

_FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "row_split_cases.json").read_text(encoding="utf-8")
)
SPACE_W: int = _FIXTURE["spaceWidth"]
CASES: list[dict] = _FIXTURE["cases"]

# The harness font advances 0.5 em per character, so 20 px gives 10 px steps.
HTML_FONT_SIZE = 20
HTML_CHAR_W = 10
# A power of two, so max_width = px / RES_W is exact and the boundary case holds.
RES_W = 1024

by_case = pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])


def _wrap(case: dict, *, is_rsvp: bool = False) -> list[list[dict]]:
    return wrap_rows(
        [{"width": w} for w in case["widths"]],
        effective_space_w=SPACE_W,
        max_w_px=case["maxWidth"],
        num_lines=case["lines"],
        words_per_group=case["wordsPerGroup"],
        is_rsvp=is_rsvp,
    )


@by_case
def test_pillow_rows(case: dict):
    rows = _wrap(case)
    assert [len(r) for r in rows] == case["rows"]
    assert [m["width"] for r in rows for m in r] == case["widths"]


@by_case
def test_rsvp_is_always_one_row(case: dict):
    assert [len(r) for r in _wrap(case, is_rsvp=True)] == [len(case["widths"])]


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
@by_case
def test_html_runtime_rows(case: dict):
    config = VideoRenderConfig(
        resolution_w=RES_W, resolution_h=720, font_size=HTML_FONT_SIZE,
        font_family="Test Face", max_width=case["maxWidth"] / RES_W,
        lines=case["lines"], words_per_group=case["wordsPerGroup"],
        animation="none", word_transition="none",
    )
    words = [("x" * (w // HTML_CHAR_W), float(i), i + 1.0) for i, w in enumerate(case["widths"])]
    spans = Report(run_runtime(config, [group_of(words)])).by_class("cw")
    # Words of one row share their `top`; spans come in document order.
    assert [len(list(g)) for _, g in groupby(s["style"]["top"] for s in spans)] == case["rows"]


def test_layout_scan_counts_the_rows_that_are_drawn():
    """The agent's scan must pass ``words_per_group`` through like the renderer."""
    word = "incomprehensibilities"
    base = VideoRenderConfig(words_per_group=7, lines=2)
    font = _get_font(base.font_family, base.font_size, base.custom_font_path, bold=base.bold)
    two_words = 2 * font.getlength(word) + font.getlength(" ")
    group = group_of([(word, 0.0, 1.0), (word, 1.0, 2.0)])

    fits = base.model_copy(update={"max_width": (two_words + 1) / base.resolution_w})
    assert scan_layout(fits, [group], max_lines=1)["violations"] == []

    narrow = base.model_copy(update={"max_width": (two_words - 1) / base.resolution_w})
    (violation,) = scan_layout(narrow, [group], max_lines=1)["violations"]
    assert violation["lines"] == 2
