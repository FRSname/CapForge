from __future__ import annotations

from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator


# --- Enums ---

class DeviceType(str, Enum):
    CUDA = "cuda"
    CPU = "cpu"


class ComputeType(str, Enum):
    FLOAT32 = "float32"
    FLOAT16 = "float16"
    INT8 = "int8"


class ModelSize(str, Enum):
    TINY = "tiny"
    BASE = "base"
    SMALL = "small"
    MEDIUM = "medium"
    LARGE = "large"
    LARGE_V2 = "large-v2"
    LARGE_V3 = "large-v3"
    LARGE_V3_TURBO = "large-v3-turbo"


class JobStatus(str, Enum):
    IDLE = "idle"
    LOADING_MODEL = "loading_model"
    TRANSCRIBING = "transcribing"
    ALIGNING = "aligning"
    DIARIZING = "diarizing"
    EXPORTING = "exporting"
    RENDERING = "rendering"
    ENCODING = "encoding"
    DONE = "done"
    ERROR = "error"


class ExportFormat(str, Enum):
    SRT_WORD = "srt_word"
    SRT_STANDARD = "srt_standard"
    JSON = "json"
    VTT = "vtt"
    ASS = "ass"
    SUBFORGE = "subforge"
    HYPERFRAMES = "hyperframes"


# --- System Info ---

class SystemInfo(BaseModel):
    has_cuda: bool = False
    gpu_name: Optional[str] = None
    vram_mb: Optional[int] = None
    recommended_device: DeviceType = DeviceType.CPU
    recommended_compute_type: ComputeType = ComputeType.FLOAT32
    recommended_model: ModelSize = ModelSize.BASE


# --- Transcription ---

class TranscribeRequest(BaseModel):
    audio_path: str
    language: Optional[str] = Field(None, description="ISO language code or None for auto-detect")
    model: Optional[ModelSize] = Field(
        None, description="Whisper model; None = hardware-recommended auto-selection"
    )
    enable_diarization: bool = False
    hf_token: Optional[str] = Field(None, description="HuggingFace token for diarization")
    output_dir: str = "output"
    export_formats: list[ExportFormat] = Field(default_factory=lambda: [ExportFormat.SRT_WORD, ExportFormat.JSON])
    release_model_after: bool = Field(
        False,
        description="Free the Whisper model from memory once the job finishes",
    )


class WarmRequest(BaseModel):
    """Pre-load the Whisper model (warm-on-drop) before the user hits Start."""
    model: Optional[ModelSize] = Field(
        None, description="Whisper model; None = hardware-recommended auto-selection"
    )


class WordSegment(BaseModel):
    word: str
    start: float
    end: float
    score: Optional[float] = None
    speaker: Optional[str] = None


class Segment(BaseModel):
    start: float
    end: float
    text: str
    words: list[WordSegment] = Field(default_factory=list)
    speaker: Optional[str] = None


class TranscriptionResult(BaseModel):
    segments: list[Segment] = Field(default_factory=list)
    language: Optional[str] = None
    audio_path: str = ""
    duration: Optional[float] = None
    alignment_degraded: bool = False


class RealignRequest(BaseModel):
    """Re-run forced alignment on edited segments to recover word timings."""
    segments: list[Segment] = Field(..., min_length=1)
    language: Optional[str] = Field(
        None, description="ISO language code; defaults to the transcription language"
    )


class RealignResponse(BaseModel):
    segments: list[Segment] = Field(default_factory=list)
    alignment_degraded: bool = False


# --- Progress ---

class ProgressUpdate(BaseModel):
    status: JobStatus
    progress: float = Field(0.0, ge=0.0, le=100.0)
    message: str = ""
    detail: Optional[str] = None
    # Machine-readable failure classifier (e.g. "cli_unavailable", "timeout",
    # "cancelled"). Only set on ERROR updates; None keeps existing payloads intact.
    code: Optional[str] = None


# --- Export ---

