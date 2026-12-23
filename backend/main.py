"""CapForge Backend — FastAPI server with REST + WebSocket."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Optional

from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware

from fastapi.responses import FileResponse, JSONResponse
from pydantic import ValidationError

from backend.agent_bridge import (
    discovery_path,
    remove_discovery,
    resolve_local_token,
    resolve_port,
    resolve_token,
    token_matches,
    write_discovery,
)
from backend.engine.errors import explain
from backend.engine.hardware import detect_hardware
from backend.engine.moments import find_semantic_moments, find_transcript_moments
from backend.engine.system_fonts import list_system_font_families
from backend.engine.transcriber import Transcriber, TranscriptionCancelled
from backend.exporters.ass_export import export_ass
from backend.exporters.frame_qa import analyze_layout, render_qa_frame_png
from backend.exporters.hyperframes_export import export_hyperframes
from backend.exporters.hyperframes_project import (
    clear_scaffold_fingerprint,
    coauthor_project_dir,
    detect_coauthor_caption_mismatch,
    ensure_hyperframes_project,
    export_hyperframes_project,
    hyperframes_workspace,
    install_caption_component_for_coauthor,
    read_coauthor_marker,
    resolve_output_dir,
    seed_coauthor_project,
    sync_companions,
    write_coauthor_marker,
)
from backend.exporters.hyperframes_render import (
    HyperframesCancelledError,
    HyperframesRenderError,
    render_hyperframes_project,
    run_hyperframes_cli,
    snapshot_hyperframes_project,
)
from backend.exporters.hyperframes_version import (
    check_cli_compat,
    reset_version_cache,
)
from backend.exporters.json_export import export_json
from backend.exporters.layout_scan import DEFAULT_MAX_LINES, scan_layout
from backend.exporters.premiere_export import export_subforge
from backend.exporters.srt_standard import export_srt_standard
from backend.exporters.srt_word import export_srt_word
from backend.exporters.vtt_export import export_vtt
from backend.exporters.video_render import (
    RenderCancelled,
    cancel_render,
    groups_for_render,
    render_subtitle_video,
    shaping_status,
)
from backend.models.schemas import (
    ExportFormat,
    ExportRequest,
    HyperframesRenderRequest,
    JobStatus,
    LANG_CODE_PATTERN,
    ProgressUpdate,
    RealignRequest,
    RealignResponse,
    SystemInfo,
    TranscribeRequest,
    TranscriptionResult,
    VideoRenderConfig,
    VideoRenderRequest,
    WarmRequest,
)
from backend import workspace_fs
from backend.library import posters as library_posters
from backend.library import watch as library_watch
from backend.library.router import (
    build_router as build_library_router,
    get_store as library_store,
    notify_media_changed as notify_library_media_changed,
    record_id_for_media,
    require_openable_record,
    set_media_changed_listener as set_library_media_listener,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="CapForge", version="0.1.0")

#: Carries the transcript's revision on every read of it (see ``result_rev``).
RESULT_REV_HEADER = "X-CapForge-Result-Rev"

# Allow Electron renderer to call us.
#
# allow_origins stays "*" deliberately: the two file-reading endpoints are gated
# by a per-launch token (see LOCAL_TOKEN / require_local_token), not by origin,
# and NO route uses cookies or credentialed CORS (allow_credentials is left at its
# default False). CORS "*" is only unsafe when paired with credentials — which we
# never do. Tightening origins would break the packaged renderer, whose requests
# come from a file:// context (Origin: null) and, in dev, from localhost:5173.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    # A cross-origin fetch() can read no custom response header unless it is named.
    expose_headers=[RESULT_REV_HEADER],
)

# --- Shared state ---
#
# Concurrency note: current_result, current_coauthor, and
# ws_clients below are plain module globals mutated directly by request/WS
# handlers, with no asyncio.Lock guarding them. This is an accepted invariant,
# not an oversight: CapForge is a single-user, loopback-only app, uvicorn runs
# this backend single-process/single-worker, and every handler that touches
# this state runs coroutines on one asyncio event loop — mutations only
# interleave at `await` points, never preempt mid-statement. Cross-request
# interleaving (e.g. two requests racing to replace current_result) is judged
# low-risk for a local desktop tool with one human driving one session. Do not
# add locking speculatively; if a concrete corrupting interleaving is found,
# write a failing test that demonstrates it before reaching for asyncio.Lock.

transcriber = Transcriber()
current_result: Optional[TranscriptionResult] = None

# The revision of ``current_result``. The app pushes user edits and an agent
# writes its own, each replacing the whole transcript, so a writer names the
# revision it built on in ``If-Match`` and an older one is refused (409) instead
# of erasing the other side's edit. Prefixed per launch, so a revision from
# before a restart can never match one minted after it.
_RESULT_REV_PREFIX = uuid.uuid4().hex[:8]
_result_rev_count = 0
current_status = ProgressUpdate(status=JobStatus.IDLE, progress=0, message="Ready")

# Agent-authored caption component (HTML). Used when caption_style == "custom".
current_custom_caption_html: Optional[str] = None

# Co-author mode: when True the connected agent owns the HyperFrames project's
# index.html + compositions/ + assets/. CapForge stops regenerating index.html
# (preview/render target the stable workspace as-is) and only refreshes the
# companion files it owns via sync_companions. See docs/plans/hyperframes-open-coauthor.md.
current_coauthor: bool = False
ws_clients: list[WebSocket] = []


def coauthor_active(project_dir) -> bool:
    """Durable check for "is co-author mode on for this project?".

    ``current_coauthor`` is the in-memory fast path but is lost on a backend
    crash/restart. The per-workspace marker written by ``write_coauthor_marker`` is
    the durable truth: if it says active while the global is stale-False, self-heal
    the global so the rest of the request (and later ones) take the co-author path
    and never re-scaffold over the agent's index.html. Rehydration is lazy and
    per-source — there is deliberately no startup scan of all workspaces.
    """
    global current_coauthor
    if current_coauthor:
        return True
    marker = read_coauthor_marker(project_dir)
    if marker is not None and marker.get("active") is True:
        current_coauthor = True  # self-heal the fast path
        return True
    return False

# Cancellation signal for the single in-flight HyperFrames render. Set by
# POST /api/render-cancel; the executor thread polls it and kills the CLI's
# process tree. None between renders. See render_hyperframes_project(cancel_event=).
current_hf_cancel: Optional[threading.Event] = None

# Renderer-owned UI state (StudioSettings + groups), mirrored here so the agent
# can read what to change. Style/groups live in the renderer, not the backend —
# this is just a cache the renderer pushes to via PUT /api/ui-state.
current_ui_state: Optional[dict] = None

# Commands the agent may relay to the renderer over the control socket
# (/ws/progress — there is no separate /ws/control endpoint).
# `load_video` imports a file into the open app and starts transcription — it is
# the entry point of an agent-driven batch run, and unlike the others it is
# handled on every screen (the app is typically idle on the drop screen).
# The three caption-track writes (`create_track`, `set_track_text`,
# `reflow_track`) are commands like the rest: the renderer owns tracks, applies
# them to its own state and echoes the outcome in the mirror. The backend keeps
# no track state and implements no track rule.
# `open_video` is `load_video`'s library twin: it restores a *stored* record's
# session snapshot in the window. It is validated before the broadcast
# (`require_openable_record`) because a record with nothing to restore is a
# failure the window has no way to report.
#: The one op that needs an open *window*, not just a running backend.
NO_WINDOW_FOR_OPEN_VIDEO = (
    "CapForge is running but no window is open — click the Dock icon, "
    "then retry open_video"
)
TRACK_COMMAND_OPS = ("create_track", "set_track_text", "reflow_track")
AGENT_COMMAND_OPS = {
    "set_settings", "apply_preset", "set_word_overrides", "load_video", "open_video",
    *TRACK_COMMAND_OPS,
}

# Render-approval gate. An agent-triggered final HyperFrames render must be
# approved by the human in the app before it starts — the agent should preview +
# iterate first. Maps an approval id -> a Future the UI resolves (True=approve,
# False=cancel) via POST /api/render-approval. User-initiated panel renders are
# NOT gated (the user already clicked Render).
pending_render_approvals: dict[str, "asyncio.Future[bool]"] = {}
RENDER_APPROVAL_TIMEOUT = 600.0  # seconds the agent waits for the user to decide

# Per-session token gating the agent-only /api/agent/* endpoints. Minted once at
# import; written to the discovery file on startup so a local MCP server can read it.
AGENT_TOKEN = resolve_token()

# Per-launch token gating the *local media* endpoints (/api/serve-audio,
# /api/video-info). Those stream arbitrary local files to the player, so without
# a gate any local process (or a stray browser page) hitting 127.0.0.1 could read
# them. The Electron launcher mints CAPFORGE_LOCAL_TOKEN per spawn and hands it to
# the renderer over IPC; the renderer passes it as a ?token= query param because
# media elements (<video src>, WaveSurfer url) cannot set request headers. Never
# persisted, never logged. See require_local_token / _is_servable_path below.
LOCAL_TOKEN = resolve_local_token()

# Supported languages (ISO 639-1 codes supported by Whisper)
WHISPER_LANGUAGES = {
    "af": "Afrikaans", "am": "Amharic", "ar": "Arabic", "as": "Assamese",
    "az": "Azerbaijani", "ba": "Bashkir", "be": "Belarusian", "bg": "Bulgarian",
    "bn": "Bengali", "bo": "Tibetan", "br": "Breton", "bs": "Bosnian",
    "ca": "Catalan", "cs": "Czech", "cy": "Welsh", "da": "Danish",
    "de": "German", "el": "Greek", "en": "English", "es": "Spanish",
    "et": "Estonian", "eu": "Basque", "fa": "Persian", "fi": "Finnish",
    "fo": "Faroese", "fr": "French", "gl": "Galician", "gu": "Gujarati",
    "ha": "Hausa", "haw": "Hawaiian", "he": "Hebrew", "hi": "Hindi",
    "hr": "Croatian", "ht": "Haitian Creole", "hu": "Hungarian", "hy": "Armenian",
    "id": "Indonesian", "is": "Icelandic", "it": "Italian", "ja": "Japanese",
    "jw": "Javanese", "ka": "Georgian", "kk": "Kazakh", "km": "Khmer",
    "kn": "Kannada", "ko": "Korean", "la": "Latin", "lb": "Luxembourgish",
    "ln": "Lingala", "lo": "Lao", "lt": "Lithuanian", "lv": "Latvian",
    "mg": "Malagasy", "mi": "Maori", "mk": "Macedonian", "ml": "Malayalam",
    "mn": "Mongolian", "mr": "Marathi", "ms": "Malay", "mt": "Maltese",
    "my": "Myanmar", "ne": "Nepali", "nl": "Dutch", "nn": "Nynorsk",
    "no": "Norwegian", "oc": "Occitan", "pa": "Panjabi", "pl": "Polish",
    "ps": "Pashto", "pt": "Portuguese", "ro": "Romanian", "ru": "Russian",
    "sa": "Sanskrit", "sd": "Sindhi", "si": "Sinhala", "sk": "Slovak",
    "sl": "Slovenian", "sn": "Shona", "so": "Somali", "sq": "Albanian",
    "sr": "Serbian", "su": "Sundanese", "sv": "Swedish", "sw": "Swahili",
    "ta": "Tamil", "te": "Telugu", "tg": "Tajik", "th": "Thai",
    "tk": "Turkmen", "tl": "Tagalog", "tr": "Turkish", "tt": "Tatar",
    "uk": "Ukrainian", "ur": "Urdu", "uz": "Uzbek", "vi": "Vietnamese",
    "yi": "Yiddish", "yo": "Yoruba", "zh": "Chinese",
}


# --- Transcript revision ---

def result_rev() -> str:
    """The revision of the transcript as it is stored now."""
    return f"{_RESULT_REV_PREFIX}-{_result_rev_count}"


def replace_result(result: Optional[TranscriptionResult]) -> None:
    """The one way to replace ``current_result``: it moves the revision too."""
    global current_result, _result_rev_count
    current_result = result
    _result_rev_count += 1


def stale_result_response(if_match: Optional[str]) -> Optional[JSONResponse]:
    """The 409 for a write built on an older transcript, or None to go ahead.

    No ``If-Match`` means "replace whatever is there" (a project restore, or an
    MCP server older than the revision). With nothing stored, as after a restart,
    there is no edit to lose, so any revision is accepted.
    """
    if if_match is None or current_result is None or if_match == result_rev():
        return None
    return JSONResponse(
        status_code=409,
        content={
            "detail": "The transcript changed since it was read. Read it again and redo the edit.",
            "rev": result_rev(),
        },
    )


# --- WebSocket broadcast ---

async def broadcast_progress(update: ProgressUpdate) -> None:
    """Send progress update to all connected WebSocket clients."""
    global current_status
    current_status = update
    data = update.model_dump_json()
    disconnected: list[WebSocket] = []
    for ws in ws_clients:
        try:
            await ws.send_text(data)
        except Exception as exc:
            logger.warning("Dropping WS client %r: send failed (%s)", ws, exc)
            disconnected.append(ws)
    for ws in disconnected:
        ws_clients.remove(ws)


async def broadcast_event(payload: dict) -> None:
    """Broadcast a non-progress control event (e.g. ``result_updated``).

    Progress messages are plain ``ProgressUpdate`` JSON with no ``type`` field;
    control events carry a ``type`` discriminator so the renderer can route them
    without disturbing the progress UI.
    """
    data = json.dumps(payload)
    disconnected: list[WebSocket] = []
    for ws in ws_clients:
        try:
            await ws.send_text(data)
        except Exception as exc:
            logger.warning("Dropping WS client %r: send failed (%s)", ws, exc)
            disconnected.append(ws)
    for ws in disconnected:
        if ws in ws_clients:
            ws_clients.remove(ws)


# --- Agent control layer: discovery file + token auth ---

@app.on_event("startup")
async def _write_agent_discovery() -> None:
    """Publish {port, token} so a local MCP server can find and authenticate."""
    # The local media token must always be present (resolve_local_token mints one
    # if the launcher didn't). Warn loudly if we're clearly Electron-spawned
    # (CAPFORGE_PORT is set) yet the launcher didn't inject CAPFORGE_LOCAL_TOKEN —
    # that means a wiring bug and the renderer would 401 on every media request.
    if not LOCAL_TOKEN:
        raise RuntimeError("CAPFORGE local media token is empty; refusing to start")
    if os.environ.get("CAPFORGE_PORT") and not os.environ.get("CAPFORGE_LOCAL_TOKEN"):
        logger.warning(
            "CAPFORGE_LOCAL_TOKEN missing though launched by Electron; "
            "the renderer will be unable to authenticate media requests"
        )
    # Which layout engine Pillow got. RAQM (HarfBuzz) honours a font's OpenType
    # features; BASIC means FriBiDi was not found beside the interpreter and
    # contextual alternates / ligatures will be missing from every render
    # (issue #73) — the one line to look for in backend.log when a font's
    # special glyphs show in the preview but not in the file.
    logger.info("Text shaping: %s", shaping_status())
    # Pre-warm the hardware probe off the event loop. It imports torch and
    # shells out to sysctl (~700 ms) and is cached for the process lifetime, so
    # paying for it here keeps it off the first /api/system-info and the first
    # transcribe. Deliberately not awaited — startup must not block on it.
    try:
        future = asyncio.get_running_loop().run_in_executor(None, detect_hardware)
        future.add_done_callback(_log_hardware_prewarm)
    except Exception:
        logger.warning("Could not schedule the hardware pre-warm", exc_info=True)

    try:
        store = library_store()
        store.ensure_index()
        pruned = store.prune_scratch()
        logger.info("Library ready at %s (%d scratch record(s) pruned)", store.root, pruned)
        loop = asyncio.get_running_loop()
        # A record's probed duration or poster landing on the poster pool is a
        # `library_changed` with `updated: [id]`, hopped back onto this loop.
        set_library_media_listener(library_watch.make_updated_notify(loop, broadcast_event))
        # Durations and posters for records that predate them or whose probe or
        # grab failed: the library's own single-worker pool, never awaited.
        library_posters.start_backfill(store, on_changed=notify_library_media_changed)
        # The import-only watch folder: a daemon poller whose `library_changed`
        # events hop back onto this loop (docs/plans/library-folder-import.md).
        library_watch.get_watcher(
            store, library_watch.make_notify(loop, broadcast_event)
        ).start()
    except Exception:
        # Non-fatal: the library index is a disposable cache and is rebuilt on
        # demand; the app must still start without it.
        logger.error("Could not prepare the library index", exc_info=True)

    try:
        path = write_discovery(resolve_port(), AGENT_TOKEN)
        logger.info("Agent discovery file written: %s (port %s)", path, resolve_port())
    except Exception:
        # Non-fatal: startup must still succeed without the discovery file, but
        # this is the first place to look when "MCP can't connect" is reported —
        # log at error level with the target path so it's diagnosable from
        # backend.log without reproducing the failure.
        logger.error(
            "Could not write agent discovery file (target: %s)",
            discovery_path(),
            exc_info=True,
        )


def _log_hardware_prewarm(future: "asyncio.Future[Any]") -> None:
    """A failed pre-warm is non-fatal: detect_hardware() runs again on demand."""
    try:
        exc = future.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        logger.warning("Hardware pre-warm failed: %s", exc, exc_info=exc)


@app.on_event("shutdown")
async def _remove_agent_discovery() -> None:
    set_library_media_listener(None)  # the loop the listener hops onto is going away
    library_watch.stop_watchers()
    remove_discovery()


async def require_agent_token(
    x_capforge_agent_token: Optional[str] = Header(None),
) -> None:
    """FastAPI dependency: reject requests without a valid agent token."""
    if not token_matches(x_capforge_agent_token, AGENT_TOKEN):
        raise HTTPException(status_code=401, detail="Invalid or missing agent token")


async def require_local_token(
    token: Optional[str] = Query(None),
    x_capforge_local_token: Optional[str] = Header(None),
    x_capforge_agent_token: Optional[str] = Header(None),
) -> None:
    """FastAPI dependency gating the local media endpoints.

    The token arrives as a ``?token=`` query param (media elements can't set
    headers) or, for ``fetch`` callers, the ``X-CapForge-Local-Token`` header.
    The MCP client authenticates with the ``X-CapForge-Agent-Token`` header
    instead — that value is also accepted here so an authorised MCP client
    isn't locked out of these routes. Constant-time compare; a missing token
    never matches.
    """
    provided = token or x_capforge_local_token or x_capforge_agent_token
    if token_matches(provided, LOCAL_TOKEN) or token_matches(provided, AGENT_TOKEN):
        return
    raise HTTPException(status_code=401, detail="Invalid or missing local token")


async def require_library_actor(
    token: Optional[str] = Query(None),
    x_capforge_local_token: Optional[str] = Header(None),
    x_capforge_agent_token: Optional[str] = Header(None),
) -> str:
    """Gate the library routes and report *which* client is writing.

    The dossier has two writers (the agent and the user's own window), and
    every write stamps who made it, so this returns "agent"/"user" rather than
    None. Same two tokens as require_local_token, same constant-time compare.
    """
    if token_matches(x_capforge_agent_token, AGENT_TOKEN):
        return "agent"
    if token_matches(token or x_capforge_local_token, LOCAL_TOKEN):
        return "user"
    raise HTTPException(status_code=401, detail="Invalid or missing token")


def _live_session() -> tuple[Optional[str], Optional[TranscriptionResult]]:
    """The open window's record and its transcript, read at **call** time."""
    return (current_ui_state or {}).get("activeVideoId"), current_result


async def _record_changed(video_id: str, rev: int, by: str) -> None:
    """Push a dossier write to the window (the Publish panel merges it)."""
    await broadcast_event({"type": "record_updated", "video_id": video_id, "rev": rev, "by": by})


# The library owns its own module (backend/library/); the guard and the two
# session seams are injected so that package never imports this one. See
# docs/plans/backend-library.md and docs/plans/publish-workspace.md.
app.include_router(build_library_router(
    require_library_actor, live_session=_live_session, on_record_changed=_record_changed
))


def _resolve_real(path) -> Optional[Path]:
    """Fully resolve ``path`` (expanduser + realpath, following symlinks) or
    return None if it can't be resolved. Resolving before the allowlist check is
    what stops a symlink inside the workspace from escaping it."""
    try:
        return Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _is_servable_path(path: str) -> bool:
    """Allowlist gate for the media endpoints.

    Returns True only when ``path`` is a file the renderer legitimately needs:
      1. the current transcription source (``current_result.audio_path``), or
      2. a file inside that source's HyperFrames workspace.
    Everything else — i.e. an arbitrary filesystem path — is refused. Both sides
    are realpath-resolved so symlinks can't be used to climb out of the
    workspace. This mirrors the containment idea in
    ``workspace_fs.resolve_in_workspace``; that helper takes *relative* paths
    while these endpoints receive *absolute* ones, hence the explicit
    realpath-match / parent-containment check here rather than a direct reuse.
    """
    if current_result is None or not current_result.audio_path:
        return False
    target = _resolve_real(path)
    if target is None:
        return False
    # 1) exact current source file
    source = _resolve_real(current_result.audio_path)
    if source is not None and target == source:
        return True
    # 2) inside the source's HyperFrames workspace
    workspace = _resolve_real(hyperframes_workspace(current_result.audio_path))
    if workspace is not None and (target == workspace or workspace in target.parents):
        return True
    return False


def make_sync_progress_callback(loop: asyncio.AbstractEventLoop):
    """Create a thread-safe progress callback bound to the given event loop."""
    def _callback(update: ProgressUpdate) -> None:
        asyncio.run_coroutine_threadsafe(broadcast_progress(update), loop)
    return _callback


# --- REST Endpoints ---

@app.get("/api/system-info", response_model=SystemInfo)
async def get_system_info():
    """Return detected hardware capabilities and recommendations."""
    return await asyncio.to_thread(detect_hardware)


@app.get("/api/languages")
async def get_languages():
    """Return all supported languages."""
    return {"languages": WHISPER_LANGUAGES}


@app.get("/api/models")
async def get_models():
    """Return available model sizes."""
    hw = await asyncio.to_thread(detect_hardware)
    return {
        "available": ["tiny", "base", "small", "medium", "large", "large-v2", "large-v3"],
        "recommended": hw.recommended_model.value,
    }


@app.get("/api/fonts/system", dependencies=[Depends(require_local_token)])
async def get_system_fonts():
    """Return installed font families that the local renderer can resolve."""
    return {"fonts": await asyncio.to_thread(list_system_font_families)}


@app.get("/api/status")
async def get_status():
    """Return current job status."""
    return current_status


@app.post("/api/cancel")
async def cancel_job():
    """Cancel the running transcription or video render job.

    The backend has at most one job in flight at a time, so we signal both
    cancel paths and let whichever is actually running pick it up.
    """
    if current_status.status in (JobStatus.IDLE, JobStatus.DONE, JobStatus.ERROR):
        return {"status": "no_job"}
    transcriber.cancel()
    cancel_render()
    if current_hf_cancel is not None:
        current_hf_cancel.set()
    await broadcast_progress(ProgressUpdate(status=JobStatus.IDLE, progress=0, message="Cancelled"))
    return {"status": "cancelled"}


@app.post("/api/render-cancel")
async def render_cancel():
    """Cancel the in-flight HyperFrames render (kills the CLI process tree).

    Distinct from /api/cancel so the renderer can stop a long HyperFrames render
    without also signalling the transcriber. No-op when nothing is rendering.
    """
    if current_hf_cancel is None:
        return {"status": "no_job"}
    current_hf_cancel.set()
    return {"status": "cancelling"}


@app.get("/api/serve-audio", dependencies=[Depends(require_local_token)])
async def serve_audio(path: str):
    """Serve the current source media to the frontend player.

    Auth + path-allowlisted: the caller must present a valid local token and the
    path must be the active transcription source (or a file in its workspace) —
    arbitrary filesystem reads are refused. ``FileResponse`` preserves HTTP Range
    support, which WaveSurfer / the <video> element rely on for seeking."""
    if not _is_servable_path(path):
        raise HTTPException(status_code=403, detail="Path not permitted")
    p = Path(path)
    if not p.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(p)


@app.get("/api/video-info", dependencies=[Depends(require_local_token)])
async def get_video_info(path: str):
    """Return display width, height, and fps for a video file using ffprobe.
    Accounts for rotation metadata so portrait videos are reported correctly.

    Auth + path-allowlisted identically to /api/serve-audio."""
    import json, subprocess
    if not _is_servable_path(path):
        raise HTTPException(status_code=403, detail="Path not permitted")
    p = Path(path)
    if not p.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    ffprobe = os.environ.get("CAPFORGE_FFPROBE", "ffprobe")
    try:
        out = subprocess.check_output(
            [ffprobe, "-v", "quiet", "-print_format", "json",
             "-show_streams", "-select_streams", "v:0", str(p)],
            stderr=subprocess.DEVNULL, timeout=10,
        )
        data = json.loads(out)
        stream = data.get("streams", [{}])[0]
        width  = stream.get("width")
        height = stream.get("height")

        # Detect rotation. Priority: side_data_list Display Matrix > stream tags.
        # The correct key in ffprobe JSON is "side_data_type", not "type".
        rotation = 0
        for sd in stream.get("side_data_list", []):
            sd_type = sd.get("side_data_type", "") or sd.get("type", "")
            if "Display Matrix" in sd_type:
                try:
                    rotation = int(sd.get("rotation", 0))
                except (ValueError, TypeError):
                    pass
                break

        if rotation == 0:
            # Fallback: Android-style rotate tag in stream tags
            rotate_tag = stream.get("tags", {}).get("rotate", "0")
            try:
                rotation = int(rotate_tag)
            except (ValueError, TypeError):
                pass

        if abs(rotation) in (90, 270):
            width, height = height, width

        fps_raw = stream.get("r_frame_rate", "0/1")
        num, den = (int(x) for x in fps_raw.split("/"))
        fps = round(num / den, 3) if den else 0
        logger.info("video-info %s → %dx%d rotation=%d fps=%.3f", p.name, width, height, rotation, fps)
        return {"width": width, "height": height, "fps": fps}
    except Exception as e:
        logger.warning("video-info failed for %s: %s", p.name, e)
        return {"width": None, "height": None, "fps": None}


@app.post("/api/warm")
async def warm_model(request: WarmRequest):
    """Pre-load the Whisper model so the first Start doesn't pay for it.

    Warm-on-drop: the renderer calls this when a file is dropped. Ungated, at the
    same loopback trust level as POST /api/transcribe. It deliberately never
    touches current_status and never broadcasts progress — a warm is invisible to
    the UI's job state machine.
    """
    if current_status.status not in (JobStatus.IDLE, JobStatus.DONE, JobStatus.ERROR):
        # A job is running, which means the model is already loading or loaded.
        return {"status": "busy"}

    loop = asyncio.get_running_loop()
    try:
        info = await loop.run_in_executor(None, lambda: transcriber.warm(request.model))
    except Exception:
        # A failed warm costs the user nothing but the pre-load: the next
        # transcribe loads the model itself.
        logger.exception("Model warm-up failed")
        raise HTTPException(status_code=500, detail="Model warm-up failed")
    return {"status": "warm", **info}


@app.post("/api/transcribe")
async def start_transcription(request: TranscribeRequest):
    """Start a transcription job. Runs in a background thread."""
    if current_status.status not in (JobStatus.IDLE, JobStatus.DONE, JobStatus.ERROR):
        raise HTTPException(status_code=409, detail="A transcription is already in progress")

    if not Path(request.audio_path).is_file():
        raise HTTPException(status_code=400, detail=f"Audio file not found: {request.audio_path}")

    # Reset
    replace_result(None)
    await broadcast_progress(ProgressUpdate(status=JobStatus.LOADING_MODEL, progress=0, message="Starting…"))

    # Run transcription in thread pool (it's CPU/GPU-bound)
    loop = asyncio.get_running_loop()
    progress_cb = make_sync_progress_callback(loop)
    try:
        result = await loop.run_in_executor(
            None,
            lambda: transcriber.transcribe(request, on_progress=progress_cb),
        )
        replace_result(result)

        # Auto-export if formats requested
        exported_files: list[str] = []
        if request.export_formats:
            await broadcast_progress(ProgressUpdate(
                status=JobStatus.EXPORTING, progress=95, message="Exporting files…"
            ))
            exported_files = _do_export(result, request.export_formats, request.output_dir, request.audio_path)

        await broadcast_progress(ProgressUpdate(
            status=JobStatus.DONE, progress=100,
            message="Done" + (f" — exported {len(exported_files)} file(s)" if exported_files else ""),
        ))
        return {"status": "ok", "segments": len(result.segments), "exported_files": exported_files}

    except TranscriptionCancelled:
        await broadcast_progress(ProgressUpdate(status=JobStatus.IDLE, progress=0, message="Cancelled"))
        return {"status": "cancelled"}
    except Exception as e:
        logger.exception("Transcription failed")
        friendly = explain(e)
        await broadcast_progress(ProgressUpdate(
            status=JobStatus.ERROR, progress=0,
            message=friendly.title, detail=friendly.hint,
        ))
        raise HTTPException(
            status_code=400 if isinstance(e, FileNotFoundError) else 500,
            detail={"title": friendly.title, "hint": friendly.hint, "raw": str(e)},
        )
    finally:
        # Opt-in "free the model after the job" — done for cancels and failures
        # too, since the user asked for the memory back either way.
        if request.release_model_after:
            try:
                await loop.run_in_executor(None, transcriber.unload_model)
            except Exception:
                logger.warning("Could not release the model after the job", exc_info=True)


@app.get("/api/result")
async def get_result(response: Response):
    """Return the latest transcription result."""
    if current_result is None:
        raise HTTPException(status_code=404, detail="No transcription result available")
    response.headers[RESULT_REV_HEADER] = result_rev()
    return current_result


@app.put("/api/result", dependencies=[Depends(require_local_token)])
async def update_result(
    updated: TranscriptionResult, if_match: Optional[str] = Header(None)
):
    """Save edited transcription result (subtitle corrections).

    The renderer pushes every user edit here, which is how an agent reads the
    transcript as the user sees it. Nothing is broadcast: the app is the source
    of this write, and echoing it back would loop.

    Auth-gated identically to the media endpoints: ``current_result`` is the
    allowlist anchor for /api/serve-audio, so an unauthenticated PUT here would
    let an attacker repoint that anchor at any file (then read it) or wipe the
    user's transcription. The renderer sends the local token via the
    ``X-CapForge-Local-Token`` header; an authorised agent's token is also
    accepted (see require_local_token)."""
    stale = stale_result_response(if_match)
    if stale is not None:
        return stale
    replace_result(updated)
    return {"status": "ok", "segments": len(updated.segments), "rev": result_rev()}


@app.post("/api/realign")
async def realign_segments(request: RealignRequest) -> RealignResponse:
    """Re-run WhisperX forced alignment on edited segments.

    Stateless: returns re-timed segments without touching the stored result —
    the renderer owns applying them. The audio path always comes from the
    current transcription (never the client), so this adds no file-read surface.
    """
    if current_status.status not in (JobStatus.IDLE, JobStatus.DONE, JobStatus.ERROR):
        raise HTTPException(status_code=409, detail="A transcription is already in progress")
    if current_result is None or not current_result.audio_path:
        raise HTTPException(status_code=400, detail="No transcription loaded — nothing to align against")
    audio_path = current_result.audio_path
    if not Path(audio_path).is_file():
        raise HTTPException(status_code=400, detail=f"Original media file not found: {audio_path}")
    language = request.language or current_result.language
    if not language:
        raise HTTPException(status_code=400, detail="No language available for alignment")

    loop = asyncio.get_running_loop()
    try:
        outcome = await loop.run_in_executor(
            None,
            lambda: transcriber.realign_segments(request.segments, audio_path, language),
        )
    except Exception as e:
        logger.exception("Realign failed")
        friendly = explain(e)
        raise HTTPException(
            status_code=500,
            detail={"title": friendly.title, "hint": friendly.hint, "raw": str(e)},
        )
    if outcome.alignment_degraded:
        # Preserve this warning on the stored result so GET /api/result,
        # reconnect resync, JSON export, and project saves can surface it.
        current_result.alignment_degraded = True
    return outcome


# --- Agent endpoints (token-guarded; drive the live UI) ---

# response_model=None: FastAPI otherwise treats the return annotation as the
# response_model and re-coerces the segments-only dict back through
# TranscriptionResult, re-adding the stripped `words`. We return the value verbatim.
@app.get("/api/agent/result", response_model=None, dependencies=[Depends(require_agent_token)])
async def agent_get_result(
    response: Response, include_words: bool = True
) -> TranscriptionResult | dict[str, Any]:
    """Agent read of the current transcript (same source as the UI).

    ``include_words=false`` returns a segments-only shape (each segment keeps
    ``text``/``start``/``end``/``speaker`` but drops its per-word timing array),
    which kills the LLM token blowout on review/grammar passes over long
    transcripts — see docs/plans/mcp-transcript-editing-ux.md Phase 2.
    """
    if current_result is None:
        raise HTTPException(status_code=404, detail="No transcription result available")
    response.headers[RESULT_REV_HEADER] = result_rev()
    if include_words:
        return current_result
    data = current_result.model_dump()
    for seg in data.get("segments", []):
        seg.pop("words", None)
    return data


@app.put("/api/agent/result", dependencies=[Depends(require_agent_token)])
async def agent_put_result(
    updated: TranscriptionResult, if_match: Optional[str] = Header(None)
):
    """Agent write of the transcript. Broadcasts ``result_updated`` so the open
    renderer picks up the change live."""
    stale = stale_result_response(if_match)
    if stale is not None:
        return stale
    replace_result(updated)
    rev = result_rev()
    await broadcast_event({"type": "result_updated", "source": "agent"})
    return {"status": "ok", "segments": len(updated.segments), "rev": rev}


# --- UI-state mirror (renderer → backend cache → agent) ---

@app.put("/api/ui-state")
async def put_ui_state(state: dict):
    """Renderer mirrors its StudioSettings + groups here (no token — loopback UI)."""
    global current_ui_state
    current_ui_state = state
    return {"status": "ok"}


@app.get("/api/agent/ui-state", dependencies=[Depends(require_agent_token)])
async def agent_get_ui_state():
    """Agent read of the current renderer UI state (style + groups + presets)."""
    if current_ui_state is None:
        raise HTTPException(status_code=404, detail="No UI state available — open a transcription")
    return current_ui_state


_LANG_CODE_RE = re.compile(LANG_CODE_PATTERN)


def _require_command_str(payload: dict, key: str, op: str) -> str:
    """Read a required non-empty string out of a relayed command payload."""
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(status_code=400, detail=f"{op} requires a non-empty '{key}' string")
    return value


def _validate_track_command(op: str, payload: dict) -> None:
    """Validate a caption-track command before it is broadcast.

    Same reasoning as ``load_video``: the renderer applies these to its own
    state, so a malformed one would otherwise vanish into the broadcast and the
    agent's confirm-by-poll would wait for an echo that never arrives. Only the
    *shape* is checked here — whether the track or the group ids exist is the
    renderer's answer, returned through the mirror echo.
    """
    # Every track write is confirmed by id, so an unnamed one is unconfirmable.
    _require_command_str(payload, "command_id", op)

    if op == "create_track":
        _require_command_str(payload, "track_id", op)
        lang = _require_command_str(payload, "lang", op)
        if not _LANG_CODE_RE.fullmatch(lang):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"create_track requires an ISO language code such as 'pl' or "
                    f"'pt-BR', got {lang!r}"
                ),
            )
    elif op == "set_track_text":
        entries = payload.get("entries")
        if not isinstance(entries, list) or not entries:
            raise HTTPException(
                status_code=400,
                detail="set_track_text requires a non-empty 'entries' list",
            )
        for i, entry in enumerate(entries):
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("group_id"), str)
                or not isinstance(entry.get("text"), str)
            ):
                raise HTTPException(
                    status_code=400,
                    detail=f"set_track_text entries[{i}] must be {{group_id: str, text: str}}",
                )


