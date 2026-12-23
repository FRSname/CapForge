"""Faithful HTML/CSS/GSAP caption generator — CapForge parity for HyperFrames.

The CapForge panel renders captions two ways that already match pixel-for-pixel:
the Canvas preview (`src/renderer/src/hooks/useSubtitleOverlay.ts`) and the Pillow
final render (`backend/exporters/video_render.py`). When the HyperFrames engine
renders captions it is effectively a *third* renderer, and it must match the other
two — otherwise entering co-author mode (or rendering with a native HyperFrames
caption) silently changes the look the user configured.

This module emits that third renderer. It reproduces the Canvas logic — every
`word_transition` mode (instant, crossfade, highlight, underline, bounce, scale,
karaoke, reveal, progressive, none), the group entrance/exit animations
(none/fade/slide/pop), text stroke, drop shadow, tracking, alignment, multi-line
grouping and positioning —
from the same `VideoRenderConfig` the other two renderers consume.

Design:
- The Python side stays small: it emits a compact ``CAP_CFG`` (style) + ``CAP_GROUPS``
  (word timings) payload and a *static* JS runtime that does all the work in the
  browser, generically, so there is no per-word JS string generation to drift.
- The runtime measures glyph metrics with a canvas 2D context using the SAME
  ``measureText('Ayg')`` approach as the Canvas preview, then positions DOM word
  spans and overlay elements (pill / underline / karaoke) with the SAME formulas.
  Text is real DOM (crisp), overlays are measured from the rendered layout.
- Determinism (HyperFrames contract): no ``Math.random`` / ``Date.now`` / infinite
  repeats. One group visible at a time, a hard ``tl.set`` kill at each group end.

Parity is anchored by ``backend/tests/test_caption_parity.py`` (Pillow vs the
HyperFrames snapshot). When you change a formula here, change it in
``useSubtitleOverlay.ts`` + ``video_render.py`` in lockstep (see CLAUDE.md
"Preview ↔ Render Parity").
"""

from __future__ import annotations

import html
import json
from typing import Optional

from backend.exporters import gradient
from backend.exporters.caption_draw import DEFAULT_BG_COLOR, DEFAULT_TEXT_COLOR
from backend.exporters.hyperframes_gradient_runtime import GRADIENT_RUNTIME_JS
from backend.exporters.hyperframes_rsvp_runtime import RSVP_BUILD_JS, RSVP_RUNTIME_JS
from backend.models.schemas import VideoRenderConfig


def _crossfade_dur(config: VideoRenderConfig) -> float:
    """Crossfade ramp seconds, from the render config so the three renderers share
    one value (mirrors ``CROSSFADE_DUR`` / ``video_render._CROSSFADE_DUR``)."""
    return float(config.crossfade_duration or 0.06)


def _gradient_css(value: str) -> str:
    """The canonical CSS for ``value`` if it is a gradient, else ``""``.

    Re-emitted from the *parsed* spec rather than passed through, so a value
    that came from a ``.cfpreset``, a ``.cfproj`` or an MCP ``set_style`` cannot
    carry trailing declarations into the render page's stylesheet.
    """
    spec = gradient.parse_gradient(value)
    return "" if spec is None else gradient.to_css(spec)


def caption_cfg(config: VideoRenderConfig) -> dict:
    """The style payload the JS runtime reads (camel keys mirror StudioSettings).

    All geometry/animation is derived in the runtime from these + measured glyph
    metrics, exactly as ``useSubtitleOverlay.ts`` does."""
    return {
        "resW": config.resolution_w,
        "resH": config.resolution_h,
        "fontFamily": config.font_family or "",
        "fontSize": config.font_size,
        "lineHeight": config.line_height,
        "tracking": config.tracking or 0,
        "lines": config.lines,
        "wordsPerGroup": config.words_per_group,  # row splitting only; groups arrive built
        "maxWidth": config.max_width,  # fraction 0-1
        "posX": config.position_x,     # fraction 0-1
        "posY": config.position_y,     # fraction 0-1
        "padH": config.bg_padding_h,
        "padV": config.bg_padding_v,
        # `bgColor`/`textColor` are the FLAT readings, so every consumer that
        # cannot take a gradient (a per-word box inheriting the global colour,
        # the highlight pill's text) keeps working and gets the gradient's
        # first stop. The gradient itself rides the two extra keys below, as a
        # CANONICAL string re-emitted from the parsed spec — the config value
        # never reaches a stylesheet verbatim.
        "bgColor": gradient.flat_color(config.bg_color, DEFAULT_BG_COLOR),
        "bgGradient": _gradient_css(config.bg_color),
        "bgOpacity": config.bg_opacity,
        "bgRadius": config.bg_corner_radius,
        "bgWidthExtra": config.bg_width_extra,
        "bgHeightExtra": config.bg_height_extra,
        "textOffsetX": config.text_offset_x,
        "textOffsetY": config.text_offset_y,
        "alignH": config.text_align_h,
        "alignV": config.text_align_v,
        "textColor": gradient.flat_color(config.text_color, DEFAULT_TEXT_COLOR),
        "textGradient": _gradient_css(config.text_color),
        "activeColor": config.active_word_color,
        "strokeWidth": config.stroke_width,
        "strokeColor": config.stroke_color,
        "shadowEnabled": bool(config.shadow_enabled),
        "shadowColor": config.shadow_color,
        "shadowOpacity": config.shadow_opacity,
        "shadowBlur": config.shadow_blur,
        "shadowOffsetX": config.shadow_offset_x,
        "shadowOffsetY": config.shadow_offset_y,
        "animation": config.animation,
        "animDur": config.animation_duration,
        "crossfadeDur": _crossfade_dur(config),
        "wordTransition": config.word_transition,
        "highlightTextColor": config.highlight_text_color or "",
        "hlPadX": config.highlight_padding_x,
        "hlPadY": config.highlight_padding_y,
        "hlRadius": config.highlight_radius,
        "hlOpacity": config.highlight_opacity,
        # Same getattr default as Pillow (video_render.py highlight_anim).
        "hlAnim": getattr(config, "highlight_animation", "jump"),
        "hlOffX": getattr(config, "highlight_offset_x", 0),
        "hlOffY": getattr(config, "highlight_offset_y", 0),
        "ulThickness": config.underline_thickness,
        "ulColor": config.underline_color or "",
        "ulOffsetY": config.underline_offset_y,
        "ulWidth": config.underline_width,
        "bounceStrength": config.bounce_strength,
        "scaleFactor": config.scale_factor,
        # RSVP reading mode. Emitted unconditionally (a caption_cfg key that appears
        # only in one mode is the drift test_caption_cfg_contract exists to catch).
        # Units: rsvpPivotX/rsvpEdgeFade are 0-1 fractions of the caption band,
        # rsvpContextOpacity a 0-1 fraction, rsvpSlideDuration plain SECONDS.
        "readingMode": config.reading_mode,
        "rsvpPivotX": config.rsvp_pivot_x,
        "rsvpFocusColor": config.rsvp_focus_color,
        "rsvpContextOpacity": config.rsvp_context_opacity,
        "rsvpSlideDuration": config.rsvp_slide_duration,
        "rsvpEdgeFade": config.rsvp_edge_fade,
        "rsvpReticle": bool(config.rsvp_reticle),
    }


