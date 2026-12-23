"""CapForge MCP server — Milestone A (live transcript editing).

Run over stdio from an MCP client (Claude Desktop / Claude Code):

    .venv-dev/bin/python -m mcp_server.server

The agent operates the *running* CapForge app: edits go through the token-guarded
/api/agent/* endpoints, and the backend broadcasts so the open UI updates live.
"""

from __future__ import annotations

from typing import Literal, Optional

from mcp.server.fastmcp import FastMCP, Image
from pydantic import BaseModel, Field

from . import channel_tools, collection_tools
from . import library, publish, publish_guide, tracks
from .cleanup import remove_fillers
from .client import CapForgeClient
from .knowledge import HYPERFRAMES

# Every confirmed write — `apply_preset` here, the caption-track commands in
# tracks.py — reads the UI-state mirror back, and the renderer pushes it on a
# 300ms debounce. Poll a little faster than that, and give up well before an
# agent would consider the call hung. Defined next to the shared confirm-by-poll
# machinery, aliased here under the names this module has always used.
from .tracks import CONFIRM_POLL as _CONFIRM_POLL
from .tracks import CONFIRM_TIMEOUT as _CONFIRM_TIMEOUT
from .transcript_edits import TranscriptEditor, edit_transcript

mcp = FastMCP("capforge")
_client = CapForgeClient()
_transcript = TranscriptEditor()


class WordEdit(BaseModel):
    """A single token edit located by segment + word index."""
    segment: int = Field(description="Segment index (from get_transcript)")
    word: int = Field(description="Word index within that segment")
    new: str = Field(default="", description="Replacement word (ignored for op='delete')")
    op: Literal["replace", "delete"] = Field(
        default="replace",
        description=(
            "'replace' swaps the word text; 'delete' removes the token. A merge = a "
            "'replace' on the survivor + a 'delete' on the neighbor in the same edits list."
        ),
    )


class WordEmphasis(BaseModel):
    """Per-word style override located by group + word index.

    Both indices are into `get_ui_state(include_groups=True)` — group position in
    `groups`, word position in that group's `words`.
    """
    group: int = Field(description="Group index (from get_ui_state(include_groups=True).groups)")
    word: int = Field(description="Word index within that group")
    overrides: dict = Field(
        description=(
            "snake_case overrides, e.g. {\"font_size_scale\": 1.4}, "
            "{\"word_transition\": \"bounce\"}, {\"active_word_color\": \"#FF3366\"}, "
            "{\"scale_factor\": 1.3}"
        )
    )


# --- Read tools -----------------------------------------------------------

@mcp.tool()
def get_status() -> dict:
    """Current backend job status (idle / transcribing / rendering / …)."""
    return _client.get_status()


@mcp.tool()
def get_hyperframes_status() -> dict:
    """Preflight the HyperFrames CLI before rendering.

    Returns `{ cli_version, compat_ok, compat_reasons }`. `compat_ok` is
    tri-state: `true` (compatible), `false` (too old), or `null` (version unknown
    / probe failed — a render still proceeds, degrading gracefully).
    `compat_reasons[0]` is the user-facing remediation message ONLY when
    `compat_ok` is `false`; when `compat_ok` is `null` the reasons list is empty,
    so do not treat it as guidance. Check this before a co-author render so a
    stale CLI surfaces as a clear message instead of a mid-render failure.
    """
    return _client.get_hyperframes_status()


@mcp.tool()
def get_transcript(segments_only: bool = False) -> dict:
    """Return the current transcript with segment + word indices.

    Captions render from the *words*, so use these indices with `update_words`
    to make a fix that actually appears on screen.

    Pass `segments_only=True` for a review/grammar/spell pass — it returns just
    `{index, start, end, text, speaker}` per segment (no `words[]`), which is far
    cheaper on long transcripts. Then re-read with the default (full) form only
    when you need word indices to call `update_words`.
    """
    if segments_only:
        result = _client.get_result(words=False)
        segments = [
            {
                "index": si,
                "start": seg["start"],
                "end": seg["end"],
                "text": seg["text"],
                "speaker": seg.get("speaker"),
            }
            for si, seg in enumerate(result.get("segments", []))
        ]
        # `duration` rides along: it is what a chapter/description pass needs, and
        # re-reading the full (words-included) transcript just to learn it would
        # defeat the point of this cheap shape.
        return {
            "language": result.get("language"),
            "duration": result.get("duration"),
            "segments": segments,
        }
    result = _client.get_result()
    _transcript.remember(result)
    segments = []
    for si, seg in enumerate(result.get("segments", [])):
        segments.append({
            "index": si,
            "start": seg["start"],
            "end": seg["end"],
            "text": seg["text"],
            "speaker": seg.get("speaker"),
            "words": [
                {"index": wi, "word": w["word"], "start": w["start"], "end": w["end"]}
                for wi, w in enumerate(seg.get("words", []))
            ],
        })
    return {"language": result.get("language"), "segments": segments}


# --- Write tools (live UI update) ----------------------------------------