@app.post("/api/agent/command", dependencies=[Depends(require_agent_token)])
async def agent_command(cmd: dict):
    """Relay a style/emphasis/import command to the renderer over /ws/progress.

    Fire-and-forget: the renderer applies it to its own state (the source of
    truth for style); the agent can re-read /api/agent/ui-state to confirm.
    `apply_preset` is confirmable that way — the renderer echoes the applied
    name back as `appliedPreset`, which the MCP tool polls for before returning.

    Ops that cannot be confirmed by a later read validate here instead, so a bad
    call fails at the agent's request rather than vanishing into a broadcast.
    """
    op = cmd.get("op")
    if op not in AGENT_COMMAND_OPS:
        raise HTTPException(status_code=400, detail=f"Unknown command op: {op!r}")

    payload = cmd.get("payload", {}) or {}
    result: dict = {"status": "ok"}

    if op == "load_video":
        # Validate here rather than broadcasting a command the renderer would
        # drop silently. A bad path is the agent's most likely mistake in a
        # batch run, and it must fail loudly at the call it made.
        path = payload.get("path")
        if not isinstance(path, str) or not path.strip():
            raise HTTPException(status_code=400, detail="load_video requires a 'path' string")
        if not os.path.isfile(path):
            raise HTTPException(status_code=400, detail=f"File not found: {path}")
        if not ws_clients:
            raise HTTPException(
                status_code=409,
                detail="Open CapForge to load a video — no UI is connected.",
            )
        # The record is the library's half of a load; a failure to write it is
        # logged there and costs only the `video_id` key (see record_id_for_media).
        video_id = record_id_for_media(path)
        if video_id is not None:
            result = {**result, "video_id": video_id}

    if op == "open_video":
        # What the window cannot report — an unknown id, or a record it has no
        # snapshot to restore — is answered at the agent's own call.
        require_openable_record(_require_command_str(payload, "record_id", op))
        if not ws_clients:
            raise HTTPException(status_code=409, detail=NO_WINDOW_FOR_OPEN_VIDEO)

    if op in TRACK_COMMAND_OPS:
        _validate_track_command(op, payload)
        if not ws_clients:
            raise HTTPException(
                status_code=409,
                detail="Open CapForge to edit caption tracks — no UI is connected.",
            )

    await broadcast_event({"type": "agent_command", "op": op, "payload": payload})
    return result