def caption_markup(groups: list[dict]) -> str:
    """Pre-rendered caption DOM: one ``.cgroup`` per group, each a ``.cbubble``
    (positioned context for measured overlays) of ``.cw`` word spans. Text lives
    in the DOM (escaped); the runtime positions + animates by index."""
    blocks: list[str] = []
    for gi, group in enumerate(groups):
        spans = [
            f'<span id="cg-{gi}-w{wj}" class="cw">{html.escape(w["word"].strip())}</span>'
            for wj, w in enumerate(group["words"])
        ]
        blocks.append(
            f'<div id="cg-{gi}" class="cgroup">'
            f'<span id="cb-{gi}" class="cbubble">{"".join(spans)}</span>'
            f"</div>"
        )
    return "\n      ".join(blocks)


# Per-word override keys forwarded to the JS runtime — exactly the set Pillow
# honors (video_render.py _draw_word_list / _render_frame). ``custom_font_path``
# is deliberately absent: local paths must never leak into the HTML; the file
# itself is embedded server-side via a per-word @font-face
# (hyperframes_project._word_font_face_blocks), same mechanism as the main font.
_WORD_OVERRIDE_KEYS = (
    "text_color", "active_word_color", "font_size_scale", "bold", "font_family",
    "word_transition", "pos_offset_x", "pos_offset_y", "bounce_strength",
    "scale_factor", "underline_thickness", "underline_color", "underline_offset_y",
    "underline_width", "highlight_padding_x", "highlight_padding_y",
    "highlight_radius", "highlight_opacity", "highlight_offset_x", "highlight_offset_y",
    # Per-word background box (docs/plans/per-word-background.md). ``word_bg_opacity``
    # is the ENABLE FLAG and NEVER inherits: absent or <= 0 means no box, so it must
    # not fall back to CFG.bgOpacity. The rest do inherit when unset: color/radius/
    # width_extra/height_extra → CFG.bgColor/bgRadius/bgWidthExtra/bgHeightExtra,
    # padding_h/v → CFG.padH/padV, offset_x/y → 0 (no global equivalent). None is a
    # path, so none is HTML-excluded.
    "word_bg_opacity", "word_bg_color", "word_bg_radius", "word_bg_padding_h",
    "word_bg_padding_v", "word_bg_width_extra", "word_bg_height_extra",
    "word_bg_offset_x", "word_bg_offset_y",
)


def _word_entry(w: dict) -> dict:
    """One word's payload: timings plus a compact ``"o"`` object carrying only
    the override keys actually present (omitted entirely for plain words)."""
    ov = w.get("overrides") or {}
    o = {k: ov[k] for k in _WORD_OVERRIDE_KEYS if ov.get(k) is not None}
    if o:
        return {"s": w["start"], "e": w["end"], "o": o}
    return {"s": w["start"], "e": w["end"]}


def _group_entry(g: dict) -> dict:
    """One group's payload: timings + words, plus a sparse ``"pos"`` object when
    the group carries a position override (mirrors the per-word ``"o"`` shape)."""
    entry: dict = {
        "s": g["start"],
        "e": g["end"],
        "w": [_word_entry(w) for w in g["words"]],
    }
    pos = {k: g[k] for k in ("position_x", "position_y") if g.get(k) is not None}
    if pos:
        entry["pos"] = pos
    return entry


def caption_groups_json(groups: list[dict]) -> str:
    """Compact word-timing payload aligned by index with the DOM spans."""
    return json.dumps([_group_entry(g) for g in groups], ensure_ascii=False)


def caption_css(config: VideoRenderConfig) -> str:
    """Static CSS for the caption layer. Positions/sizes are set inline by the
    runtime; this only carries what CSS expresses better than JS (base type, the
    text stroke, the drop shadow)."""
    cfg = caption_cfg(config)
    stroke = ""
    if cfg["strokeWidth"] and cfg["strokeWidth"] > 0:
        stroke = (
            f'  -webkit-text-stroke: {cfg["strokeWidth"]}px {cfg["strokeColor"]};\n'
            "  paint-order: stroke fill;\n"
        )
    shadow = ""
    if cfg["shadowEnabled"]:
        a = max(0.0, min(1.0, cfg["shadowOpacity"]))
        sc = _rgba(cfg["shadowColor"], a)
        shadow = (
            f'  text-shadow: {cfg["shadowOffsetX"]}px {cfg["shadowOffsetY"]}px '
            f'{cfg["shadowBlur"]}px {sc};\n'
        )
    fam = cfg["fontFamily"] or "system-ui"
    return f""".captions {{ position: absolute; left: 0; top: 0; width: {cfg['resW']}px; height: {cfg['resH']}px; z-index: 10; pointer-events: none; }}
    .cgroup {{ position: absolute; left: 0; top: 0; width: 100%; height: 100%; opacity: 0; visibility: hidden; }}
    .cbubble {{ position: absolute; left: 0; top: 0; }}
    .cbubble-bg {{ position: absolute; }}
    .cw-bg {{ position: absolute; }}
    .cw {{
      position: absolute;
      white-space: nowrap;
      font-family: "{fam}", system-ui, sans-serif;
      font-size: {cfg['fontSize']}px;
      font-weight: 400;
      line-height: 1;
      letter-spacing: {cfg['tracking']}px;
      color: {cfg['textColor']};
{stroke}{shadow}    }}
    .cw-pill {{ position: absolute; }}
    .cw-underline {{ position: absolute; }}
    .cw-kfill {{ position: absolute; white-space: nowrap; overflow: hidden; }}
    /* RSVP: `.crsvp-band` is the STATIC wrapper carrying the edge-fade mask,
       `.crsvp-row` its sliding child, `.crsvp-guide` the reticle (see
       hyperframes_rsvp_runtime.py). */
    .crsvp-band {{ position: absolute; left: 0; top: 0; }}
    .crsvp-row {{ position: absolute; left: 0; top: 0; }}
    .crsvp-guide {{ position: absolute; }}"""