@mcp.tool()
def update_words(edits: list[WordEdit]) -> dict:
    """Replace, delete, or merge words (spelling/homophone fixes, cleanup). Updates live UI.

    Locate words with `get_transcript`, then pass edits:
      - replace: `[{"segment": 0, "word": 3, "new": "their"}]` (op defaults to "replace").
      - delete:  `[{"segment": 0, "word": 4, "op": "delete"}]` — removes the token; its
        time span is absorbed into the adjacent surviving word (no caption gap).
      - merge:   replace the survivor + delete the neighbor in ONE call, e.g.
        `[{"segment": 0, "word": 3, "new": "ChatGPT"}, {"segment": 0, "word": 4, "op": "delete"}]`
        merges "chat GPT" -> "ChatGPT" spanning [first.start, second.end].

    Edits the *open* session. For a video you found in the library, call
    `open_video(video_id)` first — a stored record's transcript is read-only.

    The user may be editing too. If a segment you target changed since your last
    `get_transcript()`, nothing is applied and the error says to read it again.
    """
    count = _transcript.update_words(_client, [e.model_dump() for e in edits])
    return {"status": "ok", "words_changed": count}


@mcp.tool()
def remove_filler_words(extra_fillers: Optional[list[str]] = None) -> dict:
    """Remove disfluencies (um, uh, er, …) from the captions. Updates live UI.

    Timestamps are preserved (no resync). Pass `extra_fillers` to add words like
    "like" or "you know" that aren't removed by default.

    Edits the *open* session. For a video you found in the library, call
    `open_video(video_id)` first — a stored record's transcript is read-only.
    """
    fillers = None
    if extra_fillers:
        from .cleanup import DEFAULT_FILLERS
        fillers = list(DEFAULT_FILLERS) + list(extra_fillers)
    _, removed = edit_transcript(_client, lambda result: remove_fillers(result, fillers))
    return {"status": "ok", "words_removed": removed}


# --- Job tools ------------------------------------------------------------

def _library_record(audio_path: str) -> dict:
    """The library record for a freshly transcribed file: `{"video_id": …}`.

    Log-and-continue, deliberately: the transcript is the primary result of
    `transcribe`, so a library failure comes back as a `library_error` key
    alongside it rather than as a raised error that would hide the transcript.
    """
    try:
        record = _client.library_create(audio_path) or {}
    except Exception as exc:
        return {"library_error": f"No library record was created for {audio_path}: {exc}"}
    video_id = record.get("id")
    return {"video_id": video_id} if video_id else {
        "library_error": f"CapForge returned no record id for {audio_path}"
    }


@mcp.tool()
def transcribe(
    audio_path: str,
    language: Optional[str] = None,
    model: Optional[str] = None,
    diarize: bool = False,
    output_dir: str = "output",
) -> dict:
    """Start transcription of a media file. Blocks until done (can take minutes).

    `model` picks the Whisper model ("tiny", "base", "small", "large-v3-turbo");
    omit it to use the model chosen at install time or matched to the hardware.
    A model that is not on disk yet is downloaded on first use.

    Also creates the video's library record and returns its `video_id`, so the
    dossier tools (`get_video`, `set_video_meta`) can address it afterwards.
    """
    payload = {
        "audio_path": audio_path,
        "language": language,
        "enable_diarization": diarize,
        "output_dir": output_dir,
    }
    # Only send `model` when set — the backend reads a missing key as "auto",
    # while an explicit null fails ModelSize validation.
    if model:
        payload["model"] = model
    result = _client.transcribe(payload)
    return {**result, **_library_record(audio_path)} if isinstance(result, dict) else result


@mcp.tool()
def load_video(path: str) -> dict:
    """Load a video into the open CapForge app and start transcribing it.

    This is how a batch run begins each video: it drives the visible app the way
    dropping a file in would, so the transcript, style and render all stay in the
    UI where you can watch and correct them.

    Returns immediately once the app accepts the file — transcription runs in the
    background. Poll `get_status()` until it reports done, then use
    `get_transcript()`. Replacing an already-loaded video resets the previous
    project's groups and style, so nothing leaks between batch items.

    Errors if the path is not a file, if a job is already running, or if CapForge
    is not open. Prefer this over `transcribe`, which bypasses the UI.
    """
    response = _client.send_command("load_video", {"path": path}) or {}
    loaded = {"status": "ok", "loading": path, "next": "poll get_status() until done"}
    # The backend creates the library record for the file it just loaded and
    # returns its id; it is absent only if that write failed (the load still
    # happened). Pass it through so the agent can write the dossier later.
    video_id = response.get("video_id") if isinstance(response, dict) else None
    return {**loaded, "video_id": video_id} if video_id else loaded


@mcp.tool()
def export(
    formats: list[str], output_dir: str = "output", track_id: Optional[str] = None
) -> dict:
    """Export the current transcript (e.g. ["srt_word", "ass", "json"]).

    `track_id` exports one caption track instead (see `get_ui_state().tracks`):
    its own captions and timings, written as `<name>.<lang>.srt`. The source
    track exports exactly as it always did.
    """
    payload: dict = {"formats": formats, "output_dir": output_dir}
    if track_id:
        entry = tracks.resolve_track(_client.get_ui_state() or {}, track_id)
        if tracks.is_error(entry):
            return entry
        # The track's own render groups are what it exports, so the subtitle file
        # and the burned-in captions can never disagree.
        track = tracks.export_track_payload(entry)
        if track is not None:
            if not track["segments"]:
                return {
                    "status": "error",
                    "error": f"{entry.get('label')!r} has no captions written yet.",
                    "hint": "Translate it with set_track_text first, then export.",
                }
            payload["track"] = track
    return _client.export(payload)