async def _await_render_approval(meta: dict) -> bool:
    """Ask the connected UI to approve an agent-triggered final render and block
    until the human decides (or we time out). Returns True to proceed, False to
    cancel. Refuses outright if no UI is connected to approve."""
    if not ws_clients:
        raise HTTPException(
            status_code=409,
            detail="Open CapForge to approve the render — no UI is connected.",
        )
    approval_id = uuid.uuid4().hex
    loop = asyncio.get_running_loop()
    fut: "asyncio.Future[bool]" = loop.create_future()
    pending_render_approvals[approval_id] = fut
    await broadcast_event({"type": "render_approval_request", "id": approval_id, **meta})
    try:
        return await asyncio.wait_for(fut, timeout=RENDER_APPROVAL_TIMEOUT)
    except asyncio.TimeoutError:
        return False
    finally:
        pending_render_approvals.pop(approval_id, None)
        await broadcast_event({"type": "render_approval_resolved", "id": approval_id})


@app.post("/api/render-approval")
async def render_approval(body: dict):
    """The renderer (the human) approves or cancels a pending agent render request.

    Loopback UI endpoint (no token) — mirrors PUT /api/ui-state. `body` carries
    `{id, approved}` where `id` came from a `render_approval_request` event.
    """
    approval_id = body.get("id")
    approved = bool(body.get("approved", False))
    fut = pending_render_approvals.get(approval_id) if approval_id else None
    if fut is not None and not fut.done():
        fut.set_result(approved)
    return {"status": "ok"}