# A caption track's language code (BCP-47-ish: ISO 639-1/2 plus an optional
# region). It is formatted straight into an output FILENAME (`clip.pl.srt`), so
# it is gated here, at the trust boundary, rather than sanitized downstream.
LANG_CODE_PATTERN = r"^[a-z]{2,3}(-[A-Za-z]{2,4})?$"

# Optional dotted suffix inserted between the source stem and the render's own
# suffix (`clip` + `.pl` -> `clip.pl_subtitles.mov`). Same reasoning: it reaches
# a path, so no separator, traversal or whitespace may pass.
OUTPUT_NAME_SUFFIX_PATTERN = r"^(\.[A-Za-z0-9_-]{1,32})?$"


class ExportTrack(BaseModel):
    """One caption track's display groups, exported as its own subtitle file.

    The renderer owns tracks; this is just the bundle it hands the exporter, so
    a translated track exports its own text with its own timings under a
    language-suffixed filename. ``segments`` are already the display groups.
    """
    id: str
    lang: str = Field(..., pattern=LANG_CODE_PATTERN, description="ISO language code; becomes the filename suffix")
    segments: list[Segment] = Field(default_factory=list)


class ExportRequest(BaseModel):
    formats: list[ExportFormat]
    output_dir: str = "output"
    track: Optional[ExportTrack] = Field(None, description="Export this caption track instead of the current transcription result")
    segments: Optional[list[Segment]] = Field(
        None,
        description=(
            "The live, edited source transcript. The renderer owns edits and does not "
            "push them to the stored result, so it sends them here. None = export the "
            "stored result (agent calls); [] = the user deleted every segment."
        ),
    )

    @model_validator(mode="after")
    def _one_source(self) -> "ExportRequest":
        if self.track is not None and self.segments is not None:
            raise ValueError("Send either 'track' or 'segments', not both")
        return self


# --- Video Render ---

