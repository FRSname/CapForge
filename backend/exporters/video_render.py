"""CapForge — Subtitle video renderer.

Renders word-by-word highlighted subtitle overlays as transparent video
using Pillow for frame generation and FFmpeg for encoding.

Shared rendering constants (pad_v, crossfade duration, line_height, etc.)
are defined in src/renderer/src/lib/renderConstants.ts and sent to this
module via the VideoRenderConfig. Do not hardcode new magic numbers here —
add them to renderConstants.ts and pass through render.ts instead.
"""

from __future__ import annotations

import logging
import math
import os
import shutil
import subprocess
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path
from typing import Callable, Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont, features

from backend.engine.system_fonts import find_system_font_face
from backend.exporters import gradient, rsvp_layout
from backend.exporters.caption_draw import (
    _draw_single_word,
    _hex_to_rgba,
    _measure_tracked,
    DEFAULT_BG_COLOR,
    DEFAULT_TEXT_COLOR,
    paint_gradient,
)
from backend.exporters.rsvp import last_started_index
from backend.exporters.rsvp_reels import merge_reels
from backend.models.schemas import (
    JobStatus,
    ProgressUpdate,
    TranscriptionResult,
    VideoRenderConfig,
)

logger = logging.getLogger(__name__)


class RenderCancelled(Exception):
    """Raised when the frontend asks to cancel a running render."""


# Module-level cancel sentinel. `cancel_render()` flips this to True; the
# render loops check it between frames and raise RenderCancelled when set.
# A simple flag is fine here because only one render runs at a time (the
# backend enforces that in `start_transcription` / `render_video`).
_cancel_requested = False


def cancel_render() -> None:
    """Request cancellation of the running render, if any."""
    global _cancel_requested
    _cancel_requested = True


def _reset_cancel() -> None:
    global _cancel_requested
    _cancel_requested = False


def _check_cancel() -> None:
    if _cancel_requested:
        raise RenderCancelled("Render cancelled by user")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _probe_duration(ffmpeg_path: str, media_path: str) -> Optional[float]:
    """Get the duration of a media file using ffprobe (sibling of ffmpeg)."""
    try:
        ffprobe = ffmpeg_path.replace("ffmpeg", "ffprobe")
        if not shutil.which(ffprobe):
            ffprobe = "ffprobe"
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", media_path],
            capture_output=True, text=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if out.returncode == 0 and out.stdout.strip():
            return float(out.stdout.strip())
    except Exception:
        pass
    return None


def _find_font_candidates(family: str, bold: bool) -> list[str]:
    """Return an ordered list of font file paths to try for the given family.

    Tries fc-match first (reliable on macOS with Homebrew fontconfig and most
    Linux distros), then falls back to searching well-known OS directories.
    """
    import subprocess
    import sys

    # fc-match: the most reliable cross-platform font finder when available.
    try:
        query = f"{family}:bold" if bold else family
        result = subprocess.run(
            ["fc-match", "--format=%{file}", query],
            capture_output=True, text=True, timeout=3,
        )
        if result.returncode == 0 and result.stdout.strip():
            path = result.stdout.strip()
            if os.path.isfile(path):
                return [path]
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    fam = family.replace(" ", "")
    fam_lower = fam.lower()
    family_lower = family.lower()
    candidates: list[str] = []

    if sys.platform == "darwin":
        mac_dirs = [
            "/Library/Fonts",
            os.path.expanduser("~/Library/Fonts"),
            "/System/Library/Fonts/Supplemental",
            "/System/Library/Fonts",
            "/opt/homebrew/share/fonts",
        ]
        bold_names = [
            f"{family} Bold", f"{fam} Bold", f"{family}-Bold", f"{fam}-Bold",
            f"{family}Bold", f"{fam}Bold",
        ]
        regular_names = [family, fam, f"{family} Regular", f"{fam} Regular"]
        names = (bold_names + regular_names) if bold else (regular_names + bold_names)
        exts = [".ttf", ".otf", ".ttc"]
        for d in mac_dirs:
            for name in names:
                for ext in exts:
                    candidates.append(os.path.join(d, name + ext))
        # macOS system fallbacks: Helvetica is always present; Arial if Office installed
        if bold:
            candidates += [
                "/Library/Fonts/Arial Bold.ttf",
                "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
                "/Library/Fonts/Arial.ttf",
                "/System/Library/Fonts/Supplemental/Arial.ttf",
                "/System/Library/Fonts/Helvetica.ttc",
                "/System/Library/Fonts/HelveticaNeue.ttc",
            ]
        else:
            candidates += [
                "/Library/Fonts/Arial.ttf",
                "/System/Library/Fonts/Supplemental/Arial.ttf",
                "/System/Library/Fonts/Helvetica.ttc",
                "/System/Library/Fonts/HelveticaNeue.ttc",
            ]
    else:
        # Windows / Linux
        win_dir = "C:/Windows/Fonts"
        if bold:
            candidates += [
                f"{win_dir}/{fam}bd.ttf", f"{win_dir}/{fam_lower}bd.ttf",
                f"{win_dir}/{fam}b.ttf",  f"{win_dir}/{fam_lower}b.ttf",
                f"{win_dir}/{fam}-Bold.ttf", f"{win_dir}/{fam_lower}-bold.ttf",
            ]
        candidates += [
            f"{win_dir}/{family}.ttf", f"{win_dir}/{family_lower}.ttf",
            f"{win_dir}/{fam}.ttf",    f"{win_dir}/{fam_lower}.ttf",
        ]
        candidates += [
            f"{win_dir}/arialbd.ttf" if bold else f"{win_dir}/arial.ttf",
            f"{win_dir}/arial.ttf",
        ]
        # Linux fallbacks
        linux_dirs = ["/usr/share/fonts", "/usr/local/share/fonts", os.path.expanduser("~/.fonts")]
        for d in linux_dirs:
            candidates += [
                os.path.join(d, f"{family}.ttf"), os.path.join(d, f"{fam}.ttf"),
            ]

    return candidates


# ---------------------------------------------------------------------------
# Text shaping
# ---------------------------------------------------------------------------
#
# Pillow has two layout engines. ``Layout.BASIC`` maps each character to a
# glyph through FreeType's cmap and applies only the legacy ``kern`` table: no
# OpenType feature ever runs, so a font's contextual alternates (``calt``),
# stylistic alternates and ligatures never fire — Pricedown's extended glyphs
# render in their plain form while the Canvas preview shows them (issue #73).
# ``Layout.RAQM`` shapes through HarfBuzz with its default feature set
# (``calt``, ``liga``, ``clig``, ``kern`` incl. GPOS…), the same defaults
# Chromium applies to the preview and to the HTML/GSAP layer.
#
# The Pillow wheels compile libraqm in but load FriBiDi at runtime, so RAQM is
# *available* only when that library is found: ``electron/text-shaping.js``
# copies the bundled one to where dyld / LoadLibrary look before the backend
# spawns. ``truetype()`` already prefers RAQM when it is available; pinning the
# choice here makes it explicit, loggable (``shaping_status``) and never a
# per-call request for an engine the process cannot back (which would warn
# and fall back silently).
LAYOUT_ENGINE: ImageFont.Layout = (
    ImageFont.Layout.RAQM if features.check("raqm") else ImageFont.Layout.BASIC
)
#: True when fonts are shaped through HarfBuzz (OpenType features honoured).
OPENTYPE_SHAPING: bool = LAYOUT_ENGINE == ImageFont.Layout.RAQM


def shaping_status() -> dict[str, object]:
    """What the render process can do with a font — for the startup log."""
    return {
        "opentype_shaping": OPENTYPE_SHAPING,
        "layout_engine": LAYOUT_ENGINE.name,
        "raqm": features.version_feature("raqm"),
        "harfbuzz": features.version_feature("harfbuzz"),
        "fribidi": features.version_feature("fribidi"),
    }


def _get_font(family: str, size: int, custom_path: str | None = None, bold: bool = True) -> ImageFont.FreeTypeFont:
    """Load a TrueType font by name, falling back gracefully on each platform."""
    # Custom font path takes priority (user-uploaded font from the app).
    if custom_path and os.path.isfile(custom_path):
        try:
            logger.info("Loading custom font: %s", custom_path)
            return ImageFont.truetype(custom_path, size, layout_engine=LAYOUT_ENGINE)
        except Exception as e:
            logger.warning("Failed to load custom font %s: %s", custom_path, e)
    elif custom_path:
        logger.warning("Custom font path not found: %s", custom_path)

    system_face = find_system_font_face(family, bold)
    if system_face:
        try:
            logger.info(
                "Loading system font: %s (face=%d, size=%d)",
                system_face.path,
                system_face.index,
                size,
            )
            return ImageFont.truetype(
                system_face.path, size, index=system_face.index, layout_engine=LAYOUT_ENGINE
            )
        except Exception as e:
            logger.warning("Failed to load system font %s: %s", system_face.path, e)

    for path in _find_font_candidates(family, bold):
        if os.path.isfile(path):
            try:
                font = ImageFont.truetype(path, size, layout_engine=LAYOUT_ENGINE)
                logger.info("Loaded font: %s (size=%d)", path, size)
                return font
            except Exception:
                continue

    logger.error(
        "No font found for family=%r bold=%s — falling back to Pillow default. "
        "Install the font or upload a custom .ttf via Settings.",
        family, bold,
    )
    return ImageFont.load_default()


def resolve_font_file(
    family: str, custom_path: str | None = None, bold: bool = True
) -> str | None:
    """The on-disk font file :func:`_get_font` would load for this family.

    Mirrors ``_get_font``'s lookup order (custom upload first, then the
    per-platform system candidates) but returns the file path instead of a loaded
    ``FreeTypeFont`` — so other renderers can embed the *exact same file* Pillow
    rasterizes. The HyperFrames ``@font-face`` block uses this so its headless
    browser measures and renders the identical font, keeping word spacing in
    parity (a family referenced by name only is absent on the render machine and
    silently falls back, mis-spacing captions). Returns ``None`` only when no
    file is found — the same case where ``_get_font`` falls back to its built-in.
    """
    if custom_path and os.path.isfile(custom_path):
        return custom_path
    system_face = find_system_font_face(family, bold)
    if system_face:
        return system_face.path
    for path in _find_font_candidates(family, bold):
        if os.path.isfile(path):
            return path
    return None


def _find_ffmpeg() -> str:
    """Find ffmpeg executable.

    Priority:
      1. CAPFORGE_FFMPEG env var (set by Electron to the bundled binary)
      2. ffmpeg on PATH
      3. Common Windows install locations
    """
    bundled = os.environ.get("CAPFORGE_FFMPEG")
    if bundled and os.path.isfile(bundled):
        return bundled
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        return ffmpeg
    for candidate in [
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
    ]:
        if os.path.isfile(candidate):
            return candidate
    raise FileNotFoundError(
        "FFmpeg not found. Install FFmpeg and ensure it is on your PATH, "
        "or reinstall CapForge so the bundled copy is restored."
    )