# --- Vision QA: single-frame render so the agent can SEE its output ---

def _describe_validation_errors(exc: ValidationError) -> str:
    """Render a Pydantic ValidationError as a short ``field (reason)`` list."""
    parts = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ()))
        msg = err.get("msg", "invalid")
        parts.append(f"{loc} ({msg})" if loc else msg)
    return ", ".join(parts) or "unknown field"


def _track_inventory(state: dict) -> list[dict]:
    """The compact ``{id, label, lang}`` list an unknown-track error reports, so
    the agent can retry with an id that exists instead of guessing."""
    tracks = state.get("tracks")
    if not isinstance(tracks, list):
        return []
    return [
        {"id": t.get("id"), "label": t.get("label"), "lang": t.get("lang")}
        for t in tracks
        if isinstance(t, dict)
    ]


def _mirrored_track_render(state: dict, track_id: str) -> Optional[dict]:
    """The render body the renderer mirrored for one caption track.

    Raises 404 with the track inventory when nothing in the mirror carries that
    id — including when no ``tracks`` key was mirrored at all (a renderer older
    than caption tracks), where the inventory is simply empty.
    """
    tracks = state.get("tracks")
    for track in tracks if isinstance(tracks, list) else []:
        if isinstance(track, dict) and track.get("id") == track_id:
            return track.get("render")
    raise HTTPException(
        status_code=404,
        detail={
            "title": f"Unknown track: {track_id!r}",
            "hint": (
                "The renderer mirrors one entry per open caption track. Pass one "
                "of the ids listed here, or omit track_id to use the active track."
            ),
            "tracks": _track_inventory(state),
        },
    )