def _rgba(hex_color: str, opacity: float) -> str:
    h = (hex_color or "#000000").lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        r, g, b = (int(h[i : i + 2], 16) for i in (0, 2, 4))
    except (ValueError, IndexError):
        r, g, b = 0, 0, 0
    return f"rgba({r}, {g}, {b}, {max(0.0, min(1.0, opacity)):.3f})"


def caption_payload_js(config: VideoRenderConfig, groups: list[dict]) -> str:
    """``var CAP_CFG = {...}; var CAP_GROUPS = [...];`` for the runtime."""
    return (
        f"  var CAP_CFG = {json.dumps(caption_cfg(config), ensure_ascii=False)};\n"
        f"  var CAP_GROUPS = {caption_groups_json(groups)};\n"
    )


def caption_build_call() -> str:
    """The call that wires caption animations onto the shared root timeline."""
    return "  __capBuild(tl, CAP_CFG, CAP_GROUPS);\n"


# First half of the static runtime: the tiny colour helpers plus the font-ready
# gate the builder is deferred behind. The builder itself is
# ``_CAPTION_RUNTIME_BUILD_JS`` below, and the RSVP core is spliced between them —
# see ``CAPTION_RUNTIME_JS`` at the bottom of this file.
_CAPTION_RUNTIME_HELPERS_JS = r"""
function __capHexToRgb(hex){ var n=parseInt((hex||'').replace('#',''),16); return [(n>>16)&255,(n>>8)&255,n&255]; }
function __capRgb(c){ return 'rgb('+c[0]+','+c[1]+','+c[2]+')'; }

// Run `cb` only after the caption font is loaded, so the canvas measureText()
// inside __capBuild reports REAL glyph widths — not a fallback font's. Measuring
// before the @font-face decodes (the headless render's cold-cache case) bakes
// wrong word positions → captions look correctly fonted but mis-spaced ("words
// connected"). The live preview escapes this only because the font is warm.
// GROUPS (optional) lets the gate also await every distinct per-word face
// (font_family / bold overrides) — those spans are styled from JS, so nothing
// in the DOM would otherwise trigger their load before measurement.
// Raced against a timeout so a missing/never-loading font never hangs the render.
function __capWhenFontsReady(CFG, GROUPS, cb){
  if(typeof GROUPS === 'function'){ cb = GROUPS; GROUPS = null; }
  var done = false;
  function run(){ if(done) return; done = true; try { cb(); } catch(e){ if(window.console) console.error('[caption] build failed', e); } }
  try {
    var fam = CFG.fontFamily || '';
    var fonts = document.fonts;
    if(fonts && typeof fonts.load === 'function'){
      var specs = {};
      if(fam) specs['normal ' + (CFG.fontSize || 40) + 'px "' + fam + '"'] = 1;
      (GROUPS || []).forEach(function(g){ (g.w || []).forEach(function(wd){
        var o = wd.o; if(!o) return;
        var wfam = o.font_family || fam; if(!wfam) return;
        var size = Math.round((CFG.fontSize || 40) * (o.font_size_scale != null ? o.font_size_scale : 1));
        specs[(o.bold ? '700 ' : 'normal ') + size + 'px "' + wfam + '"'] = 1;
      }); });
      var keys = Object.keys(specs);
      if(keys.length){
        var loads = keys.map(function(s){ return fonts.load(s).catch(function(){}); });
        var ready = fonts.ready || Promise.resolve();
        Promise.race([
          Promise.all(loads.concat([ready])),
          new Promise(function(r){ setTimeout(r, 3000); })
        ]).then(run, run);
      } else if(fonts.ready){
        Promise.race([ fonts.ready, new Promise(function(r){ setTimeout(r, 3000); }) ]).then(run, run);
      } else {
        run();
      }
    } else if(fonts && fonts.ready){
      Promise.race([ fonts.ready, new Promise(function(r){ setTimeout(r, 3000); }) ]).then(run, run);
    } else {
      run();
    }
  } catch(e){ run(); }
}
"""