# --- Style & emphasis (live UI) ------------------------------------------

@mcp.tool()
def get_ui_state(include_groups: bool = False) -> dict:
    """Current renderer style + preset names + the caption-track inventory.

    Returns `{screen, settings, groupCount, presets, presetsDetail,
    appliedPreset, render}`. Use `settings` (camelCase keys) with `set_style`
    and `presetsDetail` with `apply_preset`.

    `screen` is "file" (nothing loaded), "progress" (transcribing) or "results".
    `appliedPreset` names the preset the current style is based on — it is
    sticky, surviving later `set_style` tweaks, and a new caption track inherits
    it from the source. `render` is the resolved snake_case render body the
    `render` tool submits, minus its `custom_groups` (a count stands in for
    them; the `render` tool reads the full body itself).

    CHEAP BY DEFAULT. The display groups are left out, because every word of
    them rides along and a long video answers with hundreds of thousands of
    characters. `include_groups=True` returns them with each group's word *text*
    only — which is what `emphasize` needs, since it addresses a word by its
    index inside a group. Word timings are `get_transcript`'s.

    All of the above describes the **active caption track**. `tracks` is the
    inventory of every language tab (`activeTrackId` says which one is showing)
    with its counters; each track's captions and render body are deliberately
    left out — read one track's captions with `get_track`.
    """
    return tracks.project_ui_state(
        _client.get_ui_state() or {}, include_groups=include_groups
    )


def _preset_names(state: dict) -> dict:
    """Split the mirrored preset names into user/builtin, tolerating old shapes."""
    detail = state.get("presetsDetail") or {}
    if detail:
        return {
            "user": list(detail.get("user") or []),
            "builtin": list(detail.get("builtin") or []),
        }
    # Older renderer: only the flat builtin list was mirrored.
    return {"user": [], "builtin": list(state.get("presets") or [])}


@mcp.tool()
def list_presets() -> dict:
    """Style presets available in the open app.

    Returns `{"user": [...], "builtin": [...]}`. User presets are the ones saved
    from the Presets menu in the app (including any imported `.cfpreset`); they
    may carry a custom font. Either kind can be passed to `apply_preset`.
    """
    return _preset_names(_client.get_ui_state())


@mcp.tool()
def set_style(patch: dict, track_id: Optional[str] = None) -> dict:
    """Change global subtitle style. Updates the live UI.

    `patch` uses camelCase StudioSettings keys (see `get_ui_state().settings`),
    e.g. {"fontSize": 84}, {"posY": 70}, {"textColor": "#FFFFFF"},
    {"wordStyle": "highlight"}, {"animationType": "pop"}. Unknown keys are ignored.

    `wordStyle` is one of `none`, `instant`, `crossfade`, `highlight`, `underline`,
    `bounce`, `scale`, `karaoke`, `reveal`, `progressive`. `progressive` shows the
    whole caption in `textColor` and turns each word to `activeColor` as it is
    said, keeping it there (dim-to-bright read-along); set those two colours with it.

    UNITS ARE NOT UNIFORM. Read the current value from `get_ui_state().settings`
    first and match its scale:

    * 0–100 percentages: `bgOpacity`, `maxWidth`, `posX`, `posY`, `animDuration`,
      and the RSVP band fractions `rsvpPivotX` (0–100) and `rsvpEdgeFade` (0–50).
    * 0–1 fractions: `shadowOpacity`, `highlightOpacity`, `rsvpContextOpacity`.
      These three are the ones where writing 90 by analogy with `bgOpacity` is the
      classic mistake, so the app re-reads a value in (1, 100] as a percentage
      (90 → 0.9) rather than clamping it to 1.
    * PLAIN SECONDS, never fractions: `gapCloseThreshold`, `lastGroupHold`,
      `rsvpSlideDuration`. A 1.5 here means 1.5 seconds and stays 1.5.
    * `bounceStrength` is a fraction OF FONT SIZE with no upper bound, so 1.5 is
      legal and is NOT re-read as a percentage.

    Non-numeric: `readingMode` is `'wrap' | 'rsvp'` (RSVP is the Spritz
    speed-reading layout — one sliding line, not a `wordStyle` value);
    `rsvpFocusColor` is a hex colour; `rsvpReticle` is a bool. An unrecognised
    value for any of these is rejected and leaves the current setting alone.

    Out-of-range numbers are clamped by the app, so re-read the state if the exact
    value matters.

    Style is per caption track: `track_id` styles one language tab (see
    `get_ui_state().tracks`); omitted, it styles the active tab.
    """
    payload: dict = {"patch": patch}
    if track_id:
        payload["track_id"] = track_id
    _client.send_command("set_settings", payload)
    return {"status": "ok", **({"track_id": track_id} if track_id else {})}