def _req_track_id(req: dict) -> Optional[str]:
    """Read the optional ``track_id`` out of an agent request body.

    Absent or empty means "the active track", i.e. the historical behaviour.
    """
    track_id = req.get("track_id")
    if track_id is None:
        return None
    if not isinstance(track_id, str):
        raise HTTPException(status_code=400, detail="track_id must be a string")
    return track_id or None


def _req_max_lines(req: dict) -> int:
    """Read the layout scan's ``max_lines`` bound out of an agent request body."""
    raw = req.get("max_lines", DEFAULT_MAX_LINES)
    try:
        max_lines = int(raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=400, detail=f"max_lines must be an integer, got {raw!r}"
        ) from exc
    if max_lines < 1:
        raise HTTPException(status_code=400, detail="max_lines must be at least 1")
    return max_lines


def _agent_frame_inputs(track_id: Optional[str] = None) -> tuple[VideoRenderConfig, Optional[list]]:
    """Resolve the (config, custom_groups) the renderer last mirrored.

    ``track_id`` picks one caption track's mirrored render body; ``None`` reads
    the top-level ``render`` — the active track's body, and the historical
    behaviour every pre-tracks caller still gets unchanged.
    """
    if current_result is None:
        raise HTTPException(status_code=404, detail="No transcription result available")
    state = current_ui_state or {}
    render = state.get("render") if track_id is None else _mirrored_track_render(state, track_id)
    if not render or "config" not in render:
        raise HTTPException(
            status_code=409,
            detail="No render config mirrored yet — open the results screen in CapForge",
        )
    try:
        config = VideoRenderConfig(**render["config"])
    except ValidationError as exc:
        # A mirrored config that fails validation is bad CLIENT state, not a server
        # fault, so it must not surface as a 500. The known cause: a project saved
        # by an older build restored without merging STUDIO_DEFAULTS, where
        # `undefined / 100` is NaN, which JSON-serializes to null, which a
        # non-Optional float rejects (the same defect that shows up as a 422 on
        # /api/render-video). Letting it escape returned a bare "Internal Server
        # Error" that reads as "the backend is stuck" and sends debugging the wrong
        # way — so name the offending field and say what refreshes the mirror.
        raise HTTPException(
            status_code=409,
            detail={
                "title": "The mirrored render config is not valid",
                "hint": (
                    f"Invalid: {_describe_validation_errors(exc)}. The bad value is "
                    "in the app's current style, so re-mirroring reproduces it — set "
                    "the named field explicitly (set_style) or apply a different "
                    "preset. Watch the units: bg_opacity/max_width/position_* are "
                    "0-1 in this config but 0-100 in the UI's settings, while "
                    "shadow_opacity/highlight_opacity are 0-1 in both."
                ),
                "raw": str(exc),
            },
        ) from exc
    return config, render.get("custom_groups")


@app.post("/api/render-frame", dependencies=[Depends(require_agent_token)])
async def agent_render_frame(req: dict):
    """Render the subtitle frame at time ``t`` as a PNG the agent can view.

    Uses the live mirrored style. ``composite`` (default true) overlays the
    captions on the actual video frame so the agent can judge text-over-face
    and contrast; false returns the transparent overlay only. ``track_id``
    previews one caption track (default: the active one).
    """
    config, custom_groups = _agent_frame_inputs(_req_track_id(req))
    t = float(req.get("t", 0.0))
    composite = bool(req.get("composite", True))
    source = current_result.audio_path if composite else None
    loop = asyncio.get_running_loop()
    png = await loop.run_in_executor(
        None,
        lambda: render_qa_frame_png(current_result, config, t, composite, custom_groups, source),
    )
    return Response(content=png, media_type="image/png")


@app.post("/api/agent/check-layout", dependencies=[Depends(require_agent_token)])
async def agent_check_layout(req: dict):
    """Mechanical layout read at ``t``: caption bbox, frame-edge contact, and
    advisory safe-zone violations (platform: tiktok/reels/shorts/off).

    With ``scan: true`` it answers a different question — which of *all* the
    track's groups wrap past ``max_lines`` (default 2) or overflow the caption
    box. That pass measures instead of rendering (no frame is rasterized), which
    is what makes a whole-track check take milliseconds; it is the loop for a
    translated track, whose text routinely runs 10-15 % longer than the source.
    ``track_id`` selects the track (default: the active one).
    """
    config, custom_groups = _agent_frame_inputs(_req_track_id(req))
    loop = asyncio.get_running_loop()

    if req.get("scan"):
        max_lines = _req_max_lines(req)

        def _scan() -> dict:
            # groups_for_render first, so the scanned groups are the drawn ones
            # (custom groups verbatim, otherwise built from the transcript).
            groups = groups_for_render(current_result, config, custom_groups)
            return scan_layout(config, groups, max_lines)

        return await loop.run_in_executor(None, _scan)

    t = float(req.get("t", 0.0))
    platform = str(req.get("platform", "off"))
    return await loop.run_in_executor(
        None, lambda: analyze_layout(current_result, config, t, custom_groups, platform)
    )


@app.post("/api/export", dependencies=[Depends(require_local_token)])
async def export_result(request: ExportRequest):
    """Export the latest transcription result to the requested formats.

    With a ``track``, the *track's* groups are exported instead — its own text
    and timings, written next to the source as ``<stem>.<lang><ext>``. The track
    is carried in the request rather than read from the mirror because export is
    a UI action on state the renderer owns; the backend keeps no track state.

    ``segments`` is the same idea for the source track: edits live in the
    renderer, so ``current_result`` alone would export the unedited transcript
    (#23). The stored result is read, never replaced, by an export.
    """
    if current_result is None:
        raise HTTPException(status_code=404, detail="No transcription result to export")

    result = current_result
    name_suffix = ""
    if request.track is not None:
        # `lang` is pattern-gated on ExportTrack, so it is safe in a filename.
        result = TranscriptionResult(
            segments=request.track.segments,
            language=request.track.lang,
            audio_path=current_result.audio_path,
            duration=current_result.duration,
        )
        name_suffix = f".{request.track.lang}"
    elif request.segments is not None:
        result = current_result.model_copy(update={"segments": request.segments})

    output_dir = request.output_dir
    files = _do_export(
        result, request.formats, output_dir, current_result.audio_path,
        name_suffix=name_suffix,
    )
    return {"status": "ok", "files": files}


# --- WebSocket ---

@app.websocket("/ws/progress")
async def ws_progress(websocket: WebSocket):
    """WebSocket endpoint for live progress updates."""
    await websocket.accept()
    ws_clients.append(websocket)
    # Send current status immediately
    await websocket.send_text(current_status.model_dump_json())
    try:
        while True:
            # Keep connection alive; client can send pings
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        if websocket in ws_clients:
            ws_clients.remove(websocket)


# --- Video render endpoint ---

@app.post("/api/render-video", dependencies=[Depends(require_local_token)])
async def render_video(request: VideoRenderRequest):
    """Render a transparent subtitle overlay video from the current transcription."""
    global current_result

    if current_result is None:
        raise HTTPException(status_code=404, detail="No transcription result available")

    if current_status.status in (
        JobStatus.LOADING_MODEL, JobStatus.TRANSCRIBING, JobStatus.ALIGNING,
        JobStatus.DIARIZING, JobStatus.RENDERING, JobStatus.ENCODING,
    ):
        raise HTTPException(status_code=409, detail="Another job is in progress")

    await broadcast_progress(ProgressUpdate(
        status=JobStatus.RENDERING, progress=0, message="Starting video render…"
    ))

    loop = asyncio.get_running_loop()
    progress_cb = make_sync_progress_callback(loop)
    try:
        custom_groups_dicts = None
        if request.custom_groups:
            custom_groups_dicts = [g.model_dump() for g in request.custom_groups]

        output_path = await loop.run_in_executor(
            None,
            lambda: render_subtitle_video(
                current_result,
                request.config,
                request.output_dir,
                on_progress=progress_cb,
                source_video_path=current_result.audio_path if request.config.render_mode == "baked" else None,
                custom_groups=custom_groups_dicts,
                name_suffix=request.output_name_suffix,
            ),
        )

        await broadcast_progress(ProgressUpdate(
            status=JobStatus.DONE, progress=100, message=f"Video rendered: {output_path}"
        ))
        return {"status": "ok", "file": output_path}

    except RenderCancelled:
        await broadcast_progress(ProgressUpdate(
            status=JobStatus.IDLE, progress=0, message="Cancelled"
        ))
        return {"status": "cancelled"}
    except Exception as e:
        logger.exception("Video render failed")
        friendly = explain(e)
        await broadcast_progress(ProgressUpdate(
            status=JobStatus.ERROR, progress=0,
            message=friendly.title, detail=friendly.hint,
        ))
        raise HTTPException(
            status_code=400 if isinstance(e, FileNotFoundError) else 500,
            detail={"title": friendly.title, "hint": friendly.hint, "raw": str(e)},
        )