class VideoRenderConfig(BaseModel):
    """Style configuration for subtitle video rendering."""
    font_family: str = Field("Arial", description="Font family name")
    font_size: int = Field(64, ge=1, description="Font size in px")
    bold: bool = Field(True, description="Use bold font weight")
    tracking: float = Field(0, description="Letter spacing in px")
    word_spacing: int = Field(0, description="Extra word spacing in px")
    stroke_width: int = Field(0, ge=0, description="Text outline stroke width in px")
    stroke_color: str = Field("#000000", description="Text outline stroke color (hex)")
    text_color: str = Field(
        "#FFFFFF",
        description=(
            "Normal word color: a hex (#RRGGBB) or a linear gradient, "
            "'linear-gradient(<angle>deg, #RRGGBB <pct>%, #RRGGBB <pct>%)' "
            "(2-8 stops, angles CSS-style with 0deg pointing up). A gradient is "
            "anchored to the caption block box and skipped for words that carry "
            "their own color (the active word, per-word overrides, crossfade)."
        ),
    )
    active_word_color: str = Field("#FFD700", description="Highlighted spoken word color (hex)")
    bg_color: str = Field(
        "#D4952A",
        description=(
            "Background shape color: a hex (#RRGGBB) or a linear gradient, same "
            "syntax as text_color. Consumers that inherit this but cannot hold a "
            "gradient (the highlight pill's text, a per-word background box) read "
            "the gradient's first stop."
        ),
    )
    bg_opacity: float = Field(0.9, ge=0.0, le=1.0)
    bg_padding_h: int = Field(40, ge=0, description="Horizontal padding")
    bg_padding_v: int = Field(16, ge=0, description="Vertical padding")
    bg_corner_radius: int = Field(16, ge=0, description="Corner radius in px")
    bg_width_extra: int = Field(0, description="Extra width added to background box in px (can be negative to shrink)")
    bg_height_extra: int = Field(0, description="Extra height added to background box in px (can be negative to shrink)")
    text_offset_x: int = Field(0, description="Nudge text horizontally within background box in px")
    text_offset_y: int = Field(0, description="Nudge text vertically within background box in px")
    text_align_h: str = Field("center", description="Horizontal text alignment within bg box: left, center, right")
    text_align_v: str = Field("middle", description="Vertical text alignment within bg box: top, middle, bottom")
    words_per_group: int = Field(3, ge=1, description="Words per subtitle group")
    gap_close_threshold: float = Field(0.25, ge=0, le=5, description="Close inter-group gaps at or below this many seconds; 0 disables")
    last_group_hold: float = Field(1.0, ge=0, le=30, description="Hold the final caption group this many seconds past its last word")
    caption_style: str = Field("classic", description="Caption renderer: 'classic' (CapForge's built-in track) or a HyperFrames registry caption-style name, e.g. 'caption-pill-karaoke'. Only applies to the HyperFrames render path.")
    lines: int = Field(1, ge=1, le=10, description="Number of subtitle rows per group")
    max_width: float = Field(0.9, ge=0.0, le=1.0, description="Max subtitle width as fraction of resolution (0-1). When lines=1 and measured width exceeds this, words wrap automatically.")
    line_height: float = Field(1.2, ge=0.5, le=5.0, description="Line height multiplier (1.0 = no gap, 1.2 = 20% gap)")
    position_y: float = Field(0.82, ge=0.0, le=1.0, description="Vertical position (0=top, 1=bottom)")
    position_x: float = Field(0.5, ge=0.0, le=1.0, description="Horizontal position (0=left, 1=right, 0.5=center)")
    resolution_w: int = Field(1920, ge=1, description="Output width in px")
    resolution_h: int = Field(1080, ge=1, description="Output height in px")
    fps: int = Field(30, ge=1, le=120)
    output_format: str = Field("webm", description="webm, mov, or mp4")
    custom_font_path: Optional[str] = Field(None, description="Absolute path to a custom .ttf/.otf font file")
    render_mode: str = Field("overlay", description="overlay = transparent, baked = subtitles on source video")
    video_bitrate: str = Field("8M", description="Bitrate for MP4 output (e.g. 8M, 15M)")
    animation: str = Field("none", description="Group entry animation: none, fade, slide, pop")
    animation_duration: float = Field(0.12, ge=0.0, description="Animation in/out duration in seconds")
    word_transition: str = Field("instant", description="Word highlight style: instant, crossfade, highlight, underline, bounce, scale, karaoke, reveal, progressive, none")
    crossfade_duration: float = Field(0.06, ge=0.0, description="Crossfade ramp seconds (shared by Canvas/Pillow/HTML renderers; mirrors renderConstants.CROSSFADE_DUR)")
    # RSVP ("speed reading") options. reading_mode is a LAYOUT axis orthogonal to
    # word_transition: 'rsvp' replaces wrapping with one unwrapped line that slides
    # so each word's Optimal Recognition Point sits on a fixed pivot column. While
    # it is active `lines` is forced to 1, text_align_h/v no longer position the
    # line (the pivot does) and word_transition is unused (RSVP owns word
    # colouring); the group entry/exit `animation` still applies.
    reading_mode: Literal["wrap", "rsvp"] = Field("wrap", description="Caption layout mode: 'wrap' (rows of wrapped words) or 'rsvp' (single sliding line, ORP pinned to a pivot column)")
    rsvp_pivot_x: float = Field(0.35, ge=0.0, le=1.0, description="RSVP pivot/focus column as a fraction of the caption band width (0=left, 1=right)")
    rsvp_focus_color: str = Field("#E4851F", description="RSVP focus-glyph color (hex) — the one letter pinned to the pivot column")
    rsvp_context_opacity: float = Field(0.75, ge=0.0, le=1.0, description="Opacity of the non-active (context) words in the RSVP line")
    rsvp_slide_duration: float = Field(0.06, ge=0.0, le=1.0, description="RSVP line slide duration in SECONDS (eased with power1.out at each word boundary)")
    rsvp_edge_fade: float = Field(0.12, ge=0.0, le=0.5, description="RSVP edge fade width as a fraction of the caption band width, applied at both ends")
    rsvp_reticle: bool = Field(True, description="Draw the RSVP reticle (rule + notch above and below the line) at the pivot column")
    # Highlight options
    highlight_radius: int = Field(16, ge=0, description="Corner radius of the highlight pill")
    highlight_padding_x: int = Field(6, ge=0, description="Horizontal padding around the highlight box")
    highlight_padding_y: int = Field(6, ge=0, description="Vertical padding around the highlight box")
    highlight_opacity: float = Field(0.85, ge=0.0, le=1.0, description="Opacity of the highlight box")
    highlight_animation: str = Field("jump", description="Highlight box movement: jump or slide")
    highlight_text_color: str = Field("", description="Text color inside highlight pill; empty = use bg_color")
    highlight_offset_x: int = Field(0, description="Horizontal offset of the highlight pill in px (may be negative)")
    highlight_offset_y: int = Field(0, description="Vertical offset of the highlight pill in px (may be negative)")
    # Underline options
    underline_thickness: int = Field(4, ge=1, description="Underline bar thickness in px")
    underline_color: str = Field("", description="Underline color hex; empty = use active_word_color")
    underline_offset_y: int = Field(2, description="Vertical offset of underline from text bottom in px")
    underline_width: int = Field(0, ge=0, description="Fixed underline width in px; 0 = match word width")
    # Bounce options
    bounce_strength: float = Field(0.18, ge=0.0, description="Bounce height as fraction of font size")
    # Scale options
    scale_factor: float = Field(1.25, ge=0.5, description="Scale multiplier for active word")
    # Drop shadow options
    shadow_enabled: bool = Field(False, description="Enable text drop shadow")
    shadow_color: str = Field("#000000", description="Shadow color (hex)")
    shadow_opacity: float = Field(0.8, ge=0.0, le=1.0, description="Shadow opacity")
    shadow_blur: int = Field(8, ge=0, description="Shadow feather/blur radius in px")
    shadow_offset_x: int = Field(3, description="Shadow horizontal offset in px")
    shadow_offset_y: int = Field(3, description="Shadow vertical offset in px")