@mcp.tool()
def apply_preset(name: str, track_id: Optional[str] = None) -> dict:
    """Apply a style preset by name — user-saved or built-in (see `list_presets`).

    Matching is case-insensitive; a user preset wins over a built-in of the same
    name. Built-ins are: YouTube Bold, TikTok Pop, Minimal White, Highlight Pill,
    Karaoke Neon, Subtitles (Clean), Reveal Dark.

    Blocks until the app confirms the preset was applied, so it is safe to call
    `render` immediately afterwards. Returns `{"status": "ok", "applied": name}`
    on success, or `{"status": "unconfirmed", ...}` — check the hint, the usual
    cause is a name that matches no preset, or the app not being on a loaded
    project (style commands need the results screen).

    `track_id` applies the preset to one caption track (see `get_ui_state().tracks`)
    and confirms against *that* track's `appliedPreset`; omitted, it is the
    active tab's style that changes.
    """
    payload: dict = {"name": name}
    if track_id:
        payload["track_id"] = track_id
    _client.send_command("apply_preset", payload)

    # The renderer applies the preset, then mirrors its state back on a 300ms
    # debounce. Poll for the echo rather than sleeping a fixed amount — this is
    # the whole reason a batch run can trust `render` to use the right style.
    def _applied(state: dict) -> Optional[str]:
        if track_id:
            entry = tracks.resolve_track(state, track_id)
            value = None if tracks.is_error(entry) else entry.get("appliedPreset")
        else:
            value = state.get("appliedPreset")
        return value if isinstance(value, str) else None

    def _matches(state: dict) -> bool:
        applied = _applied(state)
        return applied is not None and applied.strip().lower() == name.strip().lower()

    matched, state = tracks.poll_mirror(
        _client, _matches, timeout=_CONFIRM_TIMEOUT, poll=_CONFIRM_POLL
    )
    if matched:
        return {
            "status": "ok",
            "applied": _applied(state) or name,
            **({"track_id": track_id} if track_id else {}),
        }

    names = _preset_names(state) if state else {"user": [], "builtin": []}
    hint = tracks.confirm_hint(
        state,
        subject="the preset",
        preset=name,
        known_presets=tuple([*names["user"], *names["builtin"]]),
    )
    return {"status": "unconfirmed", "requested": name, "hint": hint}


@mcp.tool()
def emphasize(edits: list[WordEmphasis]) -> dict:
    """Style individual words (make keywords bigger / different animation/color).

    Locate words with `get_ui_state(include_groups=True).groups`, then pass
    edits like
    `[{"group": 0, "word": 2, "overrides": {"font_size_scale": 1.4,
       "word_transition": "bounce", "active_word_color": "#FF3366"}}]`.
    Updates the live preview and survives to render.
    """
    _client.send_command("set_word_overrides", {"edits": [e.model_dump() for e in edits]})
    return {"status": "ok", "words_styled": len(edits)}


# --- Vision QA -----------------------------------------------------------

@mcp.tool()
def render_frame(t: float, composite: bool = True, track_id: Optional[str] = None) -> Image:
    """Render the subtitle frame at time `t` (seconds) and return it as an image
    so you can SEE the result and critique the design.

    composite=True (default) overlays the captions on the actual video frame —
    use it to check text-over-face and contrast. composite=False returns the
    transparent overlay only. Reflects the live style, so call it after
    set_style / apply_preset / emphasize to see your change.

    `track_id` previews one caption track (see `get_ui_state().tracks`) without
    switching the app to it; omitted, it is the active tab.
    """
    return Image(data=_client.get_frame(t, composite, track_id), format="png")


@mcp.tool()
def preview_hyperframes_frame(t: float) -> Image:
    """Preview ONE HyperFrames frame at time `t` (seconds) — the current caption
    style (native OR your custom one), composited over the video.

    Fast (one frame, not a full render), so use it to SEE and iterate on a caption
    style you authored with set_custom_caption_style, or on a co-authored
    composition, before committing to render_hyperframes. NOTE: the separate
    `render_frame` tool is the CLASSIC (Pillow) preview and does NOT reflect
    HyperFrames styles — use THIS to see HyperFrames output.
    """
    return Image(data=_client.preview_hyperframes_frame(t), format="png")


@mcp.tool()
def check_layout(
    t: float,
    platform: str = "off",
    track_id: Optional[str] = None,
    scan: bool = False,
    max_lines: int = 2,
) -> dict:
    """Mechanical layout read — no visual judgment (use `render_frame` for that).

    Default (`scan=False`), at time `t`: the caption bounding box, whether it
    touches the frame edge, and (platform = tiktok/reels/shorts) advisory
    safe-zone violations. Safe zones are guidance, not errors — text may sit
    over them intentionally.

    `scan=True` ignores `t` and measures EVERY caption group in the track at
    once, returning the ones that wrap past `max_lines` (default 2) or run wider
    than the caption box, each with its `group_id`, `text` and `lines`. It
    measures instead of rendering, so a whole track takes milliseconds.

    That scan is the QA pass for a translated track: Polish and German typically
    run 10–15 % longer than the same English line, so the expected failure is a
    caption spilling onto a third line. Shorten those translations with
    `set_track_text` and re-scan until it comes back empty. RSVP reading mode
    reports no violations — it is one sliding line, so wrapping cannot happen.

    `track_id` selects a caption track (default: the active tab).
    """
    return _client.check_layout(t, platform, track_id=track_id, scan=scan, max_lines=max_lines)


# --- Transcript moments -----------------------------------------------