# --- HyperFrames composition endpoint ---

@app.get("/api/hyperframes/status")
async def hyperframes_status(probe: bool = False):
    """Preflight the HyperFrames CLI the backend would drive.

    Reports the detected CLI version and whether it is compatible, so the panel
    can refuse a render up front instead of failing mid-CLI. ``compat_ok`` is a
    tri-state: ``true`` (compatible), ``false`` (too old — ``compat_reasons[0]``
    carries the remediation message), or ``null`` (version unknown / probe failed
    — the render still proceeds, degrading gracefully). Pass ``?probe=1`` to force
    a fresh probe (e.g. right after a re-provision); otherwise the cached read is
    reused. Runs the probe in an executor so the event loop isn't blocked.
    """
    if probe:
        reset_version_cache()
    loop = asyncio.get_running_loop()
    compat = await loop.run_in_executor(None, check_cli_compat)
    return {
        "cli_version": compat["version"],
        "compat_ok": compat["ok"],
        "compat_reasons": compat["reasons"],
    }


@app.post("/api/export-hyperframes", dependencies=[Depends(require_local_token)])
async def export_hyperframes_endpoint(request: HyperframesRenderRequest):
    """Generate a HyperFrames composition from the current result; optionally render it.

    Mirrors /api/render-video: runs in an executor, broadcasts progress over
    /ws/progress, and resolves only when the work finishes.
    """
    if current_result is None:
        raise HTTPException(status_code=404, detail="No transcription result available")

    if current_status.status in (
        JobStatus.LOADING_MODEL, JobStatus.TRANSCRIBING, JobStatus.ALIGNING,
        JobStatus.DIARIZING, JobStatus.RENDERING, JobStatus.ENCODING,
    ):
        raise HTTPException(status_code=409, detail="Another job is in progress")

    # Human-in-the-loop gate: an agent-triggered FINAL render (use_ui_config is the
    # agent path) must be approved in the app first. The user's own panel render
    # (use_ui_config False) is already a deliberate click and is not gated.
    if request.render and request.use_ui_config:
        approved = await _await_render_approval({
            "quality": request.quality,
            "video_format": request.video_format,
        })
        if not approved:
            return {"status": "cancelled", "project": None, "file": None,
                    "message": "Render cancelled — keep iterating with previews."}

    # Resolve caption styling + groups. With use_ui_config (the agent's render
    # path) use what the renderer last mirrored so the output matches the live
    # UI; otherwise use the config/groups carried in the request (panel path).
    config = request.config
    custom_groups_dicts = (
        [g.model_dump() for g in request.custom_groups] if request.custom_groups else None
    )
    if request.use_ui_config:
        config, ui_groups = _agent_frame_inputs(request.track_id)
        if ui_groups is not None:
            custom_groups_dicts = ui_groups

    await broadcast_progress(ProgressUpdate(
        status=JobStatus.RENDERING, progress=0, message="Building HyperFrames composition…"
    ))

    # Publish a cancel signal for this render so POST /api/render-cancel can stop
    # the CLI's process tree mid-flight. Cleared in the finally below.
    global current_hf_cancel
    cancel_event = threading.Event()
    current_hf_cancel = cancel_event

    loop = asyncio.get_running_loop()
    sync_progress = make_sync_progress_callback(loop)

    def on_progress(pct: float, message: str) -> None:
        sync_progress(ProgressUpdate(
            status=JobStatus.RENDERING,
            progress=max(0.0, min(100.0, pct)),
            message=message,
        ))

    # Resolve where the user actually wants the output: an absolute dir they
    # chose, or — for an empty/relative value like the schema default "output" —
    # the folder next to the source file. Never the opaque backend CWD.
    out_dir = resolve_output_dir(request.output_dir, current_result.audio_path)
    # The suffix (".pl") names the caption track this render came from; it is
    # pattern-gated on the request model before it reaches a path.
    stem = (Path(current_result.audio_path).stem or "capforge") + request.output_name_suffix
    ext = ".webm" if request.video_format == "webm" else ".mp4"

    def _scaffold(into: str) -> str:
        return export_hyperframes_project(
            current_result,
            config,
            into,
            source_video_path=current_result.audio_path,
            custom_groups=custom_groups_dicts,
            caption_html=current_custom_caption_html,
        )

    def _coauthor_project() -> tuple[str, Optional[str]]:
        """Resolve the agent-owned project in the stable workspace, refreshing the
        CapForge-owned companions (transcript/captions) WITHOUT regenerating the
        agent's index.html. Seeds a starter project if the agent hasn't one yet.

        Returns ``(project_dir, warning)``. ``warning`` is set when a non-classic
        caption style was installed via ``sync_companions`` but the agent's
        index.html doesn't reference it (see ``detect_coauthor_caption_mismatch`` —
        Phase 3.5 of docs/plans/caption-style-visibility-feedback.md); ``None`` on
        a fresh seed (nothing to mismatch yet) or when the style is 'classic'/
        already wired.
        """
        workspace = hyperframes_workspace(current_result.audio_path)
        project_dir = coauthor_project_dir(current_result, workspace)
        index_html_path = project_dir / "index.html"
        if index_html_path.exists():
            sync_result = sync_companions(
                current_result, config, str(project_dir),
                source_video_path=current_result.audio_path,
                custom_groups=custom_groups_dicts,
                caption_html=current_custom_caption_html,
            )
            warning = detect_coauthor_caption_mismatch(
                index_html_path.read_text(encoding="utf-8"),
                getattr(config, "caption_style", "classic") or "classic",
                sync_result.get("captions"),
            )
            return str(project_dir), warning
        return _scaffold(workspace), None

    def _work() -> dict:
        # Co-author mode: the agent owns index.html, so render/preview the project
        # as-authored in the stable workspace — never re-scaffold or rmtree it.
        # coauthor_active() consults the durable marker so a backend restart can't
        # silently drop mode and re-scaffold over the agent's work.
        coauthor_dir = coauthor_project_dir(
            current_result, hyperframes_workspace(current_result.audio_path)
        )
        if coauthor_active(coauthor_dir):
            project_dir, warning = _coauthor_project()
            if not request.render:
                return {"project": project_dir, "file": None, "warning": warning}
            out_path = str(Path(out_dir) / f"{stem}_hyperframes{ext}")
            file = render_hyperframes_project(
                project_dir, out_path,
                quality=request.quality, video_format=request.video_format,
                fps=config.fps,
                on_progress=on_progress,
                cancel_event=cancel_event,
            )
            return {"project": None, "file": file, "warning": warning}

        if not request.render:
            # Open-in-Studio: scaffold into the canonical per-source workspace so
            # the Studio and the MCP agent's frame preview share ONE project
            # folder. The Studio serves this dir; the agent re-scaffolds the same
            # dir, so its edits surface on a Studio refresh instead of diverging.
            project_dir = _scaffold(hyperframes_workspace(current_result.audio_path))
            return {"project": project_dir, "file": None, "warning": None}

        # Render-to-file: scaffold into a throwaway temp dir so the user's folder
        # isn't littered with the intermediate composition — only the finished
        # video lands in out_dir. The temp dir is removed once rendering is done.
        scratch = tempfile.mkdtemp(prefix="capforge-hf-")
        try:
            project_dir = _scaffold(scratch)
            out_path = str(Path(out_dir) / f"{stem}_hyperframes{ext}")
            file = render_hyperframes_project(
                project_dir, out_path,
                quality=request.quality, video_format=request.video_format,
                fps=config.fps,
                on_progress=on_progress,
                cancel_event=cancel_event,
            )
            return {"project": None, "file": file, "warning": None}
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    try:
        result = await loop.run_in_executor(None, _work)
        await broadcast_progress(ProgressUpdate(
            status=JobStatus.DONE, progress=100,
            message=("HyperFrames render ready" if request.render else "HyperFrames project ready"),
        ))
        return {"status": "ok", **result}

    except HyperframesCancelledError as e:
        # User-initiated stop — not an error. Return IDLE so the panel resets.
        logger.info("HyperFrames render cancelled by user.")
        await broadcast_progress(ProgressUpdate(
            status=JobStatus.IDLE, progress=0, message="Render cancelled",
            code=e.code,
        ))
        return {"status": "cancelled", "code": e.code, "project": None, "file": None,
                "message": "Render cancelled."}
    except HyperframesRenderError as e:
        # Machine-readable classifier (cli_unavailable/cli_incompatible/timeout/…)
        # rides alongside the existing title/hint/raw fields — additive, not a rename.
        logger.warning("HyperFrames render unavailable/failed [%s]: %s", e.code, e)
        await broadcast_progress(ProgressUpdate(
            status=JobStatus.ERROR, progress=0,
            message="HyperFrames render failed", detail=str(e), code=e.code,
        ))
        raise HTTPException(
            status_code=400,
            detail={
                "title": "HyperFrames render failed",
                "hint": str(e),
                "raw": str(e),
                "code": e.code,
                "remedy": e.remedy,
            },
        )
    except Exception as e:
        logger.exception("HyperFrames export failed")
        friendly = explain(e)
        await broadcast_progress(ProgressUpdate(
            status=JobStatus.ERROR, progress=0,
            message=friendly.title, detail=friendly.hint,
        ))
        raise HTTPException(
            status_code=500,
            detail={"title": friendly.title, "hint": friendly.hint, "raw": str(e)},
        )
    finally:
        # Drop the cancel signal so a stale event can't abort the next render.
        if current_hf_cancel is cancel_event:
            current_hf_cancel = None