# Second half of the static runtime (spliced after the helpers and the RSVP core —
# see ``CAPTION_RUNTIME_JS`` at the bottom of this file): the builder itself,
# ported from useSubtitleOverlay.ts ``draw()``. Identical glyph metrics (canvas
# ``measureText('Ayg')``), identical word-position + box formulas, rendered to DOM
# with a GSAP timeline instead of a per-frame canvas paint.
_CAPTION_RUNTIME_BUILD_JS = r"""
function __capBuild(tl, CFG, GROUPS){
  var layer = document.getElementById('captions');
  if(!layer) return;
  var resW = CFG.resW, resH = CFG.resH;

  // Glyph metrics — identical to the Canvas preview (measureText of "Ayg").
  var mc = document.createElement('canvas').getContext('2d');
  var fontStr = 'normal ' + CFG.fontSize + 'px "' + (CFG.fontFamily || '-apple-system') + '", sans-serif';
  mc.font = fontStr;
  var ayg = mc.measureText('Ayg');
  var ascent = ayg.actualBoundingBoxAscent || CFG.fontSize * 0.8;
  var descent = ayg.actualBoundingBoxDescent || CFG.fontSize * 0.2;
  var textH = ascent + descent;
  var baselineShift = (ascent - descent) / 2;
  // Where the browser puts the baseline INSIDE a line-height:1 absolute span:
  // half-leading + FONT ascent (the hhea/OS2 metrics inline layout uses —
  // exposed by canvas fontBoundingBox*), NOT the ink ascent of 'Ayg'. Fonts
  // whose ascent+descent != 1em (CaviarDreams: 106px @ 90px em) otherwise
  // render the whole text ~8px off the Canvas/Pillow position. Falls back to
  // the ink ascent when fontBoundingBox* is unsupported.
  function spanBaseline(size, fm, inkAscent){
    var fa = fm.fontBoundingBoxAscent, fd = fm.fontBoundingBoxDescent;
    return (fa != null && fd != null) ? (size - fa - fd) / 2 + fa : inkAscent;
  }
  var spanBase = spanBaseline(CFG.fontSize, ayg, ascent);
  // Ascender→ink gap ('Ayg'). Pillow anchors words on the font ASCENDER line
  // (PIL 'la' anchor: y = center_y - text_h/2 - bbox[1]), so a font_size_scale
  // override word lands at center_y + (w_bbox[1] - bbox[1]) — ink-centred PLUS
  // the scaled-vs-base gap delta. Canvas fontBoundingBoxAscent - ink ascent is
  // that same gap; the delta term below reproduces Pillow exactly (0 for base).
  var gapBase = (ayg.fontBoundingBoxAscent != null ? ayg.fontBoundingBoxAscent : ascent) - ascent;
  var rowLineGap = textH * ((CFG.lineHeight || 1.2) - 1);
  var trk = CFG.tracking || 0;
  function measureWord(t){ if(!trk) return mc.measureText(t).width; var w=0; for(var i=0;i<t.length;i++){ w+=mc.measureText(t[i]).width; if(i<t.length-1) w+=trk; } return w; }
  var spaceW = mc.measureText(' ').width;

  var padH = CFG.padH, padV = CFG.padV;
  var sStroke = CFG.strokeWidth || 0;
  var maxW = (CFG.maxWidth != null ? CFG.maxWidth : 0.9) * resW;
  var bgOpacity = CFG.bgOpacity || 0;

  GROUPS.forEach(function(g, gi){
    var gEl = document.getElementById('cg-' + gi);
    if(!gEl) return;
    var bubble = gEl.querySelector('.cbubble');
    var spans = Array.prototype.slice.call(gEl.querySelectorAll('.cw'));

    // Measure each word (canvas advance widths — match the rendered DOM glyphs).
    // Per-word overrides (payload "o") resolve with the same fallback chain the
    // Canvas preview uses (useSubtitleOverlay.ts): size scale, family, weight.
    // Each word is measured with ITS OWN font so cursor advance + wrapping match
    // Pillow's per-word measurement; the inter-word space stays base-font.
    var wm = spans.map(function(sp, i){
      var wd = g.w[i], o = wd.o || {};
      var wSize = Math.round(CFG.fontSize * (o.font_size_scale != null ? o.font_size_scale : 1));
      var wFam = o.font_family || CFG.fontFamily || '-apple-system';
      var wStr = (o.bold ? '700 ' : 'normal ') + wSize + 'px "' + wFam + '", sans-serif';
      mc.font = wStr;
      var m = { el: sp, word: sp.textContent, width: measureWord(sp.textContent), s: wd.s, e: wd.e, o: o,
                size: wSize, fam: wFam, weight: o.bold ? '700' : '400', fstr: wStr,
                ascent: ascent, descent: descent, textH: textH, spanBase: spanBase,
                gap: gapBase };
      if(wStr !== fontStr){
        var a2 = mc.measureText('Ayg');
        m.ascent = a2.actualBoundingBoxAscent || wSize * 0.8;
        m.descent = a2.actualBoundingBoxDescent || wSize * 0.2;
        m.textH = m.ascent + m.descent;
        m.spanBase = spanBaseline(wSize, a2, m.ascent);
        m.gap = (a2.fontBoundingBoxAscent != null ? a2.fontBoundingBoxAscent : m.ascent) - m.ascent;
      }
      return m;
    });
    mc.font = fontStr;

    // Rows — greedy wrap for lines<=1, equal-slice for lines>1 (mirrors Canvas),
    // except that a group no longer than one row of a full caption stays whole
    // when it fits. Twin of video_render's wrap_rows.
    // RSVP is a LAYOUT mode: exactly ONE unwrapped row however wide, so `lines` is
    // ignored and the pivot places the text inside it (mirrors video_render's
    // `is_rsvp` branch: rows = [all_metrics]).
    var isRsvp = (CFG.readingMode || 'wrap') === 'rsvp';
    var rows = [];
    var numLines = CFG.lines || 1;
    var totalW = wm.reduce(function(s,m,i){ return s + m.width + (i>0?spaceW:0); }, 0);
    var fullCaptionRow = Math.ceil(CFG.wordsPerGroup / numLines);
    if(isRsvp){
      rows.push(wm);
    } else if(numLines <= 1){
      if(totalW > maxW && wm.length > 1){
        var row = [], rowW = 0;
        wm.forEach(function(m){
          var addW = row.length>0 ? spaceW + m.width : m.width;
          if(row.length>0 && rowW + addW > maxW){ rows.push(row); row=[m]; rowW=m.width; }
          else { row.push(m); rowW += addW; }
        });
        if(row.length) rows.push(row);
      } else { rows.push(wm); }
    } else if(wm.length > 0 && wm.length <= fullCaptionRow && totalW <= maxW){
      rows.push(wm);
    } else {
      var perRow = Math.ceil(wm.length / numLines);
      for(var r=0;r<numLines;r++){ var slice = wm.slice(r*perRow,(r+1)*perRow); if(slice.length) rows.push(slice); }
    }

    var rowWidths = rows.map(function(row){ var w=0; row.forEach(function(m,i){ w+=m.width; if(i<row.length-1) w+=spaceW; }); return w; });

    var bgWidthExtra = CFG.bgWidthExtra || 0, bgHeightExtra = CFG.bgHeightExtra || 0;
    var strokePad = sStroke;
    var totalTextH = rows.length*textH + (rows.length-1)*rowLineGap;
    // Position/alignment resolve BEFORE the background box is sized, because in
    // RSVP the box is sized to the caption BAND, which is centred on the row.
    // Per-group position override (payload "pos", fractions) beats CFG.
    var gp = g.pos || {};
    var cx = resW * (gp.position_x != null ? gp.position_x : (CFG.posX != null ? CFG.posX : 0.5));
    var cy = resH * (gp.position_y != null ? gp.position_y : (CFG.posY != null ? CFG.posY : 0.82));

    var alignH = CFG.alignH || 'center', alignV = CFG.alignV || 'middle';
    var txOff = CFG.textOffsetX || 0, tyOff = CFG.textOffsetY || 0;
    var alignShiftX = alignH==='left' ? -bgWidthExtra/2 : alignH==='right' ? bgWidthExtra/2 : 0;
    var alignShiftY = alignV==='top' ? -bgHeightExtra/2 : alignV==='bottom' ? bgHeightExtra/2 : 0;

    // The RSVP caption band: `maxW` (= resW * maxWidth, the wrap path's usable
    // caption width — NOT a second width concept) centred on the exact column the
    // row's text is placed around, i.e. rsvp_layout.caption_band(config, center_x)
    // with center_x = cx + align_shift_x + text_offset_x. So `alignH` is not inert:
    // it still moves the whole band when bgWidthExtra opens up slack.
    var rowCenterX = cx + alignShiftX + txOff;
    var band = isRsvp ? { left: rowCenterX - maxW/2, width: maxW } : null;
    var pivotPx = band ? band.left + band.width * (CFG.rsvpPivotX != null ? CFG.rsvpPivotX : 0.35) : 0;
    // In RSVP the group background box frames the BAND — the window the line slides
    // inside — never the row: the row is unwrapped and can be far wider than the
    // frame, and a text-sized box is one the caption visibly slides out of.
    var maxRowW = band ? band.width : Math.max.apply(null, rowWidths);
    var bgCenterX = band ? band.left + band.width/2 : cx;
    var bgW = maxRowW + padH*2 + strokePad*2 + bgWidthExtra;
    var bgH = totalTextH + padV*2 + strokePad*2 + bgHeightExtra;

    // Bubble is a positioned context spanning the canvas so children use absolute
    // coords in resolution space.
    bubble.style.left = '0px'; bubble.style.top = '0px';
    bubble.style.width = resW + 'px'; bubble.style.height = resH + 'px';

    // Background pill behind everything. The `> 0` size gate is RSVP-only, like
    // Pillow's: bg_*_extra reaches -50 and can invert the box (PIL raises), and
    // mirroring that on the wrap path would change long-standing behaviour.
    if(bgOpacity > 0 && (!isRsvp || (bgW > 0 && bgH > 0))){
      var bg = document.createElement('div');
      bg.className = 'cbubble-bg';
      bg.style.left = (bgCenterX - bgW/2) + 'px';
      bg.style.top = (cy - bgH/2) + 'px';
      bg.style.width = bgW + 'px';
      bg.style.height = bgH + 'px';
      bg.style.background = CFG.bgColor;
      bg.style.opacity = String(bgOpacity);
      bg.style.borderRadius = CFG.bgRadius + 'px';
      bubble.insertBefore(bg, bubble.firstChild);
    }

    // ── Gradient text ──────────────────────────────────────────────────
    // The fill is anchored to the CAPTION BLOCK BOX — the same rect the
    // background box occupies, and the same `caption_box` Pillow uses — so
    // `background-size` + `background-position` re-express that box in the
    // target element's own coordinates. `background-clip: text` then pours it
    // through the glyphs, which is what Pillow does with a layer alpha mask.
    var gradCss = CFG.textGradient || '';
    var boxLeft = bgCenterX - bgW/2, boxTop = cy - bgH/2;
    // A word whose painted colour is NOT the base text colour keeps it: a
    // per-word `text_color`, and every word in `crossfade`, whose `color` GSAP
    // animates (a background-clip fill would hide that animation, so all three
    // renderers agree a colour-ANIMATING word stays flat).
    // `m.mode` is not assigned until the overlay pass below, so the word's
    // effective transition is re-derived here from the same expression.
    function gradEligible(m){
      return !!gradCss && !m.o.text_color && (m.o.word_transition || mode) !== 'crossfade';
    }
    // `el` is filled from the gradient as if it covered the caption box, with
    // (elLeft, elTop) its own position in resolution coordinates.
    function applyGradient(el, elLeft, elTop){
      el.style.backgroundImage = gradCss;
      el.style.backgroundRepeat = 'no-repeat';
      el.style.backgroundSize = bgW + 'px ' + bgH + 'px';
      el.style.backgroundPosition = (boxLeft - elLeft) + 'px ' + (boxTop - elTop) + 'px';
      el.style.backgroundClip = 'text';
      el.style.webkitBackgroundClip = 'text';
      el.style.webkitTextFillColor = 'transparent';
    }
    // Position each word span (visual centre on its row), then build per-word
    // overlays as the active mode needs.
    var mode = CFG.wordTransition || 'instant';
    var pills = [], underlines = [], kfills = [];
    if(!isRsvp) rows.forEach(function(row, ri){
      var rowY = cy + alignShiftY + tyOff - totalTextH/2 + textH/2 + ri*(textH + rowLineGap);
      var wx = cx + alignShiftX + txOff - rowWidths[ri]/2;
      var prevInRow = null;
      row.forEach(function(m){
        // DOM span top: the browser puts the word's baseline spanBase below the
        // span top (half-leading + FONT ascent — spanBaseline above), so
        // top = desired baseline (rowY + (ascent-descent)/2, the Canvas/Pillow
        // formula) - spanBase. Using the ink ascent here instead lands the text
        // ~8px off for fonts whose ascent+descent != 1em (CaviarDreams).
        // Override words use their OWN metrics — equivalent to Pillow's
        // scaled-word centering word_y = y - (w_text_h - text_h)/2.
        // pos_offset_x/y is additive per word; must NOT shift the cursor.
        var ox = m.o.pos_offset_x || 0, oy = m.o.pos_offset_y || 0;
        var spanLeft = wx + ox;
        var spanTop = rowY + (m.gap - gapBase) + (m.ascent - m.descent)/2 - m.spanBase + oy;
        m.el.style.left = spanLeft + 'px';
        m.el.style.top = spanTop + 'px';
        if(m.fstr !== fontStr){
          m.el.style.fontSize = m.size + 'px';
          m.el.style.fontFamily = '"' + m.fam + '", system-ui, sans-serif';
          m.el.style.fontWeight = m.weight;
        }
        if(m.o.text_color) m.el.style.color = m.o.text_color;
        // Wrap-mode spans never move, so anchoring the gradient per span is
        // exact. (RSVP cannot do this — its row SLIDES, so the gradient goes
        // on the static band instead; see hyperframes_rsvp_runtime.py.)
        if(gradEligible(m)) applyGradient(m.el, spanLeft, spanTop);
        m.cxc = wx + m.width/2; m.cyc = rowY; m.x = wx; m.ox = ox; m.oy = oy;
        // Row-local previous word: Pillow's highlight slide gates on
        // active_idx > 0 WITHIN the wrapped row (_draw_word_list runs per row),
        // so the pill never slides across a line break.
        m.prev = prevInRow; prevInRow = m;
        wx += m.width + spaceW;
      });
    });

    // Helper makers (appended to bubble; absolute, resolution coords). Each
    // reads the word's own overrides with CFG fallbacks — mirroring Pillow's
    // active-word pill/underline semantics (video_render.py _draw_word_list).

    // Per-word background box: the group background box (.cbubble-bg above)
    // scoped to ONE word's extents — docs/plans/per-word-background.md. Stacking
    // is group bg → word box → highlight pill → words (§0.5), and unlike
    // pill/underline/etc it is transition-INDEPENDENT: never gate it on m.mode.
    // Static, so no anim alpha here (accepted delta: CLAUDE.md → Accepted deltas, §0.6).
    // `parent` (RSVP only) redirects the box into the masked sliding row, and
    // `m.bgEl`/`m.bgAlpha` let that caller dim a CONTEXT word's box without owning
    // a second copy of this code.
    function mkWordBg(m, parent){
      var o = m.o;
      // Enable gate: presence AND value. Opacity alone does NOT inherit — an absent
      // key must not box every word whenever the global bg is on; the rest DO inherit.
      var opacity = o.word_bg_opacity;
      if(opacity == null || opacity <= 0) return;
      var color   = o.word_bg_color || CFG.bgColor;            // "" means unset
      var radius  = o.word_bg_radius != null ? o.word_bg_radius : CFG.bgRadius;
      // Pad clamp + strokePad*2 below double-count the stroke like the group box (per-word-background.md §0.4).
      var wPadH   = Math.max(o.word_bg_padding_h != null ? o.word_bg_padding_h : CFG.padH, sStroke + 2);
      var wPadV   = Math.max(o.word_bg_padding_v != null ? o.word_bg_padding_v : CFG.padV, sStroke + 2);
      var wExtra  = o.word_bg_width_extra  != null ? o.word_bg_width_extra  : bgWidthExtra;
      var hExtra  = o.word_bg_height_extra != null ? o.word_bg_height_extra : bgHeightExtra;
      var offX    = o.word_bg_offset_x != null ? o.word_bg_offset_x : 0;  // no global
      var offY    = o.word_bg_offset_y != null ? o.word_bg_offset_y : 0;  // equivalent
      // Height from the word's OWN (scaled) text height, like the pill.
      var boxW = m.width + wPadH*2 + strokePad*2 + wExtra;
      var boxH = m.textH + wPadV*2 + strokePad*2 + hExtra;
      // Degenerate/empty rects: Canvas + Pillow skip identically (§0.7).
      if(m.width <= 0 || boxW <= 0 || boxH <= 0) return;
      // Centred on the word as drawn (m.cyc is row-local), then nudged.
      var bcx = m.x + m.ox + m.width/2 + offX;
      var bcy = m.cyc + m.oy + offY;
      var b = document.createElement('div'); b.className='cw-bg';
      b.style.left = (bcx - boxW/2) + 'px';
      b.style.top = (bcy - boxH/2) + 'px';
      b.style.width = boxW + 'px';
      b.style.height = boxH + 'px';
      b.style.background = color;
      b.style.borderRadius = radius + 'px';
      b.style.opacity = String(opacity);
      // Under the words; the .cw-pill branch is defensive — none exists on this pass.
      if(parent) parent.appendChild(b);
      else bubble.insertBefore(b, bubble.querySelector('.cw-pill') || bubble.querySelector('.cw'));
      m.bgEl = b; m.bgAlpha = opacity;
      return b;
    }

    function mkPill(m){
      var o = m.o;
      var wHlPadX = Math.max(o.highlight_padding_x != null ? o.highlight_padding_x : CFG.hlPadX, sStroke + 2);
      var wHlPadY = Math.max(o.highlight_padding_y != null ? o.highlight_padding_y : CFG.hlPadY, sStroke + 2);
      var wHlOffX = o.highlight_offset_x != null ? o.highlight_offset_x : (CFG.hlOffX||0);
      var wHlOffY = o.highlight_offset_y != null ? o.highlight_offset_y : (CFG.hlOffY||0);
      m.hlPadX = wHlPadX;  // slide tween re-derives the padded rect from this
      m.hlPadY = wHlPadY;  // slide tween re-derives the padded rect from this
      m.hlOffX = wHlOffX;  // slide tween adds this to BOTH from/to (rigid translate)
      m.hlOffY = wHlOffY;  // slide tween adds this to BOTH from/to (rigid translate)
      var p = document.createElement('div'); p.className='cw-pill';
      p.style.left = (m.x + m.ox - wHlPadX + wHlOffX) + 'px';
      // Pill hugs the ACTIVE word's own (scaled) text height (Pillow: active_text_h
      // via _resolve_scaled_font) — not the group's global textH.
      p.style.top = (m.cyc + m.oy - m.textH/2 - wHlPadY + wHlOffY) + 'px';
      p.style.width = (m.width + wHlPadX*2) + 'px';
      p.style.height = (m.textH + wHlPadY*2) + 'px';
      p.style.background = CFG.activeColor;  // global — Pillow never recolors the pill per word
      p.style.borderRadius = (o.highlight_radius != null ? o.highlight_radius : CFG.hlRadius) + 'px';
      p.style.opacity = '0';
      bubble.insertBefore(p, bubble.querySelector('.cw'));
      return p;
    }
    function mkUnderline(m){
      var o = m.o;
      var u = document.createElement('div'); u.className='cw-underline';
      var ulWCfg = o.underline_width != null ? o.underline_width : CFG.ulWidth;
      var ulW = ulWCfg > 0 ? ulWCfg : m.width;
      var ulX = ulWCfg > 0 ? m.x + m.ox + (m.width - ulW)/2 : m.x + m.ox;
      u.style.left = ulX + 'px';
      // Bar sits under the word's OWN text height (Pillow: center_y + w_text_h/2).
      u.style.top = (m.cyc + m.textH/2 + (o.underline_offset_y != null ? o.underline_offset_y : CFG.ulOffsetY) + m.oy) + 'px';
      u.style.width = ulW + 'px';
      u.style.height = (o.underline_thickness != null ? o.underline_thickness : CFG.ulThickness) + 'px';
      u.style.background = o.underline_color || CFG.ulColor || CFG.activeColor;
      u.style.opacity = '0';
      bubble.appendChild(u);
      return u;
    }
    function mkKFill(m){
      var k = document.createElement('span'); k.className='cw-kfill';
      k.textContent = m.el.textContent;
      k.style.left = m.el.style.left; k.style.top = m.el.style.top;
      k.style.fontFamily = getComputedStyle(m.el).fontFamily;
      k.style.fontSize = m.size + 'px';
      k.style.fontWeight = m.weight;
      k.style.letterSpacing = trk + 'px';
      k.style.color = m.o.active_word_color || CFG.activeColor;
      k.style.width = '0px';
      bubble.appendChild(k);
      return k;
    }

    // RSVP replaces layout itself, so it owns positioning, the three-piece active
    // word, the per-word boxes (through mkWordBg), the band's edge-fade mask, the
    // reticle and its own slide/colour timeline; `wordTransition` and its
    // sub-settings are ignored by design, the group entry/exit animation below is
    // not. See hyperframes_rsvp_runtime.py.
    if(isRsvp){
      __capRsvpBuild({
        tl: tl, CFG: CFG, g: g, bubble: bubble, wm: wm, mc: mc, fontStr: fontStr,
        measureWord: measureWord, mkWordBg: mkWordBg, band: band, pivotPx: pivotPx,
        // The wrap path's `rowY` with ri = 0 — one row, so totalTextH === textH.
        rowCenterY: cy + alignShiftY + tyOff - totalTextH/2 + textH/2,
        textH: textH, gapBase: gapBase, spaceW: spaceW, trk: trk,
        resW: resW, resH: resH,
        // RSVP applies the gradient to its STATIC band, not per span — its row
        // slides, and Pillow's gradient is fixed in frame space.
        gradCss: gradCss, applyGradient: applyGradient
      });
    }

    // Boxes first, so they land under the overlays below. Runs over EVERY word,
    // not just the active one; mkWordBg self-gates and keeps no state.
    if(!isRsvp) wm.forEach(function(m){ mkWordBg(m); });

    // Per-word effective transition (Pillow: w_word_trans) picks the overlay —
    // pill only for effective-'highlight' words, underline for 'underline',
    // karaoke fill for 'karaoke'. Pillow's pill gating on the ACTIVE word's
    // transition falls out naturally: only the active word's own overlay shows.
    if(!isRsvp) wm.forEach(function(m){
      m.mode = m.o.word_transition || mode;
      if(m.mode === 'highlight') m.pill = mkPill(m);
      if(m.mode === 'underline') m.underline = mkUnderline(m);
      if(m.mode === 'karaoke') m.kfill = mkKFill(m);
    });

    // ── Timeline: group entrance/exit + per-word behavior ──
    var anim = CFG.animation || 'none';
    var animDur = CFG.animDur || 0;
    var sel = '#cg-' + gi;
    tl.set(sel, { visibility: 'visible' }, g.s);
    // Entry/exit ease is QUADRATIC: Canvas easeOut (useSubtitleOverlay.ts) and
    // Pillow _ease_out are both 1-(1-t)^2, and GSAP 'power1' IS that quad —
    // 'power2' is cubic (the same naming trap as the highlight slide below).
    // Exit: Canvas alpha = easeOut(remaining/dur) = 1-p^2 in tween progress p,
    // and a GSAP to-opacity-0 tween gives alpha = 1-E(p), so E = 'power1.in' (p^2).
    if(anim === 'none' || animDur <= 0){
      tl.set(sel, { opacity: 1, y: 0, scale: 1 }, g.s);
    } else if(anim === 'fade'){
      tl.fromTo(sel, { opacity: 0 }, { opacity: 1, duration: animDur, ease: 'power1.out', overwrite: 'auto' }, g.s);
    } else if(anim === 'slide'){
      var slidePx = resH * 0.04;
      tl.fromTo(sel, { opacity: 0, y: slidePx }, { opacity: 1, y: 0, duration: animDur, ease: 'power1.out', overwrite: 'auto' }, g.s);
    } else if(anim === 'pop'){
      gEl.style.transformOrigin = (cx) + 'px ' + (cy) + 'px';
      tl.fromTo(sel, { opacity: 0, scale: 0.85 }, { opacity: 1, scale: 1, duration: animDur, ease: 'power1.out', overwrite: 'auto' }, g.s);
    }

    // Per-word color / effects. Each word animates under its EFFECTIVE
    // transition (m.mode) with per-word colors/params falling back to CFG —
    // the same chain Pillow resolves in _draw_word_list.
    var base = CFG.textColor, active = CFG.activeColor;
    var hlText = CFG.highlightTextColor || CFG.bgColor;
    if(!isRsvp) wm.forEach(function(m){
      var w = m.el, o = m.o;
      var wBase = o.text_color || base, wActive = o.active_word_color || active;
      if(m.mode === 'instant'){
        tl.set(w, { color: wActive }, m.s);
        tl.set(w, { color: wBase }, m.e);
      } else if(m.mode === 'crossfade'){
        var cdur = CFG.crossfadeDur || 0.06;
        tl.fromTo(w, { color: wBase }, { color: wActive, duration: cdur, ease: 'none', overwrite: 'auto' }, m.s);
        tl.to(w, { color: wBase, duration: cdur, ease: 'none', overwrite: 'auto' }, Math.max(m.s, m.e - cdur));
      } else if(m.mode === 'highlight'){
        tl.set(m.pill, { opacity: (o.highlight_opacity != null ? o.highlight_opacity : CFG.hlOpacity) }, m.s);
        if(CFG.hlAnim === 'slide' && m.prev){
          // Pillow slide (video_render.py _draw_word_list): pill lerps from the
          // PREVIOUS word's raw rect (prev x/width/textH — no prev pos offsets)
          // to the active word's rect (its own, possibly font_size_scale'd,
          // textH), BOTH padded with the ACTIVE word's padding and offset
          // (m.hlPadX/Y, m.hlOffX/Y — rigid, applied to both endpoints, never
          // lerped), with t_ease = 1 - (1 - clamp(raw_t*2.5, 0, 1))^2 — a
          // quadratic ease-out finishing at 40% of the word duration. GSAP
          // 'power1.out' IS that quad curve (power2.out would be cubic);
          // duration dur/2.5 makes tween progress == clamp(raw_t*2.5). First
          // word of a row and jump mode keep the static mkPill rect (m.prev is
          // row-local). m.prev is the previous word's own metrics object (same
          // reference populated earlier in the position pass), so
          // m.prev.textH/.cyc are already the previous word's scaled values —
          // no separate capture needed.
          tl.fromTo(m.pill,
            { left: (m.prev.x - m.hlPadX + m.hlOffX) + 'px', width: (m.prev.width + m.hlPadX*2) + 'px',
              top: (m.prev.cyc + m.oy - m.prev.textH/2 - m.hlPadY + m.hlOffY) + 'px',
              height: (m.prev.textH + m.hlPadY*2) + 'px' },
            { left: (m.x + m.ox - m.hlPadX + m.hlOffX) + 'px', width: (m.width + m.hlPadX*2) + 'px',
              top: (m.cyc + m.oy - m.textH/2 - m.hlPadY + m.hlOffY) + 'px',
              height: (m.textH + m.hlPadY*2) + 'px',
              duration: Math.max((m.e - m.s) / 2.5, 0.001), ease: 'power1.out', overwrite: 'auto' }, m.s);
        }
        tl.set(w, { color: hlText }, m.s);
        tl.set(m.pill, { opacity: 0 }, m.e);
        tl.set(w, { color: wBase }, m.e);
      } else if(m.mode === 'underline'){
        tl.set(w, { color: wActive }, m.s);
        tl.set(m.underline, { opacity: 1 }, m.s);
        tl.set(w, { color: wBase }, m.e);
        tl.set(m.underline, { opacity: 0 }, m.e);
      } else if(m.mode === 'bounce'){
        // Amplitude uses BASE textH even for scaled words (Pillow: text_h * w_bounce).
        var BO = textH * ((o.bounce_strength != null ? o.bounce_strength : CFG.bounceStrength) || 0.18);
        var half = Math.max((m.e - m.s) / 2, 0.001);
        tl.set(w, { color: wActive }, m.s);
        tl.to(w, { y: -BO, duration: half, ease: 'sine.out', overwrite: 'auto' }, m.s);
        tl.to(w, { y: 0, duration: half, ease: 'sine.in', overwrite: 'auto' }, m.s + half);
        tl.set(w, { color: wBase }, m.e);
      } else if(m.mode === 'scale'){
        // Scale about the word's OWN centre (Canvas scales about the word centre).
        var sf = (o.scale_factor != null ? o.scale_factor : CFG.scaleFactor);
        tl.set(w, { color: wActive, scale: sf, transformOrigin: '50% 50%' }, m.s);
        tl.set(w, { color: wBase, scale: 1, transformOrigin: '50% 50%' }, m.e);
      } else if(m.mode === 'karaoke'){
        // Base word stays in text color until spoken, then active (past). The
        // fill clone wipes left→right over the word's duration.
        tl.fromTo(m.kfill, { width: 0 }, { width: m.width, duration: Math.max(m.e - m.s, 0.001), ease: 'none', overwrite: 'auto' }, m.s);
        tl.set(w, { color: wActive }, m.e);
      } else if(m.mode === 'reveal'){
        w.style.opacity = '0';
        tl.set(w, { opacity: 1, color: wActive }, m.s);
        tl.set(w, { color: wBase }, m.e);
      } else if(m.mode === 'progressive'){
        // Every word is visible from the first frame; a word flips to the
        // active colour at its START and keeps it until the group ends, so
        // there is deliberately no event at m.e (Pillow: current_time >= start).
        // A gradient-filled span paints through `background-clip: text` with a
        // transparent text fill, which would hide the `color` change — so the
        // flip also makes the fill opaque, the flat colour Pillow's
        // `_word_target` gives a word that is no longer base-coloured.
        var spoken = { color: wActive };
        if(gradEligible(m)) spoken.webkitTextFillColor = wActive;
        tl.set(w, spoken, m.s);
      } else if(m.mode === 'none'){
        // static: base color for the whole group lifetime, no timeline events.
      } else {
        tl.set(w, { color: wActive }, m.s);
        tl.set(w, { color: wBase }, m.e);
      }
    });

    // Hard kill at group end (Caption Exit Guarantee).
    var exitDur = (anim === 'none' || animDur <= 0) ? 0 : animDur;
    if(exitDur > 0){
      var exitAt = Math.max(g.s, g.e - exitDur);
      tl.to(sel, { opacity: 0, duration: exitDur, ease: 'power1.in', overwrite: 'auto' }, exitAt);  // quad — see the entry-ease note above
    }
    tl.set(sel, { opacity: 0, visibility: 'hidden' }, g.e);
  });
}
"""