@mcp.tool()
def find_moments(query: str) -> dict:
    """Find transcript moments (word timings) matching a phrase — e.g. a brand
    or product name. Returns matches with `start`/`end` seconds and `word_id`.

    Use this to decide WHEN something you author should appear: find the spoken
    moment, then time your composition to its `start`.
    """
    return _client.find_moments(query)


@mcp.tool()
def find_semantic_moments(kind: str) -> dict:
    """Find moments by category instead of a literal phrase.

    kind: "numbers" (spoken/written numbers — for a kinetic_stat), "cta" (calls
    to action like "subscribe" / "link in bio"), "speaker_change" (each new
    diarized speaker — for a lower_third), or "pause" (a silence of at least one
    second — the word after it is a chapter-start candidate). Returns matches
    with `start`/`end` seconds and `word_id` (plus `speaker` for speaker_change,
    `gap` for pause, where `start`/`end` span the silence itself).
    """
    return _client.find_semantic_moments(kind)


@mcp.tool()
def render(output_dir: str = "", track_id: Optional[str] = None) -> dict:
    """Render the FINAL video with the classic engine. Blocks for minutes.

    This is the deliverable, not a preview — check the look with `render_frame`
    first. Unlike `render_hyperframes` it needs no user approval, which is what
    makes it usable for a batch run.

    Uses exactly the style the app currently shows, including any preset applied
    with `apply_preset`, per-word emphasis, and manual group edits. Confirm the
    preset applied (i.e. `apply_preset` returned "ok") before calling.

    `output_dir` defaults to the folder holding the source video. Returns
    `{"status": "ok", "file": "<absolute path>"}`, or status "cancelled" if the
    user cancelled it in the app.

    `track_id` renders one caption track instead of the active tab; a translated
    track writes `<name>.<lang>.mp4`, so delivering every language is a loop over
    `render(track_id=…)` — there is no batch mode.
    """
    state = _client.get_ui_state() or {}
    body = state.get("render")
    if track_id:
        entry = tracks.resolve_track(state, track_id)
        if tracks.is_error(entry):
            return entry
        body = entry.get("render")
    if not isinstance(body, dict) or not body.get("config"):
        return {
            "status": "error",
            "hint": (
                "CapForge has no render config yet — open a video in the app "
                "(or use load_video) and wait for transcription to finish."
            ),
        }

    # Submit the mirrored body verbatim: it is the renderer's own resolved
    # snake_case config plus custom_groups (manual group edits + per-group
    # position overrides), and — on a translated track — the output_name_suffix
    # that puts the language in the filename. Rebuilding it here would duplicate
    # the casing bridge that deliberately lives only in the renderer's render.ts.
    payload = dict(body)
    if output_dir:
        payload["output_dir"] = output_dir
    return _client.render_video(payload)


@mcp.tool()
def render_hyperframes(
    quality: str = "draft", video_format: str = "mp4", track_id: Optional[str] = None
) -> dict:
    """Render the FINAL full-length video (the captions over the video, or your
    co-authored composition) with the HyperFrames engine. This is slow and
    produces the deliverable — it is NOT a preview. Do NOT call it to "check"
    how something looks.

    Required workflow before calling this — never skip it:
      1. Iterate on the look with SINGLE-FRAME previews: `preview_hyperframes_frame`
         at a few representative timestamps (use find_moments / find_semantic_moments
         to pick them). Adjust the caption style / composition, re-preview, repeat.
      2. Show the user those previews and confirm the look is what they want.
      3. Get the user's EXPLICIT approval to render the final video. If they have
         not clearly said "render it" (or equivalent), stop and ask — do not render.

    CapForge enforces this too: this call pauses until the user approves the render
    in the app (an Approve/Cancel prompt). If the user cancels, it returns a
    cancellation instead of a file — treat that as "keep iterating", not an error.

    Returns the output file path. quality: draft|standard|high. May take a while.

    Co-author durability: co-author mode is persisted in the project workspace and
    survives a CapForge backend restart/crash — you do not need to re-enter it after
    a reconnect. While a co-author project is active, CapForge refuses to re-scaffold
    over your authored index.html, so a render (or any panel refresh) can never
    silently overwrite your work.

    `track_id` renders one caption track (see `get_ui_state().tracks`) instead of
    the active tab, writing `<name>.<lang>_hyperframes.<ext>`.
    """
    payload: dict = {
        "render": True,
        "quality": quality,
        "video_format": video_format,
        "use_ui_config": True,
    }
    if track_id:
        payload["track_id"] = track_id
    return _client.render_hyperframes(payload)


# --- Caption style ------------------------------------------------------