# ---------------------------------------------------------------------------
# Word grouping (reused from premiere_export but configurable)
# ---------------------------------------------------------------------------


def _is_finite_number(value: object) -> bool:
    """Python's answer to JS `Number.isFinite` — no coercion, and `bool` is not
    a number (mirrors `Number.isFinite(true) === false`)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _closed_end(a: dict, b: Optional[dict], threshold: float) -> float:
    """The end group ``a`` should carry once the gap into its successor ``b`` is
    considered. Mirrors the `closedEnd` helper inside `closeGroupGaps`
    (`src/renderer/src/lib/groups.ts`) rule for rule, in the same order."""
    if b is None:
        return a["end"]
    # NOTE: the TS pass has one more rule ahead of these — it exempts a group
    # whose `end` the user placed by hand, via a per-group flag on the frontend
    # `Segment`. That flag is frontend-only state and deliberately never reaches
    # the backend (it is stripped from the render payload, and a hand-placed end
    # arrives as `custom_groups`, which bypasses this pass — `groups_for_render`). So
    # there is no exemption to check here — this rule slot is intentionally empty.
    a_words = a.get("words") or []
    b_words = b.get("words") or []
    a_last_end = a_words[-1].get("end") if a_words else None
    b_first_start = b_words[0].get("start") if b_words else None
    if not _is_finite_number(a_last_end) or not _is_finite_number(b_first_start):
        return a["end"]
    # Speaker change — never bridge one. `.get` normalises the two ways a group
    # can lack a speaker (key absent vs. explicitly ``None``) to the same value,
    # so two speakerless groups count as the same speaker.
    a_speaker = a.get("speaker")
    b_speaker = b.get("speaker")
    if a_speaker != b_speaker:
        return a["end"]
    gap = b["start"] - a["end"]
    return b["start"] if 0 < gap <= threshold else a["end"]


def _close_group_gaps(groups: list[dict], threshold: float, hold: float) -> list[dict]:
    """Close the *short* gaps between caption groups, and hold the final caption
    past its last word. The backend half of the parity contract — the mirror of
    `closeGroupGaps` in `src/renderer/src/lib/groups.ts`; the two must agree case
    for case, so change them in lockstep.

    For each consecutive pair ``(a, b)``, in this order:

    1. **Missing timing** — the pair is skipped unless ``a``'s last word ``end``
       and ``b``'s first word ``start`` are both finite. Treating a missing value
       as ``0`` would yank a caption to the start of the clip.
    2. **Speaker change** — never bridge one. Compared on the group's
       ``speaker`` (``speaker`` lives on ``Segment``, not on a word); two
       missing speakers count as the same speaker. Only reachable at a
       cross-segment boundary, since a group never spans segments.
    3. **Gap sign + threshold** — ``a``'s end moves up to ``b``'s start only
       when ``0 < gap <= threshold``, so an already-closed or overlapping
       boundary is left alone and an end is never shortened. The boundary is
       inclusive.

    The final group of the whole list then gets ``hold`` seconds added to its
    end, so the last caption doesn't vanish the instant speech stops. The two
    dials are independent: ``threshold <= 0`` disables closing but not the hold,
    and vice versa. The hold is deliberately not clamped to the media duration —
    holding past the end is a no-op in every renderer.

    **Not idempotent.** Gap closing is (a closed gap is exactly 0, which fails
    ``gap > 0``), but the tail hold adds ``hold`` every time it runs. This is
    why the pass lives inside `_build_groups` and nowhere else, and why every
    render path picks its groups through :func:`groups_for_render`: a second
    application site is how the hold double-applies.

    Group ``words``, ``text``, ``start``, membership and count are untouched;
    only a group's ``end`` moves. Returns new dicts; the input is not mutated.
    """
    if not groups:
        return []

    last_index = len(groups) - 1
    out: list[dict] = []
    for i, group in enumerate(groups):
        nxt = groups[i + 1] if i < last_index else None
        end = _closed_end(group, nxt, threshold)

        if i == last_index and hold > 0:
            # max(), not +=, is future-proofing only: today the last group has
            # no successor, so `end` is always exactly `group["end"]` here and
            # the left operand can never win. It does NOT make the pass
            # idempotent across calls — see the docstring.
            end = max(end, group["end"] + hold)

        out.append({**group, "end": end})

    return out


def _build_groups(
    result: TranscriptionResult,
    words_per_group: int,
    gap_close_threshold: float,
    last_group_hold: float,
) -> list[dict]:
    """Build display groups from all segments with word-level timing.

    Returns list of dicts:
    { text, start, end, speaker, words: [{ word, start, end, active }] }

    ``gap_close_threshold``/``last_group_hold`` are the gap-closing dials and are
    deliberately **required**: passing ``0.0, 0.0`` (the pass disabled) has to be
    a decision at the call site, not a default a new caller can fall into and
    ship un-closed captions with. Production callers go through
    :func:`groups_for_render` rather than calling this directly.
    """
    groups: list[dict] = []
    for seg in result.segments:
        if not seg.words:
            # No word-level data — treat entire segment as one group
            groups.append({
                "text": seg.text,
                "start": seg.start,
                "end": seg.end,
                "speaker": seg.speaker,
                "words": [{"word": seg.text, "start": seg.start, "end": seg.end}],
            })
            continue

        for i in range(0, len(seg.words), words_per_group):
            chunk = seg.words[i : i + words_per_group]
            if not chunk:
                continue
            groups.append({
                "text": " ".join(w.word.strip() for w in chunk),
                "start": chunk[0].start,
                "end": chunk[-1].end,
                "speaker": seg.speaker,
                "words": [
                    {"word": w.word.strip(), "start": w.start, "end": w.end}
                    for w in chunk
                ],
            })
    return _close_group_gaps(groups, gap_close_threshold, last_group_hold)


def groups_for_render(
    result: TranscriptionResult,
    config: VideoRenderConfig,
    custom_groups: Optional[list[dict]],
) -> list[dict]:
    """The display groups a render path should draw — the single place the
    ``custom_groups``-or-build decision is made.

    The test is ``custom_groups is not None``, **not** truthiness: an empty list
    is a caller saying "this track has nothing to draw", which is the state of a
    translated caption track whose groups are all still untranslated placeholders
    (`lib/render.ts` emits ``custom_groups: []`` for it). Reading ``[]`` as
    "unset" would silently fall back to re-chunking the transcript and draw the
    *source* language over the translated track.

    ``custom_groups`` bypass the gap-closing pass on purpose: they are
    frontend-authored groups, which the renderer already ran `closeGroupGaps`
    over before sending (`src/renderer/src/lib/groups.ts`), and they may carry
    ends the user placed by hand. The pass must be applied **exactly once per
    pipeline** — the tail hold is not idempotent, so a second application site
    silently double-holds the final caption. Every production caller goes
    through here so that invariant does not depend on five copies of the same
    conditional staying in agreement.

    **RSVP reels.** In ``reading_mode='rsvp'`` the groups are then joined into
    reels (``rsvp_reels.merge_reels``): consecutive groups that leave no blank
    frame between them become one group, so the reading line flows through a
    group boundary instead of resetting at it. Applied here, at the same single
    point, so every render path (Pillow, the HyperFrames caption track, frame QA)
    gets the same reels; the Canvas preview applies its twin
    (``lib/rsvpReels.ts``) to the same groups on its side. It is the identity
    whenever no two groups touch, and a no-op in ``'wrap'`` mode.
    """
    groups = custom_groups if custom_groups is not None else _build_groups(
        result,
        config.words_per_group,
        config.gap_close_threshold,
        config.last_group_hold,
    )
    if getattr(config, "reading_mode", "wrap") == "rsvp":
        groups = merge_reels(groups)
    return groups


# ---------------------------------------------------------------------------
# Frame renderer
# ---------------------------------------------------------------------------

# Crossfade word-transition duration in seconds. Shared between the drawing
# code (_draw_word_list) and the frame-dedup key (_frame_state_key) so the
# cacheable/uncacheable windows always match the actual fade windows.
_CROSSFADE_DUR = 0.06


def _draw_rounded_rect(
    draw: ImageDraw.ImageDraw,
    xy: tuple[float, float, float, float],
    radius: int,
    fill: tuple[int, int, int, int],
) -> None:
    """Draw a rounded rectangle with alpha."""
    x1, y1, x2, y2 = xy
    draw.rounded_rectangle([x1, y1, x2, y2], radius=radius, fill=fill)


def _lerp_color(
    c1: tuple[int, int, int, int],
    c2: tuple[int, int, int, int],
    t: float,
) -> tuple[int, int, int, int]:
    """Linear interpolate between two RGBA colours. t=0 → c1, t=1 → c2."""
    return tuple(int(a + (b - a) * t) for a, b in zip(c1, c2))  # type: ignore[return-value]


def _ease_out(t: float) -> float:
    """Quadratic ease-out: fast start, slow finish."""
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 2


def _draw_word_list(
    draw: ImageDraw.ImageDraw,
    word_metrics: list[dict],
    font: ImageFont.FreeTypeFont,
    current_time: float,
    config: VideoRenderConfig,
    tracking: int,
    effective_space_w: float,
    bbox: tuple,
    center_x: float,
    center_y: float,
    outline_sw: int,
    word_transition: str,
    anim_alpha: float,
    img: Image.Image,
    pill_draw: ImageDraw.ImageDraw | None = None,
    guide_draw: ImageDraw.ImageDraw | None = None,
    grad_draw: ImageDraw.ImageDraw | None = None,
    static_cache: dict | None = None,
) -> None:
    """Draw all words at the given centre position with the chosen word animation.

    ``grad_draw`` is the gradient layer: when ``config.text_color`` is a gradient
    the caller allocates a second text surface, every word that would be painted
    in the *base* text colour is drawn there instead, and the caller re-colours
    that whole surface through the gradient before merging it back. Words with
    another colour — the active word, a per-word ``text_color`` override, the
    highlight pill's text, a mid-crossfade blend — stay on ``draw`` and keep
    their flat colour (docs/caption-parity.md → "Gradient fills").

    ``pill_draw`` is the layer behind the text (highlight pill, per-word boxes) and
    in RSVP mode it is edge-fade **masked**. ``guide_draw`` is the unmasked layer
    above it, used only by RSVP's pivot reticle — a fixed guide that must not fade
    (``rsvp_layout`` → "The edge fade vs the pivot").

    ``static_cache`` is ``_render_frame``'s per-group ``precomp`` dict, forwarded
    to ``rsvp_layout.draw_line`` so a reel's line layout is measured once per reel
    instead of once per frame. Unused by the wrap path, whose rows are re-derived
    per frame anyway.
    """
    text_h = bbox[3] - bbox[1]
    total_w = sum(wm["width"] for wm in word_metrics)
    total_w += effective_space_w * max(0, len(word_metrics) - 1)

    # `flat_hex` only guards the fields whose value space gradients widened: a
    # malformed gradient string from a preset must not reach `_hex_to_rgba`'s
    # `int(h[0:2], 16)` and abort the render.
    text_color_base   = _hex_to_rgba(gradient.flat_color(config.text_color, DEFAULT_TEXT_COLOR), anim_alpha)
    active_color_base = _hex_to_rgba(config.active_word_color, anim_alpha)
    stroke_rgba = _hex_to_rgba(config.stroke_color, anim_alpha) if outline_sw > 0 else None

    def _word_target(color: tuple) -> ImageDraw.ImageDraw:
        """Route base-coloured words to the gradient layer, everything else to ``draw``.

        Identity, not equality: ``text_color_base`` is one tuple object, reused
        for every word that takes the config's colour unmodified. A per-word
        ``text_color``, an ``active_word_color``, the highlight pill's text
        colour and a mid-crossfade blend each build a *new* tuple, so they keep
        their flat colour and never pick up the gradient — which is what lets
        the active word stay visible against gradient-filled text.
        """
        return grad_draw if (grad_draw is not None and color is text_color_base) else draw

    CROSSFADE_DUR      = _CROSSFADE_DUR
    bounce_strength    = getattr(config, "bounce_strength",       0.18)
    scale_factor       = getattr(config, "scale_factor",          1.25)
    highlight_radius   = getattr(config, "highlight_radius",      16)
    highlight_padding_x = getattr(config, "highlight_padding_x", getattr(config, "highlight_padding", 6))
    highlight_padding_y = getattr(config, "highlight_padding_y", getattr(config, "highlight_padding", 6))
    highlight_opacity  = getattr(config, "highlight_opacity",     0.85)
    highlight_anim     = getattr(config, "highlight_animation",   "jump")
    highlight_offset_x = getattr(config, "highlight_offset_x",    0)
    highlight_offset_y = getattr(config, "highlight_offset_y",    0)
    ul_thickness       = getattr(config, "underline_thickness",   4)
    ul_color_hex       = getattr(config, "underline_color",       "")
    BOUNCE_PX          = text_h * bounce_strength
    SCALE_FACTOR       = scale_factor

    x = center_x - total_w / 2
    y = center_y - text_h / 2 - bbox[1]  # offset by font ascent

    # Pre-compute each word's left-edge x so highlight slide can interpolate.
    word_x_positions: list[float] = []
    wx = x
    for wm in word_metrics:
        word_x_positions.append(wx)
        wx += wm["width"] + effective_space_w

    # Small font cache for per-word scaled fonts: (family, size, bold) → font.
    # Shared by the highlight pill (below) and the word-draw loop further down
    # so a scaled word and its pill always resolve to the identical font.
    _font_cache: dict[tuple, ImageFont.FreeTypeFont] = {}

    def _resolve_scaled_font(
        w_font_family: str, w_scale: float, w_bold: bool, w_font_path: str | None,
    ) -> tuple[ImageFont.FreeTypeFont, tuple, float]:
        """Look up (or rasterize + cache) a word's scaled font. Returns the
        unscaled (font, bbox, text_h) untouched when no override applies."""
        needs_new_font = (w_scale != 1.0 or w_bold != config.bold or w_font_family != config.font_family)
        if not needs_new_font:
            return font, bbox, text_h
        base_size = font.size if hasattr(font, "size") else config.font_size
        cache_key = (w_font_family, round(base_size * w_scale), w_bold)
        if cache_key not in _font_cache:
            _font_cache[cache_key] = _get_font(w_font_family, cache_key[1], w_font_path, w_bold)
        w_font = _font_cache[cache_key]
        w_bbox = draw.textbbox((0, 0), "Ayg", font=w_font)
        return w_font, w_bbox, w_bbox[3] - w_bbox[1]

    def _draw_word_bg_boxes(
        positions: "Sequence[float]",
        alpha_scale: "Sequence[float] | None" = None,
        visible: "tuple[int, int] | None" = None,
    ) -> None:
        """Draw the per-word background boxes: the group background box scoped
        to a single word's extents.

        ``positions`` is each word's left edge — ``word_x_positions`` on the wrap
        path, the RSVP line's translated positions in ``reading_mode='rsvp'`` —
        so both layouts share one box implementation.

        ``alpha_scale`` is an optional per-word multiplier on the box's alpha, and
        exists for exactly one caller: RSVP dims a *context* word's box by
        ``rsvp_context_opacity``, the same factor as that word's fill and stroke,
        so a dimmed word does not keep a full-strength box. ``None`` (the wrap
        path) means "no scaling".

        ``visible`` is RSVP's ``[first, last)`` cull (``rsvp_layout.visible_range``)
        — a reel's line runs far past the frame, and a box must not be drawn for a
        word whose glyphs are not. ``None`` (the wrap path, whose rows are inside
        the frame by construction) means "all of them".

        Painted on the SAME pill layer and BEFORE the highlight pill, giving
        the stacking order ``group bg → word box → highlight pill → words``;
        never on the text/shadow layer, so a box never feeds the drop shadow.
        Unlike highlight_*/underline_*/bounce_*/scale_* this is transition
        *independent* — never gate it on ``effective_transition``.

        CONTRACT: the per-word background keys read here belong to the authoritative
        per-word override set (``_WORD_OVERRIDE_KEYS`` in
        hyperframes_caption_html.py / ``PILLOW_HONORED_OVERRIDE_KEYS`` in
        tests/test_caption_cfg_contract.py — see the "--- per-word overrides ---"
        marker in the word loop below). See docs/plans/per-word-background.md.
        """
        box_draw = pill_draw if pill_draw is not None else draw
        first, last = (0, len(word_metrics)) if visible is None else visible
        for i in range(first, last):
            wm = word_metrics[i]
            ov = wm.get("overrides") or {}
            # Enable gate: presence AND value — ``word_bg_opacity`` is the one
            # field that must NOT inherit from ``config.bg_opacity``, or every
            # word of every existing project would sprout a box.
            opacity = ov.get("word_bg_opacity")
            if opacity is None or float(opacity) <= 0:
                continue
            opacity = float(opacity)
            # Everything else inherits its global ``bg_*`` counterpart through
            # ``.get(key, default)`` — never ``or``, so an explicit 0 survives
            # (``word_bg_color`` excepted: "" means unset, as on Canvas).
            color   = gradient.flat_color(
                ov.get("word_bg_color") or config.bg_color, DEFAULT_BG_COLOR
            )
            radius  = int(ov.get("word_bg_radius", config.bg_corner_radius))
            # Clamp + the doubled ``outline_sw`` below: same deliberate stroke
            # double-count as the group box (bg_w/bg_h in _render_frame).
            pad_h   = max(float(ov.get("word_bg_padding_h", config.bg_padding_h)), outline_sw + 2)
            pad_v   = max(float(ov.get("word_bg_padding_v", config.bg_padding_v)), outline_sw + 2)
            w_extra = float(ov.get("word_bg_width_extra",  getattr(config, "bg_width_extra",  0)))
            h_extra = float(ov.get("word_bg_height_extra", getattr(config, "bg_height_extra", 0)))
            off_x   = float(ov.get("word_bg_offset_x", 0))
            off_y   = float(ov.get("word_bg_offset_y", 0))

            # Height from the word's OWN scaled font so the box hugs a
            # font_size_scale word (Pillow analogue of Canvas `wordScaledTextH`).
            _, _, box_text_h = _resolve_scaled_font(
                ov.get("font_family") or config.font_family,
                float(ov.get("font_size_scale", 1.0)),
                bool(ov["bold"]) if "bold" in ov else config.bold,
                ov.get("custom_font_path") or getattr(config, "custom_font_path", None),
            )

            box_w = wm["width"] + pad_h * 2 + outline_sw * 2 + w_extra
            box_h = box_text_h  + pad_v * 2 + outline_sw * 2 + h_extra
            # Load-bearing, not cosmetic: the inherited bg_*_extra reach -50 and
            # PIL raises on an inverted rect (docs/plans/per-word-background.md).
            if wm["width"] <= 0 or box_w <= 0 or box_h <= 0:
                continue

            # Centred on the word as drawn (row-local via center_y), then nudged.
            cx = positions[i] + float(ov.get("pos_offset_x", 0)) + wm["width"] / 2 + off_x
            cy = center_y + float(ov.get("pos_offset_y", 0)) + off_y

            scale = 1.0 if alpha_scale is None else float(alpha_scale[i])
            _draw_rounded_rect(
                box_draw,
                (cx - box_w / 2, cy - box_h / 2, cx + box_w / 2, cy + box_h / 2),
                radius,
                _hex_to_rgba(color, opacity * anim_alpha * scale),
            )

    # The one active-word test (``start <= t < end``), computed once here and
    # reused by the highlight pill and the word loop. RSVP does NOT use it: it
    # colours the word its *line* is parked on (``last_started_index``), which is
    # the same rule that positions the line — see rsvp_layout's module docstring.
    active_idx = next((i for i, wm in enumerate(word_metrics)
                       if wm["start"] <= current_time < wm["end"]), -1)
    active_ov  = (word_metrics[active_idx].get("overrides") or {}) if active_idx >= 0 else {}
    effective_transition = active_ov.get("word_transition") or word_transition

    # ------------------------------------------------------------------ #
    # RSVP — replaces layout itself, so it branches BEFORE the wrap path's
    # x-accumulation results are used. `lines`/`alignment`/`word_transition`
    # are ignored by design (docs/plans/rsvp-speed-reading-mode.md); group
    # entry/exit `animation` still applies, via anim_alpha/center_y.
    # ------------------------------------------------------------------ #
    if getattr(config, "reading_mode", "wrap") == "rsvp":
        rsvp_layout.draw_line(
            draw,
            word_metrics=word_metrics,
            config=config,
            current_time=current_time,
            tracking=tracking,
            space_w=effective_space_w,
            bbox=bbox,
            center_x=center_x,
            center_y=center_y,
            outline_sw=outline_sw,
            stroke_rgba=stroke_rgba,
            anim_alpha=anim_alpha,
            resolve_font=_resolve_scaled_font,
            draw_bg_boxes=_draw_word_bg_boxes,
            # The reticle is a fixed guide, so it goes to the caller's UNMASKED
            # target, never the (edge-fade-masked) pill layer the per-word boxes
            # share. See rsvp_layout → "The edge fade vs the pivot".
            reticle_draw=guide_draw,
            # Context words take the config's text colour, so they are exactly
            # the set a gradient re-colours; the focus glyph and the active
            # word keep their own flat colours.
            grad_draw=grad_draw,
            static_cache=static_cache,
        )
        return

    _draw_word_bg_boxes(word_x_positions)

    # Draw sliding highlight BEFORE words so it sits behind the text.
    # Highlight is per-active-word, so per-word overrides for the active word's
    # effective transition + sub-settings apply here.
    if effective_transition == "highlight" and active_idx >= 0:
        w_hl_pad_x  = float(active_ov.get("highlight_padding_x", highlight_padding_x))
        w_hl_pad_y  = float(active_ov.get("highlight_padding_y", highlight_padding_y))
        w_hl_radius = int(active_ov.get("highlight_radius", highlight_radius))
        w_hl_opac   = float(active_ov.get("highlight_opacity", highlight_opacity))
        w_hl_off_x  = float(active_ov.get("highlight_offset_x", highlight_offset_x))
        w_hl_off_y  = float(active_ov.get("highlight_offset_y", highlight_offset_y))
        h_pad   = max(w_hl_pad_x, outline_sw + 2)
        h_pad_v = max(w_hl_pad_y, outline_sw + 2)
        h_rad   = w_hl_radius
        hl_alpha = anim_alpha * w_hl_opac

        # Active word's scaled text height — the pill must hug the word as
        # rendered (font_size_scale override), not the group's global height.
        active_w_scale       = float(active_ov.get("font_size_scale", 1.0))
        active_w_bold        = bool(active_ov["bold"]) if "bold" in active_ov else config.bold
        active_w_font_family = active_ov.get("font_family") or config.font_family
        active_w_font_path   = active_ov.get("custom_font_path") or getattr(config, "custom_font_path", None)
        _, _, active_text_h  = _resolve_scaled_font(
            active_w_font_family, active_w_scale, active_w_bold, active_w_font_path,
        )

        if True:
            hl_off_x = float(active_ov.get("pos_offset_x", 0))
            hl_off_y = float(active_ov.get("pos_offset_y", 0))
            target_x = word_x_positions[active_idx] + hl_off_x
            target_w = word_metrics[active_idx]["width"]

            if highlight_anim == "slide" and active_idx > 0:
                prev_x = word_x_positions[active_idx - 1]
                prev_w = word_metrics[active_idx - 1]["width"]
                wm_cur = word_metrics[active_idx]
                word_dur  = max(wm_cur["end"] - wm_cur["start"], 0.001)
                raw_t     = (current_time - wm_cur["start"]) / word_dur
                # fast ease-out: most of the slide happens in first 40% of the word
                t_ease    = 1.0 - (1.0 - min(max(raw_t * 2.5, 0.0), 1.0)) ** 2
                hl_x = prev_x + (target_x - prev_x) * t_ease
                hl_w = prev_w + (target_w - prev_w) * t_ease

                prev_wm     = word_metrics[active_idx - 1]
                prev_ov     = prev_wm.get("overrides") or {}
                prev_w_scale       = float(prev_ov.get("font_size_scale", 1.0))
                prev_w_bold        = bool(prev_ov["bold"]) if "bold" in prev_ov else config.bold
                prev_w_font_family = prev_ov.get("font_family") or config.font_family
                prev_w_font_path   = prev_ov.get("custom_font_path") or getattr(config, "custom_font_path", None)
                _, _, prev_text_h  = _resolve_scaled_font(
                    prev_w_font_family, prev_w_scale, prev_w_bold, prev_w_font_path,
                )
                hl_h = prev_text_h + (active_text_h - prev_text_h) * t_ease
            else:
                hl_x = target_x
                hl_w = target_w
                hl_h = active_text_h

            # Pill-only offset: applied post-lerp (after jump/slide resolves hl_x)
            # so the pill translates rigidly during slide instead of lerping the
            # offset in — it must never be folded into target_x/prev_x above.
            hl_x += w_hl_off_x

            hl_rgba = _hex_to_rgba(config.active_word_color, hl_alpha)
            # If a dedicated pill_draw was supplied, render the pill there so the
            # caller can composite it under the text shadow (without the pill
            # itself contributing to the shadow alpha).
            _draw_rounded_rect(
                pill_draw if pill_draw is not None else draw,
                (hl_x - h_pad,
                 center_y - hl_h / 2 - h_pad_v + hl_off_y + w_hl_off_y,
                 hl_x + hl_w + h_pad,
                 center_y + hl_h / 2 + h_pad_v + hl_off_y + w_hl_off_y),
                h_rad, hl_rgba,
            )

    for i, wm in enumerate(word_metrics):
        is_active = wm["start"] <= current_time < wm["end"]

        # --- per-word activation progress (0→1 as word plays) ---
        word_dur  = max(wm["end"] - wm["start"], 0.001)
        word_prog = min(max((current_time - wm["start"]) / word_dur, 0.0), 1.0) if is_active else 0.0

        # --- per-word overrides ---
        # CONTRACT: the override keys read below are the authoritative set Pillow
        # honors, together with the ``highlight_*`` reads in the pill block above
        # and the per-word background reads in ``_draw_word_bg_boxes()`` above it
        # (docs/plans/per-word-background.md). They are mirrored (minus
        # ``custom_font_path`` — paths must not leak into HTML) by
        # ``_WORD_OVERRIDE_KEYS`` in hyperframes_caption_html.py and pinned by
        # PILLOW_HONORED_OVERRIDE_KEYS in tests/test_caption_cfg_contract.py.
        # Add/remove an ``ov[...]`` read anywhere here → update BOTH of those.
        ov = wm.get("overrides") or {}
        w_text_color    = _hex_to_rgba(ov["text_color"],        anim_alpha) if "text_color"        in ov else text_color_base
        w_active_color  = _hex_to_rgba(ov["active_word_color"], anim_alpha) if "active_word_color"  in ov else active_color_base
        w_scale         = float(ov.get("font_size_scale", 1.0))
        w_bold          = bool(ov["bold"]) if "bold" in ov else config.bold
        w_font_family   = ov.get("font_family") or config.font_family
        w_font_path     = ov.get("custom_font_path") or getattr(config, "custom_font_path", None)
        w_word_trans    = ov.get("word_transition") or word_transition
        # Per-word position nudge (additive — does not affect layout of next words)
        w_off_x         = float(ov.get("pos_offset_x", 0))
        w_off_y         = float(ov.get("pos_offset_y", 0))
        # Per-word transition sub-settings
        w_bounce        = float(ov.get("bounce_strength",     bounce_strength))
        w_scale_fac     = float(ov.get("scale_factor",        scale_factor))
        w_ul_thick      = int(ov.get("underline_thickness",   ul_thickness))
        w_ul_color      = ov.get("underline_color")
        if w_ul_color is None or w_ul_color == "":
            w_ul_color = ul_color_hex
        w_bounce_px     = text_h * w_bounce
        w_font, w_bbox, w_text_h = _resolve_scaled_font(w_font_family, w_scale, w_bold, w_font_path)

        # --- colour ---
        if w_word_trans == "crossfade":
            fade_in  = min(max((current_time - wm["start"]) / CROSSFADE_DUR, 0.0), 1.0)
            fade_out = min(max((wm["end"] - current_time)   / CROSSFADE_DUR, 0.0), 1.0)
            # Always a NEW tuple, even at blend 0 — so `_word_target` never routes
            # a crossfade word to the gradient layer. The HTML layer animates this
            # word's `color`, which a `background-clip: text` fill would hide, so
            # all three renderers agree that a colour-ANIMATING word stays flat.
            # See docs/caption-parity.md → "Gradient fills".
            color = _lerp_color(w_text_color, w_active_color, fade_in * fade_out)
        elif w_word_trans in ("highlight", "underline", "karaoke", "bounce", "scale"):
            color = w_text_color
        elif w_word_trans == "reveal":
            if current_time < wm["start"]:
                # word not yet spoken — skip drawing entirely
                x += wm["width"]
                if i < len(word_metrics) - 1:
                    x += effective_space_w
                continue
            color = w_active_color if is_active else w_text_color
        elif w_word_trans == "progressive":
            # Every word is on screen from the first frame; a word flips to the
            # active colour when it STARTS and keeps it for the rest of the
            # group — `reveal` without the hiding, `karaoke` without the wipe.
            # Keyed on `start` alone (not `is_active`), so the silence between
            # two words never drops a spoken word back to the base colour.
            color = w_active_color if current_time >= wm["start"] else w_text_color
        elif w_word_trans == "none":
            color = w_text_color
        else:  # instant
            color = w_active_color if is_active else w_text_color

        word_x = x + w_off_x
        word_y = y - (w_text_h - text_h) / 2 + w_off_y  # vertically centre scaled words on the baseline

        # ------------------------------------------------------------------ #
        # BOUNCE — shift active word upward
        # ------------------------------------------------------------------ #
        if w_word_trans == "bounce" and is_active:
            import math
            bounce_t = math.sin(word_prog * math.pi)
            word_y = y - w_bounce_px * bounce_t - (w_text_h - text_h) / 2 + w_off_y
            color = w_active_color

        if w_word_trans == "highlight" and is_active:
            hl_text_hex = gradient.flat_color(
                getattr(config, "highlight_text_color", "") or config.bg_color,
                DEFAULT_BG_COLOR,
            )
            color = _hex_to_rgba(hl_text_hex, anim_alpha)

        if w_word_trans == "scale" and is_active:
            # Render at the scaled font size directly — avoids anti-aliasing
            # artifacts from double-rasterisation and matches Canvas ctx.scale().
            base_size = font.size if hasattr(font, "size") else config.font_size
            sc_size = max(1, round(base_size * w_scale_fac))
            sc_key = (w_font_family, sc_size, w_bold)
            if sc_key not in _font_cache:
                _font_cache[sc_key] = _get_font(w_font_family, sc_size, w_font_path, w_bold)
            sc_font = _font_cache[sc_key]
            sc_bbox = draw.textbbox((0, 0), "Ayg", font=sc_font)
            sc_text_h = sc_bbox[3] - sc_bbox[1]
            sc_word_w = _measure_tracked(wm["word"], sc_font, tracking)

            # Centre the scaled word on the same position as the unscaled word
            word_cx = word_x + wm["width"] / 2
            word_cy = center_y + w_off_y
            sc_x = word_cx - sc_word_w / 2
            sc_y = word_cy - sc_text_h / 2 - sc_bbox[1]

            sc_stroke = _hex_to_rgba(config.stroke_color, anim_alpha) if outline_sw > 0 else None
            _draw_single_word(
                draw, wm["word"], sc_x, sc_y,
                sc_font, w_active_color, tracking, outline_sw, sc_stroke,
            )
            x += wm["width"]
            if i < len(word_metrics) - 1:
                x += effective_space_w
            continue

        if w_word_trans == "karaoke":
            # Already-spoken words stay in active color; future words in text color.
            is_past = current_time >= wm["end"]
            base_color = w_active_color if is_past else w_text_color
            _draw_single_word(_word_target(base_color), wm["word"], word_x, word_y,
                              w_font, base_color, tracking, outline_sw, stroke_rgba)
            if is_active and word_prog > 0:
                pad = outline_sw + 2
                tmp_w = int(wm["width"]) + pad * 2
                tmp_h = int(w_text_h) + pad * 2
                tmp = Image.new("RGBA", (max(tmp_w, 1), max(tmp_h, 1)), (0, 0, 0, 0))
                tmp_draw = ImageDraw.Draw(tmp)
                tmp_stroke = _hex_to_rgba(config.stroke_color, anim_alpha) if outline_sw > 0 else None
                _draw_single_word(
                    tmp_draw, wm["word"], pad, pad - w_bbox[1],
                    w_font, w_active_color, tracking, outline_sw, tmp_stroke,
                )
                fill_w = int(tmp_w * word_prog)
                mask = Image.new("L", (max(tmp_w, 1), max(tmp_h, 1)), 0)
                ImageDraw.Draw(mask).rectangle([0, 0, fill_w, tmp_h], fill=255)
                orig_alpha = tmp.getchannel("A")
                combined = Image.frombytes(
                    "L",
                    (max(tmp_w, 1), max(tmp_h, 1)),
                    bytes(min(a, m) for a, m in zip(orig_alpha.tobytes(), mask.tobytes())),
                )
                tmp.putalpha(combined)
                img.paste(tmp, (int(word_x) - pad, int(word_y + w_bbox[1]) - pad), tmp)
            x += wm["width"]
            if i < len(word_metrics) - 1:
                x += effective_space_w
            continue

        if w_word_trans == "underline" and is_active:
            bar_h    = max(1, w_ul_thick)
            ul_off_y = int(ov.get("underline_offset_y", getattr(config, "underline_offset_y", 2)))
            ul_w_px  = int(ov.get("underline_width",    getattr(config, "underline_width",    0)))
            bar_y    = center_y + w_text_h / 2 + ul_off_y + w_off_y
            ul_hex   = w_ul_color if w_ul_color else config.active_word_color
            bar_rgba = _hex_to_rgba(ul_hex, anim_alpha)
            bar_width = ul_w_px if ul_w_px > 0 else wm["width"]
            bar_x     = word_x + (wm["width"] - bar_width) / 2 if ul_w_px > 0 else word_x
            draw.rectangle(
                [bar_x, bar_y, bar_x + bar_width, bar_y + bar_h],
                fill=bar_rgba,
            )
            color = w_active_color

        _draw_single_word(_word_target(color), wm["word"], word_x, word_y,
                          w_font, color, tracking, outline_sw, stroke_rgba)

        x += wm["width"]
        if i < len(word_metrics) - 1:
            x += effective_space_w


def measure_group_words(config: VideoRenderConfig, font: ImageFont.FreeTypeFont,
                        words: list[dict]) -> list[dict]:
    """Per-word draw metrics for one caption group: advance width plus the timings
    and per-word overrides the drawing code needs. Moved out of ``_render_frame``
    unchanged so a layout check can measure a track without rasterizing a frame
    (``backend/exporters/layout_scan.py``).
    """
    tracking = config.tracking

    def _measure_word(text: str) -> float:
        return _measure_tracked(text, font, tracking)

    def _measure_with_font(text: str, f: ImageFont.FreeTypeFont) -> float:
        return _measure_tracked(text, f, tracking)

    all_metrics: list[dict] = []
    for w in words:
        ov = w.get("overrides") or {}
        w_scale = float(ov.get("font_size_scale", 1.0))
        w_bold  = bool(ov["bold"]) if "bold" in ov else config.bold
        if w_scale != 1.0 or w_bold != config.bold:
            ov_font = _get_font(config.font_family, round(config.font_size * w_scale),
                                getattr(config, "custom_font_path", None), w_bold)
            ww = _measure_with_font(w["word"], ov_font)
        else:
            ww = _measure_word(w["word"])
        all_metrics.append({"word": w["word"], "width": ww, "start": w["start"], "end": w["end"],
                             "overrides": ov if ov else None})
    return all_metrics


def wrap_rows(all_metrics: list[dict], *, effective_space_w: float, max_w_px: float,
              num_lines: int, words_per_group: int, is_rsvp: bool) -> list[list[dict]]:
    """Split one group's word metrics into the rows that get drawn.

    ``num_lines <= 1`` wraps greedily. Above that the words are sliced evenly,
    except that a group no longer than one row of a full ``words_per_group``
    caption stays whole when it fits ``max_w_px`` (issue #71).

    Twins: ``splitIntoRows`` (overlayGeometry.ts) and the "Rows" block of
    hyperframes_caption_html.py, pinned by ``fixtures/row_split_cases.json``.
    """
    rows: list[list[dict]] = []
    total_w = sum(m["width"] for m in all_metrics) + effective_space_w * max(0, len(all_metrics) - 1)
    full_caption_row = -(-words_per_group // max(1, num_lines))  # ceil div
    if is_rsvp:
        # RSVP is a LAYOUT mode: one unwrapped row, however wide, so `lines` is
        # ignored and the pivot column — not `text_align_h` — decides where a word
        # sits *within* the row. `text_align_h` is NOT inert: it still feeds
        # `align_shift_x` below, which moves `row_cx` and therefore the whole band
        # (box, pivot, reticle, fade) whenever `bg_width_extra` opens up slack.
        # See backend/exporters/rsvp_layout.py, which owns the band + pivot.
        rows = [all_metrics]
    elif num_lines <= 1:
        # Greedy word-wrap: if total width exceeds max_width, break into rows
        if total_w > max_w_px and len(all_metrics) > 1:
            row: list[dict] = []
            row_w = 0.0
            for m in all_metrics:
                add_w = (effective_space_w + m["width"]) if row else m["width"]
                if row and row_w + add_w > max_w_px:
                    rows.append(row)
                    row = [m]
                    row_w = m["width"]
                else:
                    row.append(m)
                    row_w += add_w
            if row:
                rows.append(row)
        else:
            rows = [all_metrics]
    elif 0 < len(all_metrics) <= full_caption_row and total_w <= max_w_px:
        rows = [all_metrics]
    else:
        per_row = max(1, -(-len(all_metrics) // num_lines))  # ceil div
        for r in range(num_lines):
            sl = all_metrics[r * per_row:(r + 1) * per_row]
            if sl:
                rows.append(sl)
    return rows


def _render_frame(
    config: VideoRenderConfig,
    font: ImageFont.FreeTypeFont,
    group: Optional[dict],
    current_time: float,
    precomp: Optional[dict] = None,
) -> Image.Image:
    """Render a single frame as RGBA PIL Image.

    ``precomp`` is a caller-owned dict, **one per group**, memoising the parts of
    the frame that do not depend on ``current_time``: the per-word measurements
    here, and the RSVP line layout inside ``rsvp_layout.draw_line``. Everything in
    it is a pure function of ``(config, font, group)``, all three constant for a
    render job, so it is computed on the group's first frame and reused for the
    rest. It matters because an RSVP reel carries a whole run of caption groups
    (``rsvp_reels.py``) — measuring every word of it on every frame is the one
    cost that grows with the reel. ``None`` (a one-off frame, e.g. frame QA or a
    golden test) recomputes everything, which is also what makes it optional
    rather than load-bearing.
    """
    img = Image.new("RGBA", (config.resolution_w, config.resolution_h), (0, 0, 0, 0))

    if group is None:
        return img

    # ---------------------------------------------------------------------------
    # Animation — compute per-frame alpha and y-slide offset
    # ---------------------------------------------------------------------------
    animation      = getattr(config, "animation",          "none")
    anim_dur       = getattr(config, "animation_duration", 0.12)
    word_transition = getattr(config, "word_transition",   "instant")

    age       = current_time - group["start"]   # seconds since group appeared
    remaining = group["end"]   - current_time   # seconds until group disappears

    entry_t = _ease_out(age       / anim_dur) if anim_dur > 0 else 1.0
    exit_t  = _ease_out(remaining / anim_dur) if anim_dur > 0 else 1.0
    phase_t = min(entry_t, exit_t)             # 0 at edges, 1 in the middle

    anim_alpha   = 1.0
    slide_offset = 0.0

    if animation == "fade":
        anim_alpha = phase_t
    elif animation == "slide":
        anim_alpha   = phase_t
        slide_px     = config.resolution_h * 0.04
        entry_slide  = slide_px * (1.0 - entry_t)
        exit_slide   = slide_px * (1.0 - exit_t) * -1.0
        slide_offset = entry_slide if entry_t < 1.0 else exit_slide
    elif animation == "pop":
        anim_alpha = phase_t

    # ---------------------------------------------------------------------------
    # Layout metrics (shared across normal + pop paths)
    # ---------------------------------------------------------------------------
    draw = ImageDraw.Draw(img)

    outline_sw        = config.stroke_width
    tracking          = config.tracking
    extra_word_spacing = config.word_spacing

    effective_space_w = font.getlength(" ") + extra_word_spacing

    all_metrics: Optional[list[dict]] = None if precomp is None else precomp.get("metrics")
    if all_metrics is None:
        all_metrics = measure_group_words(config, font, group["words"])
        if precomp is not None:
            precomp["metrics"] = all_metrics

    bbox    = draw.textbbox((0, 0), "Ayg", font=font)
    text_h  = bbox[3] - bbox[1]
    line_height = getattr(config, "line_height", 1.2)
    row_gap = text_h * (line_height - 1)

    stroke_pad    = outline_sw
    bg_width_extra  = getattr(config, "bg_width_extra",  0)
    bg_height_extra = getattr(config, "bg_height_extra", 0)
    text_offset_x   = getattr(config, "text_offset_x",   0)
    text_offset_y   = getattr(config, "text_offset_y",   0)
    text_align_h    = getattr(config, "text_align_h",    "center")
    text_align_v    = getattr(config, "text_align_v",    "middle")
    # Per-group position override (CustomGroup.position_x/y, None when unset)
    # beats the global config position. Fractions of output resolution.
    gpo_x = group.get("position_x")
    gpo_y = group.get("position_y")
    position_x      = gpo_x if gpo_x is not None else getattr(config, "position_x", 0.5)
    position_y      = gpo_y if gpo_y is not None else config.position_y
    num_lines       = max(1, getattr(config, "lines",     1))

    # Split into rows
    max_width_frac = getattr(config, "max_width", 0.9)
    max_w_px = config.resolution_w * max_width_frac
    is_rsvp = getattr(config, "reading_mode", "wrap") == "rsvp"
    rows = wrap_rows(
        all_metrics,
        effective_space_w=effective_space_w,
        max_w_px=max_w_px,
        num_lines=num_lines,
        words_per_group=config.words_per_group,
        is_rsvp=is_rsvp,
    )

    row_widths = []
    for row in rows:
        rw = sum(m["width"] for m in row) + effective_space_w * max(0, len(row) - 1)
        row_widths.append(rw)
    max_row_w = max(row_widths)

    total_text_h = len(rows) * text_h + (len(rows) - 1) * row_gap

    center_x = config.resolution_w * position_x
    center_y = config.resolution_h * position_y + slide_offset

    # Slack between bg and text grows when bg_*_extra > 0; alignment shifts text
    # within that slack. Center/middle = no shift (current behavior).
    align_shift_x = (-bg_width_extra  / 2) if text_align_h == "left"   else \
                    ( bg_width_extra  / 2) if text_align_h == "right"  else 0
    align_shift_y = (-bg_height_extra / 2) if text_align_v == "top"    else \
                    ( bg_height_extra / 2) if text_align_v == "bottom" else 0

    def _rsvp_band(cx: float) -> "rsvp_layout.CaptionBand":
        """The caption band of the row centred on ``cx``.

        ``cx + align_shift_x + text_offset_x`` is exactly the ``center_x`` that
        ``_draw_all_rows`` hands ``_draw_word_list`` — i.e. the value
        ``rsvp_layout.draw_line`` builds its own band, pivot and reticle from. The
        group background box (below) and the edge-fade mask both go through this
        one helper, so box, band, pivot, reticle and fade cannot drift onto
        different columns.
        """
        return rsvp_layout.caption_band(config, cx + align_shift_x + text_offset_x)

    # Background-box geometry. In RSVP the box frames the caption BAND — the
    # window the line slides inside — unconditionally, never the row: the row is
    # unwrapped and can be far wider than the frame, while a group NARROWER than
    # the band would (with a mere `min()` clamp) get a text-sized box centred on
    # `center_x` even though the text is placed by the *pivot* — a box the caption
    # visibly slides out of. Deriving it from `_rsvp_band` also keeps the box
    # centred on the band when `text_offset_x` / `align_shift_x` move the row.
    if is_rsvp:
        box_band = _rsvp_band(center_x)
        max_row_w = box_band.width
        bg_center_x = box_band.left + box_band.width / 2
    else:
        bg_center_x = center_x

    bg_w = max_row_w + config.bg_padding_h * 2 + stroke_pad * 2 + bg_width_extra
    bg_h = total_text_h + config.bg_padding_v * 2 + stroke_pad * 2 + bg_height_extra
    # `bg_*_extra` is documented as "can be negative to shrink" and is unbounded
    # below, while `bg_padding_*`/`max_width` are only `ge=0` — so a big negative
    # extra can invert the box, and `_draw_rounded_rect` raises ValueError on an
    # inverted rect, killing the whole render job. Same guard, same reason as the
    # per-word boxes (see `_draw_word_bg_boxes`).
    bg_visible = config.bg_opacity > 0 and bg_w > 0 and bg_h > 0

    def _draw_all_rows(tgt_draw: "ImageDraw.ImageDraw", tgt_img: "Image.Image", cx: float, cy: float,
                       pill_draw: "ImageDraw.ImageDraw | None" = None,
                       guide_draw: "ImageDraw.ImageDraw | None" = None,
                       grad_draw: "ImageDraw.ImageDraw | None" = None) -> None:
        top_y = cy - total_text_h / 2 + text_h / 2 + align_shift_y + text_offset_y
        for ri, row in enumerate(rows):
            row_cx = cx + align_shift_x + text_offset_x
            row_cy = top_y + ri * (text_h + row_gap)
            _draw_word_list(tgt_draw, row, font, current_time, config,
                            tracking, effective_space_w, bbox,
                            row_cx, row_cy,
                            outline_sw, word_transition, anim_alpha, tgt_img,
                            pill_draw=pill_draw, guide_draw=guide_draw,
                            grad_draw=grad_draw, static_cache=precomp)

    # ------------------------------------------------------------------ #
    # Gradient fills. `text_color` and `bg_color` accept either a plain hex
    # (the untouched fast path — `spec is None` and nothing below runs) or a
    # `linear-gradient(...)` string. Both gradients are anchored to the
    # **caption block box**: the same rect the background box occupies, padding
    # included, because that rect is the one all three renderers already compute
    # identically. See docs/caption-parity.md → "Gradient fills".
    # ------------------------------------------------------------------ #
    text_gradient = gradient.parse_gradient(config.text_color)
    bg_gradient = gradient.parse_gradient(config.bg_color)
    caption_box = (bg_center_x - bg_w / 2, center_y - bg_h / 2, bg_w, bg_h)

    def _paint_bg_box(tgt_img: "Image.Image", tgt_draw: "ImageDraw.ImageDraw",
                      rect: tuple[float, float, float, float]) -> None:
        """Draw the group background box, flat or gradient-filled."""
        alpha = config.bg_opacity * anim_alpha
        if bg_gradient is None:
            _draw_rounded_rect(
                tgt_draw, rect, config.bg_corner_radius,
                _hex_to_rgba(gradient.flat_color(config.bg_color, DEFAULT_BG_COLOR), alpha),
            )
            return
        # The rounded rect becomes its own layer's alpha — corner
        # anti-aliasing and `bg_opacity` included — which the gradient is then
        # poured through, so the box keeps exactly the shape it has today.
        box_layer = Image.new("RGBA", tgt_img.size, (0, 0, 0, 0))
        _draw_rounded_rect(
            ImageDraw.Draw(box_layer), rect, config.bg_corner_radius,
            (255, 255, 255, int(alpha * 255)),
        )
        tgt_img.alpha_composite(paint_gradient(box_layer, bg_gradient, caption_box))

    # The gradient text layer. Only allocated when `text_color` IS a gradient —
    # a flat colour costs nothing and takes exactly the path it always has. The
    # pop branch and the normal branch are mutually exclusive, so one at a time.
    grad_layer: "Image.Image | None" = None

    def _grad_target(dest: "Image.Image") -> "ImageDraw.ImageDraw | None":
        """Allocate the gradient text layer sized for ``dest``, or ``None``."""
        nonlocal grad_layer
        grad_layer = (
            None if text_gradient is None
            else Image.new("RGBA", dest.size, (0, 0, 0, 0))
        )
        return ImageDraw.Draw(grad_layer) if grad_layer is not None else None

    def _merge_gradient_layer(dest: "Image.Image") -> None:
        """Pour the gradient through the layer's alpha and merge it into ``dest``.

        Merged *before* the drop shadow and the RSVP edge fade, both of which
        read ``dest``'s alpha — so neither has to know gradients exist. The
        gradient never changes alpha, only RGB.
        """
        nonlocal grad_layer
        if grad_layer is None:
            return
        dest.alpha_composite(paint_gradient(grad_layer, text_gradient, caption_box))
        grad_layer = None

    # RSVP edge fade — an alpha ramp over the leftmost/rightmost
    # `rsvp_edge_fade` of the caption band, applied to the caption layers only
    # (never the background box, which frames the band, and never the reticle,
    # which is a fixed guide).
    rsvp_fade = float(getattr(config, "rsvp_edge_fade", 0.0)) if is_rsvp else 0.0

    # ---------------------------------------------------------------------------
    # Pop: render at reduced scale into a temp surface, paste centred
    # ---------------------------------------------------------------------------
    if animation == "pop" and entry_t < 1.0:
        scale = 0.85 + 0.15 * entry_t
        tmp = Image.new("RGBA", (config.resolution_w, config.resolution_h), (0, 0, 0, 0))
        tmp_draw = ImageDraw.Draw(tmp)

        if bg_visible:
            _paint_bg_box(tmp, tmp_draw,
                          (bg_center_x - bg_w / 2, center_y - bg_h / 2,
                           bg_center_x + bg_w / 2, center_y + bg_h / 2))
        if rsvp_fade > 0:
            # Pop has no separate pill/text layers, so the RSVP line goes to its
            # own scratch layer, gets masked, and is composited over the box —
            # the box itself must not fade. The reticle goes straight to `tmp`
            # (`guide_draw`), which is not masked, so the guide stays crisp even
            # when the pivot sits inside the fade ramp; that also puts it behind
            # the whole masked layer rather than only behind the words, the one
            # stacking nuance of this branch.
            pop_text = Image.new("RGBA", (config.resolution_w, config.resolution_h), (0, 0, 0, 0))
            _draw_all_rows(ImageDraw.Draw(pop_text), pop_text, center_x, center_y,
                           guide_draw=tmp_draw,
                           grad_draw=_grad_target(pop_text))
            _merge_gradient_layer(pop_text)
            rsvp_layout.apply_edge_fade(pop_text, _rsvp_band(center_x), rsvp_fade)
            tmp.alpha_composite(pop_text)
        else:
            _draw_all_rows(tmp_draw, tmp, center_x, center_y,
                           grad_draw=_grad_target(tmp))
            _merge_gradient_layer(tmp)

        # Affine transform centred on (center_x, center_y), matching Canvas
        # ctx.translate(cx,cy) → ctx.scale(s,s) → ctx.translate(-cx,-cy).
        # The inverse affine maps destination → source: scale by 1/s around the
        # subtitle centre so the pop shrinks toward the subtitle, not the frame centre.
        inv = 1.0 / scale
        # coefficients for Image.transform AFFINE: (a, b, c, d, e, f)
        # dst(x,y) ← src(a*x + b*y + c, d*x + e*y + f)
        a = inv
        e = inv
        c = center_x * (1 - inv)
        f = center_y * (1 - inv)
        # BICUBIC: Image.transform() only supports NEAREST/BILINEAR/BICUBIC —
        # LANCZOS raises ValueError (crashed every pop-animation render).
        scaled = tmp.transform(
            (config.resolution_w, config.resolution_h),
            Image.AFFINE, (a, 0, c, 0, e, f),
            resample=Image.BICUBIC,
        )
        img.paste(scaled, (0, 0), scaled)
        return img

    # ---------------------------------------------------------------------------
    # Normal draw (none / fade / slide, or pop exit phase)
    # ---------------------------------------------------------------------------
    if bg_visible:
        _paint_bg_box(img, draw,
                      (bg_center_x - bg_w / 2, center_y - bg_h / 2,
                       bg_center_x + bg_w / 2, center_y + bg_h / 2))

    # Render the highlight pill and the text into separate layers so the
    # composite order can be: bg → pill → guide → text-shadow → text. That way the
    # text's drop shadow falls *on top of* the pill (matching the canvas
    # preview, which only attaches `ctx.shadowBlur` to per-word draw calls).
    # `guide_layer` carries RSVP's pivot reticle alone: same place in the stack as
    # the pill layer (behind the text, above the per-word boxes) but NOT masked by
    # the edge fade. Only allocated in RSVP mode — a third full-frame RGBA layer
    # per frame is not free at 1080x1920, and nothing else draws a guide.
    pill_layer = Image.new("RGBA", (config.resolution_w, config.resolution_h), (0, 0, 0, 0))
    pill_draw  = ImageDraw.Draw(pill_layer)
    guide_layer = (Image.new("RGBA", (config.resolution_w, config.resolution_h), (0, 0, 0, 0))
                   if is_rsvp else None)
    guide_draw  = ImageDraw.Draw(guide_layer) if guide_layer is not None else None
    text_layer = Image.new("RGBA", (config.resolution_w, config.resolution_h), (0, 0, 0, 0))
    text_draw  = ImageDraw.Draw(text_layer)
    _draw_all_rows(text_draw, text_layer, center_x, center_y,
                   pill_draw=pill_draw, guide_draw=guide_draw,
                   grad_draw=_grad_target(text_layer))
    # Merge before the fade and the shadow, both of which read `text_layer`'s
    # alpha — the gradient-filled words must already be part of it.
    _merge_gradient_layer(text_layer)

    if rsvp_fade > 0:
        # Mask BOTH caption layers — the words and, on the pill layer, the
        # per-word background boxes — so a box never floats on past the band edge
        # without its word. NOT masked: the group background box (drawn straight
        # onto `img` above, and it frames the band rather than sliding inside it)
        # and `guide_layer`'s reticle (a fixed guide; a pivot inside the ramp must
        # not dim it). Applied BEFORE the shadow is built off the text layer's
        # alpha, so a dissolving word's shadow dissolves too.
        fade_band = _rsvp_band(center_x)
        rsvp_layout.apply_edge_fade(text_layer, fade_band, rsvp_fade)
        rsvp_layout.apply_edge_fade(pill_layer, fade_band, rsvp_fade)

    # Pill goes down first (no shadow — matches preview behavior), then the
    # unmasked guide layer (RSVP's reticle), still behind the text and its shadow.
    img.alpha_composite(pill_layer)
    if guide_layer is not None:
        img.alpha_composite(guide_layer)

    shadow_enabled = getattr(config, "shadow_enabled", False)
    if shadow_enabled:
        shadow_color   = getattr(config, "shadow_color",   "#000000")
        shadow_opacity = float(getattr(config, "shadow_opacity",  0.8))
        shadow_blur    = int(getattr(config, "shadow_blur",     8))
        offset_x       = int(getattr(config, "shadow_offset_x", 3))
        offset_y       = int(getattr(config, "shadow_offset_y", 3))

        # Shadow alpha is built from the TEXT layer only (excludes the pill).
        alpha = text_layer.getchannel("A")
        if shadow_blur > 0:
            # Canvas `ctx.shadowBlur` uses a browser-specific kernel that is
            # roughly 2× the Gaussian sigma. Dividing by 2 is the best
            # approximation; the remaining discrepancy is most visible at
            # blur 1-4px with thin weights. Full parity would require
            # matching the exact browser kernel, which varies across engines.
            alpha = alpha.filter(ImageFilter.GaussianBlur(radius=shadow_blur / 2.0))
        if shadow_opacity < 1.0:
            alpha = alpha.point(lambda p: int(p * shadow_opacity))

        # Shift the alpha mask (single 'L' channel) onto a same-size canvas at
        # (offset_x, offset_y). Shifting the colored RGBA via paste-with-mask
        # would square the alpha at anti-aliased edges and gut the shadow.
        shifted_alpha = Image.new("L", img.size, 0)
        shifted_alpha.paste(alpha, (offset_x, offset_y))

        h = shadow_color.lstrip("#")
        h_r, h_g, h_b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        shadow_layer = Image.new("RGBA", img.size, (h_r, h_g, h_b, 0))
        shadow_layer.putalpha(shifted_alpha)

        img.alpha_composite(shadow_layer)

    # Text goes on top of its own shadow.
    img.alpha_composite(text_layer)

    return img


# ---------------------------------------------------------------------------
# Frame dedup cache (Phase 3)
#
# Between animation windows and word-highlight changes, consecutive frames are
# pixel-identical. _frame_state_key() maps (group, t) to a discrete state key;
# frames sharing a key reuse the already-rendered bytes instead of re-running
# the whole Pillow pipeline. Frames inside continuously-animating windows get
# key=None and are always rendered directly (never cached).
# ---------------------------------------------------------------------------

# Max cached frames. Raw RGBA frames are W*H*4 bytes (~8 MB at 1080x1920), so
# 32 entries cap memory at ~256 MB worst case. In practice only a handful of
# keys are live at once because playback is sequential — old groups' entries
# simply age out of the LRU.
_FRAME_CACHE_MAX_ENTRIES = 32


def _frame_state_key(
    group_index: int,
    group: dict,
    t: float,
    config: VideoRenderConfig,
) -> Optional[tuple]:
    """Return a hashable key that fully determines _render_frame()'s output.

    Returns None when the frame falls inside a continuously-animating window
    (group entry/exit animation, bounce/karaoke active word, crossfade ramp,
    sliding highlight) — such frames must be rendered directly and never cached.

    The group is identified by its index in the groups list (group dicts are
    not hashable and could in principle repeat the same text). All config
    fields are constant for the duration of one render, so they are not part
    of the key.

    This function must stay in lockstep with the time-dependencies of
    _render_frame()/_draw_word_list(): if a new use of `current_time` is added
    there, it must be reflected here (the equivalence test in
    backend/tests/test_render_dedup.py catches divergence).
    """
    # --- group entry/exit animation window (fade / slide / pop) ---
    animation = getattr(config, "animation", "none")
    anim_dur = getattr(config, "animation_duration", 0.12)
    if animation in ("fade", "slide", "pop") and anim_dur > 0:
        age = t - group["start"]
        remaining = group["end"] - t
        # entry_t/exit_t saturate at exactly anim_dur (ease-out clamps), so
        # frames at age >= anim_dur AND remaining >= anim_dur are steady.
        if age < anim_dur or remaining < anim_dur:
            return None

    # --- RSVP: the line's position IS the frame ---
    # RSVP ignores word_transition entirely (rsvp_layout's module docstring), so
    # the per-word Future/Active/Past states below describe nothing it draws. What
    # it draws is decided by two things: which word the line is parked on
    # (`last_started_index` — the same rule that colours it) and whether the line
    # is mid-slide toward it. Keying on the word states instead would be actively
    # WRONG, not merely coarse: the states are constant for the whole time a word
    # is active while `line_x` eases across the first `rsvp_slide_duration` of it,
    # so the first mid-slide frame would be cached and replayed for the rest of
    # the word — the line visibly freezing part-way through every slide.
    if getattr(config, "reading_mode", "wrap") == "rsvp":
        words = group["words"]
        anchor = last_started_index(t, words)
        slide_duration = float(getattr(config, "rsvp_slide_duration", 0.0))
        # Index 0 snaps (line_offset_at never eases into the first word), so only
        # a later anchor has a slide window to sit inside.
        if anchor > 0 and slide_duration > 0 and t - words[anchor]["start"] < slide_duration:
            return None
        return ("rsvp", group_index, anchor)

    base_transition = getattr(config, "word_transition", "instant")
    highlight_anim = getattr(config, "highlight_animation", "jump")

    # --- per-word discrete state: Future / Active / Past ---
    # This captures everything the steady-state draw reads from t:
    # is_active (instant/highlight/underline/scale colour + pill position),
    # is_past (karaoke), "already started" (reveal, progressive), crossfade
    # plateau value.
    # A word whose effective transition is "none" always draws in the base
    # text colour regardless of A/P/F, so it gets a constant state char ("N")
    # instead — this lets an all-"none" group collapse to a single cached
    # frame for its whole visible span instead of re-keying at every word
    # boundary.
    states: list[str] = []
    first_active = -1
    for i, w in enumerate(group["words"]):
        ov = w.get("overrides") or {}
        w_trans = ov.get("word_transition") or base_transition
        is_active = w["start"] <= t < w["end"]
        if is_active:
            if first_active < 0:
                first_active = i
            # These transitions interpolate continuously for the whole time
            # the word is active (sin bounce / karaoke fill wipe).
            if w_trans in ("bounce", "karaoke"):
                return None
        if w_trans == "crossfade":
            # fade_in ramps over [start, start+DUR) — at exactly t==start the
            # word is "active" but fade_in is still 0 (text colour), which
            # differs from the plateau (fade_in==1), so it must stay uncached.
            # fade_out ramps over (end-DUR, end); at t==end the word is already
            # in the past state with the same colour as any later past frame.
            if w["start"] <= t < w["start"] + _CROSSFADE_DUR:
                return None
            if w["end"] - _CROSSFADE_DUR < t < w["end"]:
                return None
        if w_trans == "none":
            states.append("N")
        elif w_trans == "progressive":
            # Reads `start` only: a spoken word looks the same whether it is
            # still being said or already over, so Active and Past share one
            # state ("S") and the silence between words costs no re-render.
            states.append("S" if t >= w["start"] else "F")
        else:
            states.append("A" if is_active else ("P" if t >= w["end"] else "F"))

    # --- sliding highlight pill: eases during the first 40% of the word ---
    # (t_ease = 1-(1-clamp(raw_t*2.5))^2 saturates exactly at raw_t >= 0.4).
    # Conservative: _draw_word_list computes active_idx per wrapped row, so a
    # row-initial active word would not actually slide — we still mark it
    # uncacheable, which only costs a direct render, never a wrong frame.
    if first_active > 0:
        aw = group["words"][first_active]
        ov = aw.get("overrides") or {}
        eff_trans = ov.get("word_transition") or base_transition
        if eff_trans == "highlight" and highlight_anim == "slide":
            word_dur = max(aw["end"] - aw["start"], 0.001)
            if (t - aw["start"]) / word_dur * 2.5 < 1.0:
                return None

    return (group_index, tuple(states))


class _FrameSource:
    """Produces overlay frame bytes with frame-dedup caching.

    Owns the frame→group mapping, the blank-frame fast path, and an LRU cache
    of steady-state frames keyed by _frame_state_key(). Used by both
    _render_overlay (batched, via a ThreadPool) and _render_baked (sequential),
    and driven directly by the equivalence test so the exact production
    key+cache logic is what gets verified.

    Thread-safety: the cache is only read/written from the caller's thread;
    worker threads only execute the pure render function.
    """

    def __init__(
        self,
        config: VideoRenderConfig,
        font: ImageFont.FreeTypeFont,
        groups: list[dict],
        total_frames: int,
    ) -> None:
        self.config = config
        self.font = font
        self.groups = groups
        # Pre-render the blank frame — reused for every frame with no active
        # group (gaps between subtitle groups).
        self.blank_bytes = _render_frame(config, font, None, 0.0).tobytes()
        self._cache: OrderedDict[tuple, bytes] = OrderedDict()
        # One `precomp` dict per group — the time-independent half of a frame
        # (word measurements, and in RSVP the line layout). See _render_frame.
        # Written from worker threads: both would compute the same value from the
        # same constant inputs, so a race duplicates work and never corrupts.
        self._precomp: list[dict] = [{} for _ in groups]
        # Stats (exposed for tests / benchmarks)
        self.hits = 0
        self.misses = 0
        self.uncached_renders = 0
        self.blank_frames = 0

        # Pre-build frame→group-index lookup so workers don't need to search.
        self.frame_group_indices: list[Optional[int]] = []
        gi = 0
        for fn in range(total_frames):
            t = fn / config.fps
            while gi < len(groups) and groups[gi]["end"] < t:
                gi += 1
            if gi < len(groups) and groups[gi]["start"] <= t:
                self.frame_group_indices.append(gi)
            else:
                self.frame_group_indices.append(None)

    # -- low-level helpers ---------------------------------------------------

    def frame_key(self, fn: int) -> Optional[tuple]:
        gi = self.frame_group_indices[fn]
        if gi is None:
            return None
        return _frame_state_key(gi, self.groups[gi], fn / self.config.fps, self.config)

    def render_frame_bytes(self, fn: int) -> bytes:
        """Render frame `fn` from scratch (pure; safe to run in a worker)."""
        gi = self.frame_group_indices[fn]
        if gi is None:
            return self.blank_bytes
        t = fn / self.config.fps
        return _render_frame(
            self.config, self.font, self.groups[gi], t, self._precomp[gi]
        ).tobytes()

    def _cache_get(self, key: tuple) -> Optional[bytes]:
        data = self._cache.get(key)
        if data is not None:
            self._cache.move_to_end(key)
        return data

    def _cache_store(self, key: tuple, data: bytes) -> None:
        self._cache[key] = data
        self._cache.move_to_end(key)
        while len(self._cache) > _FRAME_CACHE_MAX_ENTRIES:
            self._cache.popitem(last=False)

    # -- overlay path (batched, ThreadPool) -----------------------------------

    def _overlay_bytes_batch(self, pool, frame_range) -> dict[int, Optional[bytes]]:
        """Resolve overlay bytes for a batch, deduplicating identical frames.

        Returns {frame_number: rgba_bytes or None}, where None marks a frame
        with no active group. Cache lookups happen before submitting to the
        pool; frames within the batch that share a not-yet-rendered key
        piggyback on a single future.

        Shared by render_batch (overlay path, which substitutes the blank
        frame) and composite_batch (baked path, which skips blanks entirely),
        so both encoders go through one copy of the key+cache logic.
        """
        results: dict[int, Optional[bytes]] = {}
        submitted: dict[tuple, object] = {}  # key -> Future
        waiters: list[tuple[int, Optional[tuple], object]] = []  # (fn, store_key, fut)

        for fn in frame_range:
            if self.frame_group_indices[fn] is None:
                self.blank_frames += 1
                results[fn] = None
                continue
            key = self.frame_key(fn)
            if key is None:
                # Continuously-animating frame — render directly, never cache.
                self.uncached_renders += 1
                waiters.append((fn, None, pool.submit(self.render_frame_bytes, fn)))
                continue
            cached = self._cache_get(key)
            if cached is not None:
                self.hits += 1
                results[fn] = cached
                continue
            in_flight = submitted.get(key)
            if in_flight is not None:
                # Same state already rendering in this batch — share the result.
                self.hits += 1
                waiters.append((fn, None, in_flight))
                continue
            self.misses += 1
            fut = pool.submit(self.render_frame_bytes, fn)
            submitted[key] = fut
            waiters.append((fn, key, fut))

        for fn, store_key, fut in waiters:
            _check_cancel()
            data = fut.result()
            results[fn] = data
            if store_key is not None:
                self._cache_store(store_key, data)
        return results

    def render_batch(self, pool, frame_range) -> dict[int, bytes]:
        """Render a batch of overlay frames.

        Returns {frame_number: rgba_bytes} for every frame in `frame_range` —
        the caller writes them to ffmpeg stdin strictly in order.
        """
        return {
            fn: self.blank_bytes if data is None else data
            for fn, data in self._overlay_bytes_batch(pool, frame_range).items()
        }

    # -- baked path (batched, ThreadPool) -------------------------------------

    def composite_batch(
        self, pool, raw_frames: list[tuple[int, bytes]]
    ) -> dict[int, bytes]:
        """Composite decoded source frames with their overlays, in parallel.

        `raw_frames` is [(frame_number, rgb24_bytes)] straight off the decoder;
        the result is {frame_number: rgb24_bytes} ready for the encoder. Both
        the overlay render and the alpha composite run on `pool`, which is why
        the baked path is no longer bound to one core.

        A frame with no active group passes its decoded bytes through
        untouched: compositing a fully transparent overlay is a no-op, so the
        RGB->PIL->RGB round trip would be pure waste.
        """
        size = (self.config.resolution_w, self.config.resolution_h)
        overlays = self._overlay_bytes_batch(pool, [fn for fn, _ in raw_frames])

        def _composite(raw: bytes, overlay_bytes: bytes) -> bytes:
            src = Image.frombytes("RGB", size, raw)
            overlay = Image.frombytes("RGBA", size, overlay_bytes)
            src.paste(overlay, (0, 0), overlay)
            return src.tobytes()

        results: dict[int, bytes] = {}
        pending: list[tuple[int, object]] = []
        for fn, raw in raw_frames:
            overlay_bytes = overlays[fn]
            if overlay_bytes is None:
                results[fn] = raw
            else:
                pending.append((fn, pool.submit(_composite, raw, overlay_bytes)))

        for fn, fut in pending:
            _check_cancel()
            results[fn] = fut.result()
        return results

    # -- baked path (single frame) --------------------------------------------

    def overlay_image(self, fn: int) -> Optional[Image.Image]:
        """Return the overlay frame as an RGBA image, or None for blank frames."""
        gi = self.frame_group_indices[fn]
        if gi is None:
            self.blank_frames += 1
            return None
        key = self.frame_key(fn)
        if key is None:
            self.uncached_renders += 1
            t = fn / self.config.fps
            return _render_frame(
                self.config, self.font, self.groups[gi], t, self._precomp[gi]
            )
        data = self._cache_get(key)
        if data is not None:
            self.hits += 1
        else:
            self.misses += 1
            data = self.render_frame_bytes(fn)
            self._cache_store(key, data)
        # frombytes is a plain buffer copy — far cheaper than re-rendering.
        return Image.frombytes(
            "RGBA", (self.config.resolution_w, self.config.resolution_h), data
        )


# ---------------------------------------------------------------------------
# Video encoder
#
# FFmpeg argument construction and encode/mux subprocess pipelines
# (_render_overlay, _render_baked, and the BT.709 constants they share) live
# in backend/exporters/ffmpeg_encode.py — see that module's docstring. This
# file keeps only the orchestration entry point (render_subtitle_video),
# which builds groups/font/duration and dispatches to the encode module.
# ---------------------------------------------------------------------------


def render_subtitle_video(
    result: TranscriptionResult,
    config: VideoRenderConfig,
    output_dir: str,
    on_progress: Optional[Callable[[ProgressUpdate], None]] = None,
    source_video_path: Optional[str] = None,
    custom_groups: Optional[list[dict]] = None,
    name_suffix: str = "",
) -> str:
    """Render subtitle video — overlay (transparent) or baked onto source.

    ``name_suffix`` is inserted between the source stem and the render's own
    suffix (``clip`` + ``.pl`` -> ``clip.pl_subtitles.mov``) so one source can
    hold a rendered file per caption track. It reaches a filename, so callers
    must take it from a pattern-validated field (``VideoRenderRequest``), never
    from a raw client string.

    Returns the path to the output video file.
    """
    _reset_cancel()
    ffmpeg_path = _find_ffmpeg()

    # Local import: hyperframes_project imports from this module, so importing
    # it at module scope here would be circular. resolve_output_dir sandboxes
    # a client-supplied output_dir the same way /api/export-hyperframes does —
    # a non-absolute/unusable value falls back to the folder next to the
    # source media instead of being honoured literally.
    from backend.exporters.hyperframes_project import resolve_output_dir
    output_dir = resolve_output_dir(output_dir, result.audio_path)

    os.makedirs(output_dir, exist_ok=True)
    stem = Path(result.audio_path).stem + name_suffix

    is_baked = config.render_mode == "baked"

    if is_baked:
        ext = ".mp4"
    elif config.output_format == "webm":
        ext = ".webm"
    elif config.output_format == "mp4":
        ext = ".mp4"
    else:
        ext = ".mov"

    suffix = "_subtitled" if is_baked else "_subtitles"
    output_path = str(Path(output_dir) / f"{stem}{suffix}{ext}")

    groups = groups_for_render(result, config, custom_groups)
    if not groups:
        raise ValueError("No subtitle data to render")

    # Use the actual media duration so the full video is rendered, not just
    # up to the last subtitle. Fall back to result.duration, then to subtitles.
    # NB: `groups[-1]["end"]` is already held by `last_group_hold`, so this last
    # resort compounds to roughly original-end + hold + 1.0. Intentional and
    # harmless — it is only reached when both ffprobe and result.duration fail.
    duration = (
        _probe_duration(ffmpeg_path, result.audio_path)
        or result.duration
        or groups[-1]["end"] + 1.0
    )
    font = _get_font(config.font_family, config.font_size, getattr(config, 'custom_font_path', None), bold=config.bold)

    def _report(msg: str, pct: float, status: JobStatus = JobStatus.RENDERING) -> None:
        if on_progress:
            on_progress(ProgressUpdate(
                status=status, progress=pct, message=msg
            ))

    _report("Starting render…", 0)

    # Local import: ffmpeg_encode imports _FrameSource/_check_cancel from this
    # module at module scope, so importing it back at module scope here would
    # be circular (same pattern as the resolve_output_dir import above).
    from backend.exporters.ffmpeg_encode import _render_baked, _render_overlay

    if is_baked:
        return _render_baked(
            ffmpeg_path, source_video_path, output_path, config, groups,
            duration, font, _report,
        )
    else:
        return _render_overlay(
            ffmpeg_path, output_path, config, groups, duration, font, _report,
        )