# What actually gets embedded: shared helpers, then the RSVP core, then the RSVP
# renderer that consumes it, then the builder that dispatches to both. Any change
# to this concatenation changes the emitted runtime, so ``SCAFFOLD_VERSION``
# (hyperframes_project.py) must be bumped with it — the scaffold fingerprint does
# not hash this text, so without a bump a cached project serves a stale runtime.
#
# Dropping either RSVP term would keep every suite that reads the constants from
# *source* green and fail only inside headless Chromium (``__capRsvp is not
# defined``), so the splice is pinned by ``test_hyperframes_project.py``'s
# ``test_classic_captions_embed_the_rsvp_core`` and by ``test_rsvp_html_layout.py``,
# which runs THIS constant in node (so a missing term is a hard NameError there).
CAPTION_RUNTIME_JS = (
    GRADIENT_RUNTIME_JS + _CAPTION_RUNTIME_HELPERS_JS + RSVP_RUNTIME_JS + RSVP_BUILD_JS
    + _CAPTION_RUNTIME_BUILD_JS
)


def caption_block(config: VideoRenderConfig, groups: list[dict]) -> dict:
    """Everything ``_build_index_html`` needs to embed the classic caption layer.

    Returns ``{css, markup, payload_js, runtime_js, build_call}``."""
    return {
        "css": caption_css(config),
        "markup": caption_markup(groups),
        "payload_js": caption_payload_js(config, groups),
        "runtime_js": CAPTION_RUNTIME_JS,
        "build_call": caption_build_call(),
    }


__all__ = [
    "caption_cfg",
    "caption_markup",
    "caption_groups_json",
    "caption_css",
    "caption_payload_js",
    "caption_build_call",
    "caption_block",
    "CAPTION_RUNTIME_JS",
    "GRADIENT_RUNTIME_JS",
    # Re-exported from ``hyperframes_rsvp_runtime`` so importers of the caption
    # layer see the whole emitted runtime from one place.
    "RSVP_RUNTIME_JS",
    "RSVP_BUILD_JS",
]