def _add_coauthor_style_hint(result: dict, style_name: str) -> dict:
    """Append a co-author-mode caveat to a caption-style tool's return dict
    (Phase 3.5, docs/plans/caption-style-visibility-feedback.md): in co-author
    mode the agent-owned index.html decides captions, so this setting alone
    never reaches the render.

    Used by both `set_caption_style` (registry styles) and
    `set_custom_caption_style` (`style_name='custom'`) — the wired filename
    differs for the two (registry: `compositions/components/<name>.html`, via
    `component_rel_path`; custom: `compositions/components/custom-caption.html`,
    via `CUSTOM_CAPTION_REL`) in `backend/exporters/hyperframes_captions.py`.

    Resilient by design: a failed/unreachable status call falls back to the
    Phase-2 `result` untouched — this never raises and never blocks the tool
    response. Skips the extra hint for 'classic' (no component to wire; classic
    captions are already inline in whatever index.html the agent authored).
    """
    if style_name == "classic":
        return result
    try:
        status = _client.get_coauthor()
    except Exception:
        return result
    if not isinstance(status, dict) or not status.get("coauthor"):
        return result
    component_rel = (
        "compositions/components/custom-caption.html"
        if style_name == "custom"
        else f"compositions/components/{style_name}.html"
    )
    return {
        **result,
        "coauthor_active": True,
        "hint": (
            result.get("hint", "")
            + " Co-author mode is active: the agent-owned index.html decides "
            f"captions — wire {component_rel} into it (data-composition-src), "
            "or exit co-author mode; otherwise this setting will not appear "
            "in renders."
        ),
    }


@mcp.tool()
def list_caption_styles() -> dict:
    """List caption styles for the HyperFrames render: 'classic' (CapForge's
    built-in track) + native registry styles (caption-pill-karaoke, etc.).
    """
    return _client.list_caption_styles()


@mcp.tool()
def set_caption_style(name: str) -> dict:
    """Set the caption look for the HyperFrames render. Updates the style dropdown
    in the UI, but NOT the live Canvas preview panel — that always draws the
    classic style and cannot render registry styles.

    `name` is 'classic' or a registry style from list_caption_styles, e.g.
    'caption-pill-karaoke'. Native styles install on the next HyperFrames
    render/Studio (needs Node 22+) and bring their own animation + grouping.
    The style only becomes visible via `preview_hyperframes_frame`, the
    HyperFrames Studio, or a HyperFrames render — never end a turn believing
    something visible happened from this call alone.

    If co-author mode is active, this setting ALSO does not reach the render on
    its own — the co-author project's own index.html decides captions and must be
    wired by hand (see the `coauthor_active` hint in the return value).
    """
    _client.send_command("set_settings", {"patch": {"captionStyle": name}})
    result = {
        "status": "ok",
        "applied": name,
        "visible_after": "hyperframes_preview_or_render",
        "hint": (
            "No change appears in the live preview panel — registry styles only "
            "render via HyperFrames. Call preview_hyperframes_frame(t) or ask the "
            "user to Render with HyperFrames / open the Studio."
        ),
    }
    return _add_coauthor_style_hint(result, name)


# --- HyperFrames creative library ---------------------------------------

@mcp.tool()
def hyperframes_guide(topic: Optional[str] = None) -> str:
    """The HyperFrames creative library — caption craft, motion, type, the
    text-highlight vocabulary (marker sweep, scribble, sketchout, burst),
    transitions, and palettes — the same range a standalone HyperFrames author
    has, bound to CapForge's tools.

    Call with NO topic FIRST: returns the operating model, the custom-caption
    contract, and the topic index. Then call with a `topic` id from that index
    (e.g. "captions", "text-animation", "motion-principles") to pull that
    reference on demand. Consult this BEFORE authoring a custom caption style
    with set_custom_caption_style or when designing a co-authored composition.
    """
    return HYPERFRAMES.guide(topic)


@mcp.resource("hyperframes://library")
def hyperframes_library_resource() -> str:
    """HyperFrames creative library entry: operating model + topic index."""
    return HYPERFRAMES.read_index()


@mcp.resource("hyperframes://topic/{topic}")
def hyperframes_topic_resource(topic: str) -> str:
    """One HyperFrames creative topic by id (see the library resource)."""
    return HYPERFRAMES.topic_text(topic)


# --- Agent-authored custom caption style --------------------------------

@mcp.tool()
def get_custom_caption_contract() -> dict:
    """Get the contract + a working starter template for authoring your OWN
    caption style from scratch (HTML/CSS/GSAP), driven only by CapForge's
    transcript + timing.

    Returns `{contract, template}`. Adapt the template's CSS / entrance animation
    to invent a new look, KEEP the structure (the `var TRANSCRIPT` placeholder,
    the grouping, the paused `window.__timelines[...]` timeline, the hard
    `tl.set` kill, `data-composition-id` + `data-width/height`), then send it with
    `set_custom_caption_style`. CapForge swaps in the real words, fits it to the
    output canvas (portrait/4K/…), and composites it over the video.

    For the creative range to invent a *distinctive* look (motion, type, the
    text-highlight vocabulary, palettes), call `hyperframes_guide` first — start
    with no topic, then pull "captions" and whichever topics fit the look.
    """
    return _client.get_custom_caption_contract()