@app.get("/api/agent/find-moments", dependencies=[Depends(require_agent_token)])
async def find_moments_endpoint(query: str):
    """Find transcript moments matching `query` — used to time authored content to spoken words."""
    if current_result is None:
        raise HTTPException(status_code=404, detail="No transcription result available")
    return {"matches": find_transcript_moments(current_result, query)}


@app.get("/api/agent/find-semantic-moments", dependencies=[Depends(require_agent_token)])
async def find_semantic_moments_endpoint(kind: str):
    """Detect moments by category (numbers | cta | speaker_change) for timing
    authored content without a literal phrase."""
    if current_result is None:
        raise HTTPException(status_code=404, detail="No transcription result available")
    try:
        return {"matches": find_semantic_moments(current_result, kind)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/caption-styles")
async def caption_styles_endpoint():
    """Available caption styles: 'classic' + registry styles (+ the agent's custom
    style when one has been authored)."""
    from backend.exporters.hyperframes_captions import list_caption_styles
    styles = list_caption_styles()
    if current_custom_caption_html:
        styles.append({"name": "custom", "title": "Custom (agent)"})
    return {"styles": styles}


@app.get("/api/custom-caption-contract")
async def custom_caption_contract_endpoint():
    """The contract + a starter template for authoring a caption style from scratch."""
    from backend.exporters.hyperframes_captions import custom_caption_contract
    return custom_caption_contract()


@app.post("/api/agent/custom-caption", dependencies=[Depends(require_agent_token)])
async def set_custom_caption(payload: dict):
    """Store an agent-authored caption component (HTML). Validated here so the
    agent gets immediate, specific feedback before it ever renders."""
    from backend.exporters.hyperframes_captions import (
        CaptionStyleError,
        validate_custom_caption,
    )
    global current_custom_caption_html
    html = payload.get("html")
    if not isinstance(html, str):
        raise HTTPException(status_code=400, detail="Provide `html` (string).")
    try:
        validate_custom_caption(html)
    except CaptionStyleError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    current_custom_caption_html = html
    return {"status": "ok", "bytes": len(html)}


@app.get("/api/agent/custom-caption", dependencies=[Depends(require_agent_token)])
async def get_custom_caption():
    """Return the stored custom caption HTML (or null) — lets the agent read back
    what it set / iterate on it."""
    return {"html": current_custom_caption_html}


@app.post("/api/agent/preview-hyperframes-frame", dependencies=[Depends(require_agent_token)])
async def preview_hyperframes_frame(req: dict):
    """Render ONE frame of the HyperFrames composition (current caption style,
    over the video) at time `t` and return it as PNG.

    A fast single-frame preview (`hyperframes snapshot`, seconds not minutes) so
    the agent can SEE a custom/native caption style without a full render. Uses
    the live mirrored config (same as the agent render path).
    """
    if current_result is None:
        raise HTTPException(status_code=404, detail="No transcription result available")
    t = float(req.get("t", 0.0))
    config, ui_groups = _agent_frame_inputs()
    loop = asyncio.get_running_loop()

    def heartbeat(message: str) -> None:
        # Coarse "still capturing" tick from the snapshot subprocess. Sent as a
        # type-discriminated event so it never overwrites current_status.
        asyncio.run_coroutine_threadsafe(
            broadcast_event({"type": "hyperframes_progress", "message": message}), loop
        )

    def _work() -> bytes:
        workspace = hyperframes_workspace(current_result.audio_path)
        project_dir = coauthor_project_dir(current_result, workspace)
        # Co-author mode: preview the agent's OWN index.html — refresh only the
        # companions, never regenerate the composition the agent authored.
        # Durable marker check survives a backend restart mid-session.
        if coauthor_active(project_dir) and (project_dir / "index.html").exists():
            sync_result = sync_companions(
                current_result, config, str(project_dir),
                source_video_path=current_result.audio_path,
                custom_groups=ui_groups,
                caption_html=current_custom_caption_html,
            )
            # Same mismatch this endpoint's render-path counterpart warns about
            # (Phase 3.5, caption-style-visibility-feedback.md) — but this endpoint
            # returns raw PNG bytes (an Image, not JSON), so there's no response
            # field to carry a warning string. The preview itself is already
            # self-diagnosing (the agent SEES the un-styled frame), so we only log
            # server-side here rather than reshape the response contract.
            mismatch = detect_coauthor_caption_mismatch(
                (project_dir / "index.html").read_text(encoding="utf-8"),
                getattr(config, "caption_style", "classic") or "classic",
                sync_result.get("captions"),
            )
            if mismatch:
                logger.warning("Co-author caption style mismatch on preview: %s", mismatch)
            return snapshot_hyperframes_project(str(project_dir), t, on_progress=heartbeat)
        # Default: scaffold into the SAME canonical workspace the Studio serves, so
        # a preview re-generates the open Studio's project (not a separate copy).
        # ``ensure_`` skips the full scaffold when config+groups+transcript+source
        # are unchanged (the preview→tweak→preview fast path), and always falls
        # back to a full scaffold on any change.
        scaffolded = ensure_hyperframes_project(
            current_result,
            config,
            workspace,
            source_video_path=current_result.audio_path,
            custom_groups=ui_groups,
            caption_html=current_custom_caption_html,
        )
        return snapshot_hyperframes_project(scaffolded, t, on_progress=heartbeat)

    try:
        png = await loop.run_in_executor(None, _work)
    except HyperframesRenderError as e:
        logger.warning("HyperFrames preview failed [%s]: %s", e.code, e)
        raise HTTPException(
            status_code=400,
            detail={
                "title": "HyperFrames preview failed",
                "hint": str(e),
                "raw": str(e),
                "code": e.code,
                "remedy": e.remedy,
            },
        )
    return Response(content=png, media_type="image/png")


# --- Co-author workspace: sandboxed filesystem for the agent ---

def _coauthor_root() -> Path:
    """The current project's co-author folder — the one the Studio serves and the
    agent authors in. Computed (not required to exist): writes create it."""
    if current_result is None:
        raise HTTPException(status_code=404, detail="No transcription result available")
    return coauthor_project_dir(
        current_result, hyperframes_workspace(current_result.audio_path)
    )


@app.get("/api/agent/workspace", dependencies=[Depends(require_agent_token)])
async def agent_workspace():
    """The co-author project path + a shallow listing of the files the agent owns."""
    root = _coauthor_root()
    return {
        "path": str(root),
        "coauthor": coauthor_active(root),
        "tree": workspace_fs.list_tree(root),
    }


@app.get("/api/agent/workspace/file", dependencies=[Depends(require_agent_token)])
async def agent_workspace_read(path: str):
    """Read a workspace file as text (sandboxed)."""
    try:
        return {"path": path, "content": workspace_fs.read_file(_coauthor_root(), path)}
    except workspace_fs.WorkspaceError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.put("/api/agent/workspace/file", dependencies=[Depends(require_agent_token)])
async def agent_workspace_write(body: dict):
    """Write a workspace file (sandboxed: extension allowlist + size cap)."""
    try:
        return workspace_fs.write_file(
            _coauthor_root(), body.get("path", ""), body.get("content", "")
        )
    except workspace_fs.WorkspaceError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/agent/workspace/import", dependencies=[Depends(require_agent_token)])
async def agent_workspace_import(body: dict):
    """Copy an external file/folder (a custom effect block + assets) into the
    workspace under compositions/ (sandboxed, filtered, size-capped)."""
    try:
        return workspace_fs.import_path(
            _coauthor_root(), body.get("src", ""), body.get("dest_subdir", "compositions")
        )
    except workspace_fs.WorkspaceError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/agent/hyperframes-cli", dependencies=[Depends(require_agent_token)])
async def agent_hyperframes_cli(body: dict):
    """Run an allowlisted HyperFrames CLI subcommand (lint/inspect/compositions/
    info/docs) in the co-author workspace — the agent's dev loop."""
    args = body.get("args") or []
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise HTTPException(status_code=400, detail="args must be a list of strings")
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(
            None, lambda: run_hyperframes_cli(str(_coauthor_root()), args)
        )
    except HyperframesRenderError as e:
        raise HTTPException(status_code=400, detail=str(e))


# Shared co-author logic, called by BOTH the agent-gated `/api/agent/coauthor*`
# endpoints (MCP) and the ungated `/api/coauthor*` endpoints (the trusted local
# renderer, which only holds the backend port — not the agent token).

def _coauthor_status() -> dict:
    if current_result is None:
        return {"coauthor": current_coauthor, "path": None}
    root = _coauthor_root()
    return {"coauthor": coauthor_active(root), "path": str(root)}


async def _coauthor_enter() -> dict:
    """Seed a starter project (if none) the caller then owns, and flip mode on."""
    global current_coauthor
    if current_result is None:
        raise HTTPException(status_code=404, detail="No transcription result available")
    config, ui_groups = _agent_frame_inputs()
    workspace = hyperframes_workspace(current_result.audio_path)
    project_dir = coauthor_project_dir(current_result, workspace)
    # Write the durable marker BEFORE the resource it protects. If we crash after
    # this line but before/within the scaffold, a restart still reports co-author
    # active (coauthor_active() rehydrates from the marker) and _coauthor_project()
    # then sees no index.html and scaffolds cleanly — nothing to clobber.
    write_coauthor_marker(project_dir, True, source=current_result.audio_path)
    current_coauthor = True
    if not (project_dir / "index.html").exists():
        loop = asyncio.get_running_loop()
        # force_scaffold=True: this is the ONE intentional initial scaffold.
        await loop.run_in_executor(None, lambda: seed_coauthor_project(
            current_result, config, workspace,
            source_video_path=current_result.audio_path,
            custom_groups=ui_groups,
            caption_html=current_custom_caption_html,
            force_scaffold=True,
        ))
    # The agent now owns index.html and will diverge it. Drop the scaffold
    # fingerprint (including any the seed just wrote) so a later non-co-author
    # preview can never serve a stale cache hit against the agent's edits — it
    # will re-scaffold cleanly instead.
    clear_scaffold_fingerprint(project_dir)
    return {"coauthor": True, "path": str(project_dir)}


async def _coauthor_set(enable: bool) -> dict:
    global current_coauthor
    if not enable:
        current_coauthor = False
        # Flip the durable marker to inactive (kept as history — never delete it,
        # and never touch the agent's index.html).
        if current_result is not None:
            project_dir = coauthor_project_dir(
                current_result, hyperframes_workspace(current_result.audio_path)
            )
            write_coauthor_marker(project_dir, False, source=current_result.audio_path)
        return {"coauthor": False}
    return await _coauthor_enter()


async def _coauthor_sync_captions() -> dict:
    if current_result is None:
        raise HTTPException(status_code=404, detail="No transcription result available")
    project_dir = coauthor_project_dir(
        current_result, hyperframes_workspace(current_result.audio_path)
    )
    # Guard up front, before any filesystem work: sync_captions only makes sense
    # for a co-author project. Without this, a non-co-author call falls through to
    # sync_companions and dies with a generic FileNotFoundError→400 that reads like
    # a bug. Transcript edits already reach the live UI via update_words' own
    # result_updated broadcast — see docs/plans/mcp-transcript-editing-ux.md Phase 3.
    if not coauthor_active(project_dir):
        raise HTTPException(
            status_code=409,
            detail=(
                "Not in co-author mode — transcript edits already updated the live "
                "UI via update_words; sync_captions is only for co-author projects."
            ),
        )
    config, ui_groups = _agent_frame_inputs()
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(None, lambda: sync_companions(
            current_result, config, str(project_dir),
            source_video_path=current_result.audio_path,
            custom_groups=ui_groups, caption_html=current_custom_caption_html,
        ))
    except (FileNotFoundError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/agent/coauthor", dependencies=[Depends(require_agent_token)])
async def get_coauthor():
    """Whether co-author mode is on, plus the project path the agent owns."""
    return _coauthor_status()


@app.post("/api/agent/coauthor", dependencies=[Depends(require_agent_token)])
async def set_coauthor(body: dict):
    """Enter or exit co-author mode (agent). Entering seeds a complete, working
    starter project the agent then OWNS; CapForge then stops regenerating
    index.html and only refreshes companions. Exiting hands control back."""
    return await _coauthor_set(bool(body.get("enable", True)))


@app.post("/api/agent/coauthor/sync-captions", dependencies=[Depends(require_agent_token)])
async def coauthor_sync_captions():
    """Refresh ONLY the CapForge-owned companions (transcript + the captions
    sub-composition) in the co-author project — never the agent's index.html."""
    return await _coauthor_sync_captions()


async def _coauthor_install_caption_component(style: object) -> dict:
    """Install a HyperFrames registry caption component into the ACTIVE
    co-author project (Phase 5, docs/plans/caption-style-visibility-feedback.md).

    Additive-only: writes ``compositions/components/<style>.html`` and feeds it
    the current transcript, but never touches ``index.html`` — wiring it in via
    ``data-composition-src`` (and disabling any inline caption layer) stays the
    agent's job. This is the legitimate replacement for the old side-effect-only
    path where a component landed in the project only because a render's
    ``sync_companions`` happened to install it.
    """
    if current_result is None:
        raise HTTPException(status_code=404, detail="No transcription result available")
    if not isinstance(style, str) or not style.strip():
        raise HTTPException(status_code=400, detail="Provide `style` (non-empty string).")
    style = style.strip()
    # Strict slug check BEFORE anything else touches `style`: it flows into an
    # f-string path (component_rel_path) and the `npx hyperframes add <style>`
    # argv, so it must never contain path-traversal segments (e.g. "../evil") or
    # a leading "-" that could be parsed as a CLI flag (argument injection —
    # subprocess is list-form so this isn't shell injection, but a malformed
    # argv could still do something unintended). Deliberately NOT checked
    # against the live list_caption_styles() catalog: that shells out to the
    # CLI and the curated fallback can lag the real registry.
    if not re.match(r"^[a-z0-9][a-z0-9-]{0,63}$", style):
        raise HTTPException(
            status_code=400,
            detail=(
                f"'{style}' is not a valid caption style name — must be lowercase "
                "letters, digits, and hyphens only, starting with a letter or "
                "digit (e.g. 'caption-kinetic-slam')."
            ),
        )
    from backend.exporters.hyperframes_captions import CUSTOM_CAPTION_STYLE

    if style in ("classic", CUSTOM_CAPTION_STYLE):
        raise HTTPException(
            status_code=400,
            detail=(
                f"'{style}' is a CapForge-pipeline caption mode, not a registry "
                "component to install. Pick a registry style name instead (e.g. "
                "'caption-kinetic-slam')."
            ),
        )
    project_dir = coauthor_project_dir(
        current_result, hyperframes_workspace(current_result.audio_path)
    )
    # Same upfront guard as sync_captions — this only makes sense for an active
    # co-author project, so fail with a clear 409 rather than a confusing error
    # deeper in the install pipeline.
    if not coauthor_active(project_dir):
        raise HTTPException(
            status_code=409,
            detail=(
                "Not in co-author mode — install_caption_component only applies to "
                "an active co-author project. Call set_coauthor(enable=True) first."
            ),
        )
    config, ui_groups = _agent_frame_inputs()
    from backend.exporters.hyperframes_captions import CaptionStyleError

    loop = asyncio.get_running_loop()
    try:
        rel = await loop.run_in_executor(
            None,
            lambda: install_caption_component_for_coauthor(
                current_result, config, str(project_dir), style,
                custom_groups=ui_groups, caption_html=current_custom_caption_html,
            ),
        )
    except CaptionStyleError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "status": "ok",
        "path": rel,
        "hint": (
            f'Reference it from index.html via data-composition-src="{rel}"; '
            "replace/disable any inline caption layer to avoid double captions. "
            "The user must refresh the Studio tab to see changes."
        ),
    }


@app.post(
    "/api/agent/coauthor/install-caption-component",
    dependencies=[Depends(require_agent_token)],
)
async def coauthor_install_caption_component(body: dict):
    """Install a HyperFrames registry caption component (e.g.
    'caption-kinetic-slam') into the co-author project, additive-only — never
    touches index.html. See ``_coauthor_install_caption_component``."""
    return await _coauthor_install_caption_component(body.get("style"))


# Ungated UI mirrors — the local renderer (no agent token) drives co-author mode
# from the HyperFrames panel. Same loopback trust level as /api/export-hyperframes.

@app.get("/api/coauthor")
async def ui_get_coauthor():
    return _coauthor_status()


@app.post("/api/coauthor")
async def ui_set_coauthor(body: dict):
    """Enter/exit co-author mode from the CapForge UI (see set_coauthor)."""
    return await _coauthor_set(bool(body.get("enable", True)))


@app.post("/api/coauthor/sync-captions")
async def ui_coauthor_sync_captions():
    """Refresh the CapForge-owned caption + transcript companions from the UI."""
    return await _coauthor_sync_captions()


# --- Export helpers ---

EXPORTERS = {
    ExportFormat.SRT_WORD: (export_srt_word, ".srt"),
    ExportFormat.SRT_STANDARD: (export_srt_standard, ".srt"),
    ExportFormat.JSON: (export_json, ".json"),
    ExportFormat.VTT: (export_vtt, ".vtt"),
    ExportFormat.ASS: (export_ass, ".ass"),
    ExportFormat.SUBFORGE: (export_subforge, ".capforge"),
    # Distinct suffix so it never collides with the plain JSON export's ".json".
    ExportFormat.HYPERFRAMES: (export_hyperframes, "_hyperframes.json"),
}

# Suffix overrides to avoid collision when both SRT formats are requested
_SRT_SUFFIXES = {
    ExportFormat.SRT_WORD: "_word.srt",
    ExportFormat.SRT_STANDARD: "_standard.srt",
}


def _do_export(
    result: TranscriptionResult,
    formats: list[ExportFormat],
    output_dir: str,
    audio_path: str,
    name_suffix: str = "",
) -> list[str]:
    """Write exported files and return list of output paths.

    ``name_suffix`` is inserted after the source stem (``clip`` + ``.pl`` ->
    ``clip.pl.srt``) so one source can hold a subtitle file per caption track.
    It reaches a path, so callers must take it from a validated field.

    ``output_dir`` is resolved through ``resolve_output_dir`` (same sandbox as
    the HyperFrames export path): a non-absolute or otherwise unusable value
    falls back to the folder next to the source media rather than being
    honoured literally, so a client can't write outside a directory the user
    actually chose.
    """
    output_dir = resolve_output_dir(output_dir, audio_path)
    os.makedirs(output_dir, exist_ok=True)
    stem = Path(audio_path).stem + name_suffix
    both_srt = ExportFormat.SRT_WORD in formats and ExportFormat.SRT_STANDARD in formats
    written: list[str] = []

    for fmt in formats:
        exporter_fn, default_ext = EXPORTERS[fmt]
        if both_srt and fmt in _SRT_SUFFIXES:
            ext = _SRT_SUFFIXES[fmt]
        else:
            ext = default_ext
        out_path = Path(output_dir) / f"{stem}{ext}"
        content = exporter_fn(result)
        out_path.write_text(content, encoding="utf-8")
        written.append(str(out_path))
        logger.info("Exported: %s", out_path)

    return written


# --- Entry point for development ---

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("backend.main:app", host="127.0.0.1", port=53421, reload=True)