class CustomGroup(BaseModel):
    """A manually edited subtitle group."""
    text: str
    start: float
    end: float
    words: list[dict] = Field(default_factory=list)
    # Per-group caption position override (fractions of output resolution).
    # None = use the global VideoRenderConfig.position_x/position_y.
    position_x: float | None = Field(None, ge=0.0, le=1.0, description="Per-group horizontal center override (0-1)")
    position_y: float | None = Field(None, ge=0.0, le=1.0, description="Per-group vertical center override (0-1)")
    # Renderer-minted group id, carried so an agent can address a group it can
    # see (check-layout's scan reports it). Never used for rendering.
    id: Optional[str] = None


class VideoRenderRequest(BaseModel):
    """Request to render a subtitle overlay video."""
    config: VideoRenderConfig = Field(default_factory=VideoRenderConfig)
    output_dir: str = "output"
    custom_groups: Optional[list[CustomGroup]] = Field(None, description="Manually edited groups; skips auto-grouping when provided")
    output_name_suffix: str = Field("", pattern=OUTPUT_NAME_SUFFIX_PATTERN, description="Dotted suffix added to the output filename stem, e.g. '.pl' -> clip.pl_subtitles.mov")


class HyperframesRenderRequest(BaseModel):
    """Request to generate (and optionally render) a HyperFrames composition."""
    config: VideoRenderConfig = Field(default_factory=VideoRenderConfig)
    output_dir: str = "output"
    custom_groups: Optional[list[CustomGroup]] = Field(None, description="Manually edited groups; skips auto-grouping when provided")
    render: bool = Field(True, description="Run `npx hyperframes render` after generating the project folder")
    quality: str = Field("draft", description="HyperFrames render quality: draft, standard, high")
    video_format: str = Field("mp4", description="HyperFrames output container: mp4 or webm")
    use_ui_config: bool = Field(False, description="Use the renderer's mirrored caption styling + groups instead of this request's config (the agent render path)")
    track_id: Optional[str] = Field(None, description="With use_ui_config, read this caption track's mirrored render body instead of the active track's")
    output_name_suffix: str = Field("", pattern=OUTPUT_NAME_SUFFIX_PATTERN, description="Dotted suffix added to the output filename stem, e.g. '.pl' -> clip.pl_hyperframes.mp4")