@mcp.tool()
def set_custom_caption_style(html: str) -> dict:
    """Set a brand-new, agent-authored caption style (full HTML component) for the
    HyperFrames render. Get the contract + starter via get_custom_caption_contract.

    The HTML is validated immediately (transcript array, timeline, composition
    root, no banned patterns) — a clear error comes back if anything's missing.
    Also switches the style dropdown in the UI to this custom one — but NOT the
    live Canvas preview panel, which cannot render it. The style only becomes
    visible via `preview_hyperframes_frame`, the HyperFrames Studio, or
    render_hyperframes; never end a turn believing something visible happened
    from this call alone. For the design vocabulary behind a strong custom
    look, see `hyperframes_guide`.

    If co-author mode is active, this setting ALSO does not reach the render on
    its own — the co-author project's own index.html decides captions and must be
    wired by hand (see the `coauthor_active` hint in the return value).
    """
    result = _client.set_custom_caption(html)
    _client.send_command("set_settings", {"patch": {"captionStyle": "custom"}})
    merged = {
        "status": "ok",
        "visible_after": "hyperframes_preview_or_render",
        "hint": (
            "No change appears in the live preview panel — custom styles only "
            "render via HyperFrames. Call preview_hyperframes_frame(t) or ask the "
            "user to Render with HyperFrames / open the Studio."
        ),
        **(result if isinstance(result, dict) else {}),
    }
    return _add_coauthor_style_hint(merged, "custom")


# --- Co-author mode: free-form HyperFrames authoring in CapForge's project ---

@mcp.tool()
def enter_coauthor_mode() -> dict:
    """Take ownership of the HyperFrames project so you can author it freely — like
    a standalone HyperFrames session, but inside CapForge's project.

    On first entry CapForge seeds a complete, working starter (captions + video)
    and then STOPS regenerating index.html, so your edits
    persist. Workflow: `get_workspace` to see the project → `write_workspace_file`
    to author compositions from scratch under `compositions/` and wire them into
    `index.html` via `data-composition-src` → `run_hyperframes_cli` (lint/inspect)
    → iterate with `preview_hyperframes_frame` until the user is happy → get the
    user's explicit approval → `render_hyperframes`. Always preview and confirm
    before rendering; the final render is the last step, not a preview.

    Reusing an effect pack instead of authoring from scratch: `import_into_workspace`
    a folder (the effect's HTML + its README/registry-item.json usage rules +
    assets) → `read_workspace_file` the README or the snippet's own comment header
    to learn how it wants to be wired → for a **block** (standalone sub-composition,
    own dimensions/duration), reference it from `index.html` with
    `<div data-composition-src="compositions/<name>/<name>.html"
    data-composition-id="…" data-start data-duration data-track-index data-width
    data-height>`; for a **component** (a snippet with no own dimensions), paste
    its HTML into your composition's markup, its CSS into `<style>`, and its JS
    before the timeline instead of wiring a `data-composition-src` — merge its
    exposed GSAP timeline calls into yours. When hand-merging a component, give
    its element IDs a 2-3 letter prefix so they don't collide with your own.
    Then `preview_hyperframes_frame` and confirm before rendering, same as above.
    Call `hyperframes_guide` for the creative vocabulary. Returns `{ coauthor, path }`.

    Durability: once you enter co-author mode CapForge persists that state in the
    project workspace, so it survives a backend restart/crash — after a reconnect
    you are still in co-author mode and do NOT need to re-enter. As long as the mode
    is active, CapForge refuses to re-scaffold over your `index.html`; scaffolding a
    co-author project is rejected rather than silently overwriting your work.
    """
    return _client.set_coauthor(True)


@mcp.tool()
def exit_coauthor_mode() -> dict:
    """Hand control back to CapForge's generated composition (the panel's caption
    style drives the render again). Your authored files stay on disk but are
    unused until you re-enter co-author mode."""
    return _client.set_coauthor(False)


@mcp.tool()
def sync_captions() -> dict:
    """Refresh the CapForge-owned caption + transcript companions in your co-author
    project, so caption-style or grouping changes made in the CapForge UI flow into
    your composition — without touching your index.html. Reference the captions via
    `data-composition-src` to pick them up. Returns what was refreshed.

    Co-author mode ONLY — enter with `enter_coauthor_mode` first. You do NOT need
    this after `update_words`: transcript edits already update the live CapForge UI
    on their own. Calling it outside co-author mode returns a clear 409, not a fix."""
    return _client.sync_captions()


@mcp.tool()
def install_caption_component(style: str) -> dict:
    """Install a HyperFrames registry caption component (e.g. 'caption-kinetic-slam',
    see `list_caption_styles`) into your co-author project — the legitimate way to
    bring a registry style into a co-authored composition (the CLI passthrough
    `run_hyperframes_cli` is read-only and cannot run `add`).

    Additive-only: writes `compositions/components/<style>.html` fed with the
    current transcript, and NEVER touches `index.html`. Wiring it in is still YOUR
    job: reference it from your composition with `data-composition-src` (the
    returned `path`), and replace/disable any inline caption layer of your own so
    captions don't render twice. Returns `{status, path, hint}` — after editing
    `index.html`, tell the user to refresh the Studio tab to see the change.

    Co-author mode ONLY — enter with `enter_coauthor_mode` first. `style` must be a
    registry name, not 'classic' or 'custom' (those are CapForge-pipeline caption
    modes, not installable components) — see `set_caption_style` /
    `set_custom_caption_style` for those instead."""
    return _client.install_caption_component(style)


@mcp.tool()
def get_workspace() -> dict:
    """The CapForge-owned HyperFrames project you author in during co-author mode.

    Returns `{ path, coauthor, tree }` — the project folder (the same one the
    Studio serves), whether co-author mode is on, and a shallow file listing. You
    own `index.html`, `compositions/`, and `assets/`; CapForge owns
    `transcript.json`, `source.*`, and the captions sub-composition. Enter the
    mode first with `enter_coauthor_mode`.
    """
    return _client.get_workspace()


@mcp.tool()
def read_workspace_file(path: str) -> dict:
    """Read a text file (HTML/CSS/JS/JSON/MD/TXT) from the co-author workspace.
    `path` is relative to the project folder returned by `get_workspace`.

    Also the way to read back what an earlier session left under `notes/` for
    this video (e.g. `notes/youtube.txt`) — see `write_workspace_file`."""
    return _client.read_workspace_file(path)


@mcp.tool()
def write_workspace_file(path: str, content: str) -> dict:
    """Write or overwrite a text file in the co-author workspace — e.g.
    `compositions/code-block.html`, or `index.html` itself to wire a new
    composition in via `data-composition-src`.

    Sandboxed: the path must stay inside the project and use an allowed web/video
    extension. Author as a standalone HyperFrames composition (transparent stage,
    `data-composition-id` + `data-width/height`, a paused `window.__timelines[...]`
    timeline). Preview with `preview_hyperframes_frame`; render with
    `render_hyperframes`. Call `hyperframes_guide` for the creative vocabulary.

    **Per-video notes (`notes/`)**: the workspace is keyed to the *open video* and
    survives across sessions, so `notes/<topic>.txt` / `.md` is the sanctioned
    place to leave publish material for it — a YouTube description, title
    options, chapters, a summary — without co-author mode being on. Convention:
    `notes/youtube.txt` for the upload package, `notes/summary.md` for the
    transcript breakdown. Read it back later with `read_workspace_file`. The
    video must be open in CapForge (the folder is resolved from the current
    transcript); CapForge never deletes this folder.
    """
    return _client.write_workspace_file(path, content)


@mcp.tool()
def import_into_workspace(src: str, dest_subdir: str = "compositions") -> dict:
    """Copy an external **effect pack** into the co-author workspace: a folder
    containing a top-level `<name>.html` effect file, plus optional usage rules
    (`README.md` / `registry-item.json`) and optional assets. A single file may
    also be imported directly (no folder required).

    A folder lands under `<dest_subdir>/<name>/` preserving its internal layout, so
    its HTML's relative asset references keep working and you can `read_workspace_file`
    its README (or the snippet's own comment header) to follow the instructions.
    Use the default `dest_subdir="compositions"` for a **block** (a standalone
    sub-composition with its own dimensions/duration — reference it from
    `index.html` via `data-composition-src`); pass
    `dest_subdir="compositions/components"` for a **component** (a snippet with no
    own dimensions — its HTML/CSS/JS get pasted/merged into your composition
    instead of wired with `data-composition-src`). Returns `{ imported, skipped }`
    (disallowed file types are skipped, not fatal; importing a directory with no
    `.html` file anywhere is rejected). Then preview it.
    """
    return _client.import_into_workspace(src, dest_subdir)


@mcp.tool()
def run_hyperframes_cli(args: list[str]) -> dict:
    """Run a HyperFrames CLI check in your co-author workspace — your dev loop.

    Allowed subcommands: `lint`, `inspect`, `compositions`, `info`, `docs`
    (e.g. `args=["lint"]`, `args=["inspect", "--at", "2"]`). Rendering and frame
    previews have dedicated tools (`render_hyperframes` / `preview_hyperframes_frame`)
    and project scaffolding is owned by CapForge, so `init`/`publish`/`render`/etc.
    are rejected. Returns `{ ok, exit_code, stdout, stderr, command }`.
    """
    return _client.run_hyperframes_cli(args)


# --- Library -------------------------------------------------------------

# `list_videos`, `search_library`, `get_video`, `get_video_transcript`,
# `set_video_meta`, `mark_published`, `find_video_moments` and `open_video` live
# in library.py (this file is at its size ceiling) but are ordinary tools on this
# same server.
library.register(mcp, lambda: _client)


# --- Publish -------------------------------------------------------------

# `get_brief`, `set_brief`, `validate_video`, `check_chapters`,
# `get_upload_package` and `grab_frames` live in publish.py — the write/validate/render loop over
# a library record (docs/plans/publish-workspace.md).
publish.register(mcp, lambda: _client)

# `publish_guide` (the workflow as pull-on-demand topics), the
# `capforge://publish` resources and the `breakdown` / `describe` / `chapters`
# / `batch_publish` prompts live in publish_guide.py (vision §3.4).
publish_guide.register(mcp)

# `list_collections`, `get_collection`, `set_collection` and `delete_collection`
# live in collection_tools.py — an event's shared slots and brief overrides, which
# every member's package renders with (docs/plans/library-collections.md).
collection_tools.register(mcp, lambda: _client)

# `list_channels`, `get_channel`, `set_channel` and `delete_channel` live in
# channel_tools.py — the channels a video is published to and how each one writes;
# the brief is the primary channel's view (docs/plans/multi-channel-pr1-contract.md).
channel_tools.register(mcp, lambda: _client)


# --- Caption tracks ------------------------------------------------------

# `create_track`, `set_track_text`, `get_track` and `reflow_track` live in
# tracks.py (this file is at its size ceiling) but are ordinary tools on this
# same server. The factory is read per call, so `_client` stays the one object
# that has to exist.
tracks.register(mcp, lambda: _client)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
