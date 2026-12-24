# Changelog

▶ **[Watch the tutorial — how to use CapForge](https://www.youtube.com/watch?v=7xxLt5FEq1E)**

**Latest release — v3.1.2:** subtitle files carry your edits. **If you export SRT, VTT or ASS after correcting text or timing, update.** If you are on 2.6 or older, update for everything since.

## CapForge v3.1.2

Three fixes, two of them from your reports. Nothing to migrate; projects, presets and fonts carry over.

### Fixes

- **Subtitle files carry your edits** (#23). SRT, SRT (Word), VTT, ASS and HyperFrames transcript exports of the original language wrote the transcript as it was first made, so text you corrected and words you moved were missing from the file until the project was saved and reopened. They now write what is on screen, from the Export card and from the Publish footer. Rendered videos and translated tracks were not affected. Merging or splitting caption groups still does not change these files: they cut the transcript into readable subtitles by their own rules.
- **Short captions stay on one line** (#71). With *Lines* at 2 or more, every caption was divided evenly, so two or three words took two lines even when they fit on one. A caption with no more words than one line of a full caption now stays on one line when it fits the maximum width. Full captions are divided as before. **In existing projects with more than one line, short captions can therefore look different.** The preview, the rendered video and HyperFrames follow the same rule.
- **Claude works on the transcript you see** (#90). Claude read and exported the transcript without your edits, and a change it made could overwrite them. Your edits now reach it as you make them. If Claude changes the transcript while you are editing, CapForge asks: **Apply** takes Claude's version, and Undo brings yours back; **Keep mine** keeps yours. Restart Claude's `capforge` server after updating (`/mcp` in Claude Code, or restart Claude Desktop).

### Internal

- `POST /api/export` takes the live `segments`; an export reads the stored transcript but never replaces it.
- The stored transcript has a revision (`X-CapForge-Result-Rev`), and a write that names an older one in `If-Match` gets a 409. `lib/resultSync.ts` pushes the user's edits and holds an agent edit that would overwrite them.
- Row splitting is pinned across Pillow, Canvas and the HTML runtime by `backend/tests/fixtures/row_split_cases.json`. `SCAFFOLD_VERSION` 12 → 13, so cached HyperFrames scaffolds rebuild.

## CapForge v3.1.1

One fix on top of 3.1. **Update if Claude reports that it cannot connect to the `capforge` MCP server.** Nothing to migrate; projects, presets and fonts carry over.

### Fixes

- **Claude's MCP server starts again on a fresh install** (#86). First-run setup installed the newest `mcp` package with no upper limit. Version 2 of that package removed the module CapForge's MCP server is built on, so on any runtime set up after it came out the server exited at once and Claude showed `capforge` as unable to connect. Transcribing, editing and rendering were not affected. Setup now installs the 1.x line (`mcp>=1.2,<2`). An existing install is repaired by itself: on the first launch after updating, CapForge sees the newer package and puts 1.x back in the background, which needs an internet connection and takes a few seconds. Then reconnect the server in Claude (`/mcp` in Claude Code, or restart Claude Desktop). Nothing else is downloaded again.

### Internal

- `electron/mcp-version.js` holds the one spelling of the pin and the repair, with a `node --test` suite. The repair runs before every backend start and is never waited on, because the backend does not use the package; a failed or offline attempt is logged and retried on the next launch.

## CapForge v3.1.0

One new word style, faster burned-in renders and three fixes from your reports. Nothing to migrate; projects, presets and fonts carry over.

### New Features

**Progressive Color word style** (#76)
The whole caption is visible from the first frame in the text colour. Each word switches to the active colour the moment it is said and stays that way until the caption ends. Pick it under Animation → Word style, where two swatches, *Unspoken* and *Spoken*, set the two colours; it also works as a per-word override. The preview, the rendered video and HyperFrames draw it the same way.

**MP4 quality for quick renders** (#79)
The two quick render buttons always encoded at 40 Mbps, which made large files. An **MP4 quality** list under them offers 8, 15, 25 or 40 Mbps and remembers your choice. The default is still 40 Mbps. It applies to MP4 only; the transparent MOV overlay is ProRes 4444 and has no bitrate setting.

### Improvements

- **Faster burned-in renders** (#83). The baked MP4 render composited frames one at a time on a single core. Compositing now runs on every core while the decoder reads ahead. A 20-second 1080×1920, 60 fps test clip went from 10.5 s to 7.8 s, and the output is identical frame for frame.
- **Where the render was saved** (#79). After a render, the Export card shows the folder as text ("Saved in …") with a button to copy the full file path, instead of only a tooltip on the Reveal link.

### Fixes

- **A blank timeline when the waveform cannot be decoded** (#80). The waveform decodes the audio on its own, apart from playback. When that failed, for example on a video with no audio track, the caption timeline waited on it forever and showed nothing, with no error. CapForge now retries the decode a second way that needs no audio device. If that also fails, only the waveform is missing: the timeline and playback work, and a message says why.
- **First-run setup and transcription on macOS with a broken font record** (#77). Matplotlib 3.11.2 and older crash at import when macOS reports a font without the fields it expects, and WhisperX imports Matplotlib. CapForge now patches that one line in its own Python runtime after setup and before every backend start, so an existing install is repaired without downloading anything again.
- **The "setup failed" dialog says what failed** (#77). It advised checking the internet connection for every error. It now does that only for a connection error, and otherwise points to the log and the issue tracker.

### Internal

- `electron/matplotlib-fonts.js` (the font guard) and `electron/setup-failure.js` (the dialog advice) have `node --test` suites; `lib/waveformFallback.ts` and `lib/quickRender.ts` hold the pure parts of the two renderer fixes.
- `SCAFFOLD_VERSION` 11 → 12, so cached HyperFrames scaffolds rebuild with the Progressive Color runtime branch.
- `backend/tests/test_baked_composite.py` pins the parallel composite against the serial one.

## CapForge v3.0.1

Two fixes on top of 3.0. **Update if you render with a display font**: fonts were losing their OpenType alternates and ligatures in the exported video. Nothing to migrate; projects, presets and fonts carry over. If you are on 2.6 or older, update for everything in 3.0 below as well.

### Fixes

- **Fonts render as the preview shows them** (#73). The exported video and the captions-only overlay loaded fonts without OpenType shaping, so the contextual alternates, ligatures and kerning pairs a font defines (Pricedown's extended letters, any ligature font) were dropped while the preview kept them. The render engine now shapes text through HarfBuzz, as the preview does. On the first launch after updating, CapForge places a small text-shaping library (FriBiDi 1.0.16, LGPL; `FRIBIDI-COPYING` ships beside it) next to its Python runtime; nothing to do on your side. The backend log's `Text shaping:` line reads `RAQM` when it is on.
- **Claude's caption-track tools on long videos** (#72). `get_ui_state` sent the whole active track with word timings (700k characters on a long video) and `create_track` inlined every caption. Captions are now opt-in and text-only in `get_ui_state`; `create_track` and `get_track` page with `max_groups` and `offset` / `limit`; `set_track_text` returns the caption count. A *Words per group* change on a translated tab re-cuts its captions and re-mints their ids, which nothing flagged, so an agent kept writing to ids that no longer existed: that batch is now refused with a "re-read with `get_track`" hint instead of fifty errors, and the tool docs say when ids expire.
- **The capforge-translate skill, reworked from a live run.** It reads the record before offering the metadata half, asks both blocking questions in one round trip, decides caption size before translating, never caches ids across batches, keeps a scratch map for long videos and names a run-on source caption rather than compressing it. `capforge-style` learned the new `include_groups` flag. Settings → Claude & Skills flags the bundled change against your copy and never overwrites your edits.

### Internal

- `.github/workflows/build-fribidi.yml` builds the shaping library for macOS arm64 and Windows x64 from the checksum-verified FriBiDi source; the bundled copies live beside ffmpeg in `resources/bin-*` and `electron/text-shaping.js` places them before each backend start. The CI backend job installs FriBiDi so the golden frames run on the engine the app ships with, and `backend/tests/test_text_shaping.py` pins it.
- README rewritten for 3.0.

## CapForge v3.0.0

**If you are on 2.6 or older, update.** This is the biggest release yet: a library for your videos, a Publish workspace, captions in other languages, Claude workflows, a refreshed look, and more than two dozen fixes to things you use every day. Projects, presets and fonts carry over; your last project is imported into the library on first launch.

### New Features

**A library for your videos**
CapForge opens on your videos. Every session saves itself into its record, and each card shows a poster and a status from imported to published. Records live under `~/.capforge/library/`, readable by Claude with no window open.

**Folders, views, search and selection**
Nested folders with a sidebar and a path bar, drag to move, grid or list, sort, search by title or file name, multi-select with Move / Remove / Delete, rename in place. **Add to library…** (⌘O) takes files, folders and `.capforge` projects in one go.

**Folder import, relink and a watch folder**
Drop a folder and every video becomes a record. Media that moved is relinked by importing its new location, or with **Locate…** on the card. A watch folder in Settings → General imports new files on its own.

**The Publish workspace**
Beside Captions: title options, a description with chapters, tags, speakers, a summary and the publish state, checked against YouTube's limits as you type. A field Claude wrote says so and can be reverted. Copy the whole upload package, a plain transcript, or SRT/VTT per language.

**Channels, and a post per channel**
Settings → Channels holds your YouTube, TikTok, Instagram, LinkedIn and X channels. Each gets a tab in Publish, metered to that platform's limits, and **Start from…** adapts another tab's text. Imports ask once which channels a video is for.

**Shorts, thumbnails and translated metadata**
A Shorts card with timed clip suggestions. A Thumbnail card that grabs frames at the playhead or takes your own image and sets the cover the library shows. A Localized card with a title, description and chapter titles per language.

**Folder settings**
A folder can override the footer, links and hashtags for every video in it and fill template slots, so an event's footers regenerate in one pass.

**Caption tracks for other languages**
A tab per language above the editor. Translations are written a sentence at a time onto the original timing, flagged when the source changes, with a one-click re-flow. Exports are named after the language (`clip.pl.mp4`, `clip.pl.srt`).

**Claude works the library**
61 MCP tools, up from 34: list and search videos, read transcripts, write descriptions and chapters, translate tracks, grab frames, manage channels and folders. Four slash commands: `/breakdown`, `/describe`, `/chapters`, `/batch_publish`.

**Seven bundled skills**
capforge-init, publish, cleanup, translate, style, clips and preflight. View, edit and install them from Settings → Claude & Skills; your edits are never overwritten by an update.

**A guided start, and What's new**
Coach-mark tours walk you through the library and the editor on the real screens. After an update a What's new card lists the highlights. Both reopen from Settings → General → About.

**A copy button on every Publish field**
Fill an upload form one field at a time; the footer still copies the whole package.

**Settings dialog**
A centred dialog with a category rail and search, opened with ⌘,. The theme is Light / Dark / System.

**A refreshed look**
One amber accent, AA contrast on every label, one type scale, styled sliders, the app's own confirm dialog instead of the OS box, and a resizable right-hand column that remembers its width.

**Press-and-hold scrubbing**
Hold the mouse on the playhead, the ruler or the waveform and the player follows.

**A faster start**
The window opens before the backend, the model warms while you set up a drop and stays resident between jobs. "Free model memory after each job" in Settings → Transcription gives it back.

### Fixes

- `.ass` exports are split into readable cues like `.srt`, keeping the karaoke highlight.
- Word timings no longer move after a text edit or a timeline word drag.
- The library came up empty after a fresh launch.
- New opens the transcribe screen instead of the library.
- Windows: file swaps and reads that hit a sharing violation are retried.
- Posters failed to grab on every record, and small sources are no longer upscaled.
- Library search matches file names and word prefixes.
- Panel widths are remembered, and the timeline redraws when the window is resized.
- Publish: chapter suggestions start at `00:00`, findings on chapter rows are drawn, drafts survive an agent write, and an unchanged save no longer bumps the revision.
- Smaller: undeclared theme tokens, ⌘, colliding with the playback keys, tour flicker on Windows, Settings staying open under a tour, the new-channel row overflowing Settings, a clipped date on cards, washed-out timeline chips.

### Upgrading

Your last project, the crash-recovery copy and existing HyperFrames workspaces are imported into the library once, without moving or deleting anything. The **Open** button is gone: a `.capforge` file comes in through **Add to library…** or a double-click. **Save** is now **Export project…**, because the library record is the save. Projects written by 3.0 still open in 2.x, which shows the original captions only.

<!-- Release rule: bumping `version` in package.json without adding a matching
     entry to `src/renderer/src/lib/releaseNotes.ts` and a `## CapForge v<version>`
     heading here fails `releaseNotes.test.ts` in the frontend CI job. That is
     intended: a release ships with its notes or it does not ship. -->

## CapForge v2.6.0

This release is mostly about new ways to read a caption. There's a Spritz-style speed-reading mode where the line slides under your eye instead of your eye moving across it, and short silences between captions no longer blank the screen. Colours can be gradients now, and the transcription model is finally something you pick rather than a silent 1.6 GB download.

### New Features

**RSVP speed-reading captions**
A new reading mode lays the caption out as a single unwrapped line that slides so the active word's focus letter stays pinned to a fixed column — the Spritz layout, where your eye holds still and the words move past it. Consecutive captions with no blank frame between them flow through as one continuous line rather than snapping back to the first word each time. The new Reading card sets the mode and everything about it: where the focus column sits, how long the slide takes, how much the surrounding words dim, the edge fade, the focus colour, and an optional reticle marking the pivot. It renders identically in the live preview, the classic export and the HyperFrames engine.

**Captions held across short gaps**
A brief silence between two captions used to blank the screen for a few frames, which reads as a flicker. Captions are now held across gaps shorter than a threshold you set — the "Gap close" dial in the Layout card, 0.25s by default — and the final caption is held past its last word by "Hold last", one second by default, so it doesn't vanish the instant speech stops. Either dial at 0 turns that half off. Both apply to the preview and the render alike, and an end you placed by hand, dragged on the timeline or typed in the Groups list, is left exactly where you put it. The manual button that stretches every group is now called "Close all gaps".

**Choose your transcription model**
CapForge always downloaded and ran Large Turbo, about 1.6 GB, which put the app out of reach of low-end machines entirely. The first-run wizard now shows every model with its download size and its trade-off — Tiny at 75 MB through Large Turbo — and installs only the one you pick; a dropdown in Settings changes it afterwards, and a model you haven't downloaded yet is fetched the first time you use it. Large Turbo is still pre-selected everywhere, because the smaller models are noticeably less accurate; what changed is that the 1.6 GB is now an informed choice with a one-click downgrade. Accepting the recommendation still leaves the app free to step down to a lighter model on a GPU with too little memory for turbo, exactly as before.

**Gradient caption colours**
Caption text and the background box can each take a linear gradient instead of a flat colour. The colour picker gained a gradient mode with sliders for the angle and for each stop's position, and stops can be added or removed; "Add stop" splits the widest gap. Gradients render identically in the live preview, the classic export and the HyperFrames engine. Words carrying a colour of their own — the active word, per-word overrides — stay flat.

**Favorite fonts**
Star a font to pin it to the top of the picker, in both the main font list and the per-word override popup.

### Fixes

**Subtitle exports are readable cues, not paragraphs**
An exported `.srt` or `.vtt` could hold a whole paragraph in a single cue, because each cue was a raw transcription chunk rather than a sentence. Exports are now split along the standard broadcast conventions — 42 characters a line, at most two lines, at most seven seconds — breaking at sentence boundaries first, then on length, then on duration, without being fooled by abbreviations, initials, decimals or a lowercase continuation. Cue times are copied from the existing word timings and never recomputed, so nothing drifts against the audio. The `.ass` exporter still emits one cue per chunk; splitting it means re-scoping its per-word karaoke tags, which is a separate job.

**Colour picker no longer clipped by the studio card**
The picker popover was drawn inside the studio card, which clips its contents in order to round its header — so the taller gradient editor lost its stop rows and its Add-stop button off the bottom edge, and the plain colour picker was being clipped too, just less visibly. The popover now floats above the card and flips above the swatch when there isn't room below.

**Restored projects render again**
A project saved by an older build could fail to render with an opaque "Unprocessable Entity" error: settings added to CapForge since that project was saved were missing, and turned into invalid numbers on the way to the renderer. Opening a project now fills in the current defaults for anything the file doesn't carry.

**Presets no longer reset your caption grouping**
Applying a preset wrote its own words-per-group value, which rebuilt every group from scratch and threw away hand-edited group ends along with them. Grouping is a per-project setting now, and presets leave it alone. Older presets and shared `.cfpreset` files still load; their grouping value is simply ignored.

**Private system fonts hidden from the picker**
macOS marks its internal faces with a leading dot in the family name — 73 of the 380 families on a stock install. They no longer clutter the font list. A project that already references one keeps rendering.

### Internal

**RSVP and gradients pinned across all three renderers**
Both features have a shared scalar core written out three times — Python, TypeScript and the embedded HTML runtime — pinned against one another by shared JSON fixtures, plus new golden frames and cross-renderer parity runs. The preview, the classic export and the HyperFrames engine can't drift apart on either feature without a test going red.

**The continuous RSVP line is fast enough to preview**
Flowing captions through group boundaries means measuring a much longer line every frame. The off-screen part is culled and each line's layout is cached, both pixel-neutral: 900 words a frame drops from 140ms to 9.7ms.

## CapForge v2.5.0

This release is mostly about trusting your edits. Correcting a word in the transcript, or rearranging caption groups by hand, used to quietly undo work elsewhere — that whole class of desync is gone. Plus per-word background boxes, and the agent tooling needed to run a batch end to end.

### New Features

**Per-word background boxes**
The Background card's box can now be scoped to a single word. The per-word style popup gained a "Word background" section with its own enable toggle: switch it on for a word and it gets its own box, while colour, radius, padding and opacity you don't touch keep inheriting the global Background settings. Boxes sit under the highlight pill and hug scaled words, and render identically in the live preview, the classic export and the HyperFrames engine.

**Agent batch control**
A connected Claude agent can now drive a full batch: load a video into the open app, clean up the transcript, apply one of *your* saved presets, and render the deliverable — new `load_video`, `list_presets` and classic `render` tools. Presets resolve against your own library first and built-ins second, and applying one waits for the app to confirm which preset actually landed, so a batch run can't render the next video with the previous one's style. The classic render tool has no approval gate, which is what makes unattended runs possible.

### Fixes

**Correcting a word no longer desyncs the rest of the caption**
Adding a word, or splitting one in two, used to shift the timing of every later word in the segment. Word timings are now reconciled by matching text rather than by position: words you didn't touch keep their exact original timing and their per-word styling, and only the run you edited is re-timed, inside its own span. An inserted word takes the silence between its neighbours when there is any, otherwise it borrows from the end of the word before it — at most one neighbour ever moves.

**Custom groups survive edits to the transcript**
Manually arranged caption groups — a word dragged into a non-adjacent group, a reordered group, a merge or a split — were thrown away the moment anything changed in the source transcript, most visibly as "Fill gaps resets my custom groups". Groups are now tracked by word identity instead of by position, so your arrangement survives, and a group you haven't touched keeps its exact start and end — which is what preserves a manual timeline drag and the baked "Fill gaps" end time.

**An agent setting shadow opacity could break every later render**
The style settings don't all share one scale — background opacity is a percentage, shadow and highlight opacity are fractions. An agent that set shadow opacity to 90 by analogy with the background left the project in a state the renderer refuses, and because the bad value was saved into the preset, re-applying it or nudging another control reproduced it. Out-of-range values are now repaired wherever style comes in from outside the app's own controls — agent commands, presets, and opened projects — and a value written on the wrong scale is read as the percentage it obviously was. Renders that fail validation anyway now say which field is wrong and what to do about it, instead of suggesting a refresh that can't help.

**Merging two words could drop a caption early**
After merging words, a group could keep timing bounds from before the edit and disappear before its own last word had finished. Manual timing is now only restored when the group's words are genuinely unchanged.

### Internal

**Per-word background pinned by parity tests**
The new word box is covered by a golden frame plus a five-scenario cross-renderer parity run — stacking under the highlight pill, inheritance from a non-default global background, scaled words, and second-row placement — each verified by deliberately breaking the implementation to confirm the test catches it.

**Source files readable in diffs again**
Two internal sentinel values were written as literal NUL bytes, which made git classify `wordTiming.ts` and `wordIds.ts` as binary and suppress their diffs and blame. Same runtime behaviour, now written as escape sequences.

## CapForge v2.4.0

### New Features

**Lithuanian transcription support**
WhisperX word-level alignment now works for Lithuanian, a language that previously produced broken timing. The alignment model revision is pinned so results stay reproducible across runs, and if alignment quality degrades for any language the app now shows a persistent notice in the results view rather than failing silently.

**Searchable system font picker**
The font picker — both the main caption font and per-word font overrides — now lists every font installed on your system, not just the fonts bundled with CapForge, and lets you search by name instead of scrolling a long list. System fonts don't embed into exported `.cfpreset` files, so exporting a preset that uses one now shows a warning.

**Timeline inline editing**
Right-click a word in the timeline's word lane to open the same text-correction and style popup available in the Text/Groups views, or right-click a group block to adjust its position — without leaving the timeline. Right-click was chosen over double-click because it opens in one gesture and doesn't race the existing click-to-select behavior.

**Caption-style visibility hints**
When a HyperFrames caption style other than Classic is selected — by you or a connected Claude agent — the app now shows a hint that the style only appears in the HyperFrames preview and render, not the live Canvas preview. In co-author mode, where the agent's own project decides what's rendered, a warning now appears if an installed caption style is never actually wired up, and the agent gained a new tool to install registry caption styles into a co-authored project.

### Fixes

**Per-word scale now matches the highlight pill**
Scaling an individual word's font size from the per-word style popup now scales the highlight-effect pill behind it to match, across the Canvas preview, the classic Pillow export, and the HyperFrames engine. Previously the pill stayed at the global size while the word itself scaled.

**Non-ASCII registry caption crash**
Scaffolding a HyperFrames registry caption style with an accented or non-Latin transcript, such as Czech, used to crash. Fixed.

**Per-word font picker closing before selection committed**
Picking a font from the per-word style popup's searchable dropdown sometimes did nothing, because the popup closed itself before the selection registered. Fixed.

### Internal

**Alignment tests no longer depend on live Hugging Face calls**
The Lithuanian alignment test suite was decoupled from live network calls to Hugging Face, so it stays fast and reliable in CI regardless of external service availability.

## CapForge v2.3.0

### New Features

**Effect packs**
Reusable effects are now HyperFrames-native effect packs — plain folders (HTML + usage notes + assets) that the connected agent imports into your project workspace and wires up by hand, following each pack's own rules. Effect packs replace the previous effect-template library and the on-screen effects timeline, which have been removed: agent-authored, engine-native effects are now the single effects path.

**Fill gaps, baked in**
"Fill gaps" is now a one-click button in the Groups view that stretches each caption group to the start of the next one as a real, undoable edit — no hidden toggle state. Group end times are also directly editable per group (click the end time in the Groups list), so you control exactly how long any caption stays on screen.

**Static captions**
A new word style, "None (static)", displays captions without any per-word animation — identical in the live preview, the classic renderer, and the HyperFrames engine.

**Highlight pill offset**
New Offset X/Y controls nudge the highlight pill independently of the text, for looks where the pill sits behind or beside the word rather than exactly on it.

### Fixes

**Correct colors in editing software**
All video exports except WebM (overlay MOV, overlay MP4, baked MP4) now force the color conversion to BT.709 limited range and tag the stream accordingly, so Premiere, Resolve and other NLEs stop guessing the color space. This fixes hue shifts on saturated colors and washed-out-looking imports.

**Transparent overlays composite correctly**
The ProRes 4444 overlay export now writes premultiplied alpha — the QuickTime convention — fixing semi-transparent caption backgrounds compositing incorrectly in NLEs. (If Premiere auto-detects the clip as "Straight Alpha", conform it to Premultiplied.)

**Theme consistency**
A sweep across the editor, studio panel and title bar fixes text colors that Tailwind could misparse and render incorrectly, including hover/focus states — both themes now behave consistently everywhere.

**New app icon**
The refreshed brand icon now appears everywhere: the macOS app (Dock, Finder, DMG), the Windows installer, and the in-app title bar.

### Internal

**Renderer formulas pinned by tests**
The renderer test suite more than doubled (126 → 274 tests). Caption geometry, timeline math and undo logic were extracted verbatim into pure, unit-tested modules (`overlayGeometry`, `timelineMath`, `undoStack`), so the preview↔export parity formulas are now pinned on the TypeScript side too.

**Size refactors, parity-verified**
The studio settings panel was split into per-section components, and ffmpeg encode/mux logic was extracted from the frame renderer into its own module — verified byte-identical against the golden-frame suite and the full 20-scenario caption-parity run.

**Reproducible release builds**
The real macOS `.icns` and Windows `.ico` app icons are now tracked in the repository (previously they lived only on the build machine), so release builds work from a fresh clone.

## CapForge v2.0.0 — Enhanced

The Enhanced release turns CapForge from a caption editor into an AI video director: a second GSAP/HTML render engine, an on-screen effects timeline, agent-authored caption looks, and a Claude agent that can place and style all of it in the running app. Everything is additive — the classic renderer and workflow are unchanged.

### New Features

**AI video director (HyperFrames render engine)**
A second render path now sits alongside the classic Pillow renderer, rendering captions and on-screen effects through the real HyperFrames engine (GSAP animation, HTML/CSS looks). On this path you can place five kinds of effects on a timeline — an animated **logo**, a **lower-third** name/title bar, a big **kinetic stat** (e.g. "2.4M"), a swept word **highlight**, and timed **b-roll** inserts — composited over the captions and the source video. The classic renderer ignores effects and still needs nothing extra.

**Agent-driven effects & live control**
A connected Claude agent can find where to place effects — a literal phrase, or semantic moments like spoken numbers (for a kinetic stat), calls to action, or speaker changes (for a lower-third) — and drop them in, with every placement mirrored live into the editor's effects timeline. The agent drives the same app you have open, so its edits, styles, and effects appear in the preview as it works.

**Native & agent-authored caption styles**
Beyond the default `classic` captions you can choose native HyperFrames caption styles (e.g. a karaoke pill) pulled live from the catalog and fitted to portrait, 4K, or square canvases. An agent can also invent a brand-new caption look from scratch in HTML/CSS/GSAP — validated against a strict contract (transparent overlay, paused timeline, entrance-only, deterministic) and rendered by the genuine engine.

**HyperFrames Studio & reusable effect templates**
"Open in HyperFrames Studio" launches a live browser preview of the composition for inspection and refinement before you commit to a render. Any effect can be saved as a reusable "look" template and dropped into other projects — for logo and b-roll effects the image is copied into the template store, so the look survives the original project being deleted.

**HyperFrames creative library for the agent**
The bundled MCP server now serves the genuine HyperFrames creative references — caption craft, motion principles, GSAP timing/easing, typography, palettes, and transitions — to the connected agent on demand, so agent-authored looks draw on real design vocabulary instead of guesswork.

**Works out of the box (bundled Node runtime)**
The HyperFrames features run on Node.js. CapForge now provisions an app-managed Node 22 runtime plus the HyperFrames CLI and render browser on first run, so render, single-frame preview, native caption styles, and Studio all work without installing anything. Provisioning is opt-in from the UI, resolves the right binaries per platform (including Windows via `node <cli.js>`), and the classic renderer needs none of it.

**Shareable presets**
A saved style preset can now be exported to a single `.cfpreset` file and imported — including on another machine. Custom (user-uploaded) fonts ride along *inside* the file as embedded data, so a shared preset renders with the right typeface on the recipient's machine; bundled CapForge fonts are referenced by name and re-resolved locally. Export from a preset's row in the **Presets ▾** dropdown (hover to reveal the ↑), and Import from the dropdown header. Imported files are validated as untrusted input (type/version checks, size cap, safe font writes).

### Internal

**Expanded agent toolset over the control bus**
The MCP control layer introduced in v1.9.0 gains the full effects, caption-style, custom-caption, HyperFrames-render, and creative-library tool families, all driving the running backend over token-guarded `/api/agent/*` endpoints with live `/ws/progress` broadcast. Because delivery rides the bundled server, already-connected users get the new tools with the next app build — no re-connect needed. Preset export/import is handled by a pure, isolated `electron/preset-io.js` format module.

**Tests**
New backend suites cover HyperFrames project/render/export/caption generation, the effect-template store, and literal + semantic moment detection; the MCP server adds creative-library tests (manifest↔file integrity, path-traversal rejection, no orphan topics); the frontend adds effects-persistence and Claude-connect helper tests.

## CapForge v1.9.0

### New Features

**AI control layer (Model Context Protocol)**
CapForge can now be driven by a local Claude agent. A bundled MCP server connects Claude Desktop or Claude Code to the running app, so you can ask the agent to clean up and restyle your captions and watch every change apply live in the editor and preview. Connect in one click from Settings → Claude AI integration — CapForge writes the client config and ships its own Python runtime, so there's no terminal setup.

**Live transcript cleanup**
The agent can fix transcription mistakes — misspellings, homophones (their/there), casing, brand-name consistency — and strip filler words (um, uh, er) while leaving every other word's timing intact so captions stay synced to the audio. Edits appear in the editor instantly; if you're mid-edit, the change is queued behind an "Apply" prompt instead of overwriting your work.

**Keyword emphasis & live styling**
Ask the agent to make important words bigger, recolor them, or give them a different animation (bounce, pop, highlight, scale). It can also change the global look — font, colors, position, animation — or apply a built-in preset by name. Everything updates the live preview and carries through to the final render.

**Visual design review**
The agent can render the subtitle frame at any timestamp — composited over the actual video — and look at the result to catch design problems like captions covering the speaker's face or poor contrast, then adjust and re-check. A layout check reports the caption's bounding box and flags platform safe-zone overlaps as guidance (you can still go over them intentionally).

### Internal

**MCP server + control bus**
A new `mcp_server/` package exposes the agent tools over stdio and talks to the backend over loopback with a per-session token (persisted across restarts, with a self-healing client). Adds token-guarded `/api/agent/*` endpoints, a renderer↔backend control channel for relaying style/emphasis commands, and single-frame QA rendering. Covered by new unit and integration tests for the transcript transforms, settings-command logic, client connect flow, and frame rendering.

## CapForge v1.5.0

### New Features

**Settings search & section reset**
The studio sidebar has a search box that filters the 40+ style settings by name or keyword, opening just the matching rows. Each settings card shows a brand-orange "n changed" badge when any of its values differ from defaults, with a one-click section reset that registers as a single undo step.

**Keyboard-shortcut overlay**
Pressing `?` opens an overlay listing every shortcut (playback, editing, groups, timeline) — the same source of truth that renders the reference list in Settings. The Text/Groups tabs gained Cmd/Ctrl+1/2 shortcuts and proper tab semantics with arrow-key switching.

**Sticky render actions**
The "Render Video" and "Subtitles Only" buttons moved to a pinned footer below the settings scroll, so the primary action is always reachable; render status now displays next to the buttons that triggered it.

**macOS window chrome**
On Mac the native title bar is hidden (`hiddenInset`) and the traffic lights sit inside the app's own 38px title bar, giving a single seamless chrome. Windows/Linux keep the native frame.

### Design & UX

**Design-system hardening**
Brand orange (#D4952A) is now a proper token (`--color-brand`) and every hardcoded UI-chrome color flows through the theme system, so light/dark stay consistent. A z-index scale replaced ad-hoc values across overlays. Shared Button/IconButton/SegmentedControl/Select primitives replaced duplicated inline markup.

**Self-hosted fonts**
Inter and JetBrains Mono ship as variable woff2 files and Instrument Serif as a static italic (~95 KB total) — UI typography no longer depends on the Google Fonts CDN and works fully offline. The Instrument Serif brand voice now appears in the title-bar wordmark, progress headline, and empty states.

**Motion system**
Screens fade-rise in on mount, settings cards animate open/closed, presets and word-style popovers scale in, toasts animate out, and buttons have designed hover/press states — all compositor-friendly (transform/opacity) and fully disabled under "Reduce motion".

**Accessibility**
Global focus-visible rings, `prefers-reduced-motion` support, focus-trapped modals with Escape-to-close, aria-live announcements for toasts and render progress, keyboard-reachable word chips in the active segment, and Escape no longer able to accidentally cancel an in-flight render.

**Safe-zone preview guides**
A new "Safe zones" control in the Layout card overlays TikTok, Reels, or Shorts UI margins on the video preview — dimmed bands plus a dashed caption-safe boundary — so you can see whether captions collide with platform chrome before rendering. Guides are preview-only and never appear in the rendered video. Resolution preset chips (9:16, 4:5, 16:9) were added to the custom render panel.

**ASS export with karaoke word timing**
A new .ASS export carries per-word `{\k}` karaoke timing and a default style into Premiere, Resolve, or ffmpeg/libass pipelines — word-level highlight timing without rendering a video.

### Performance

**2.4–5.5× faster subtitle rendering**
The video renderer now caches frames whose content is fully determined by a discrete state (active group + per-word highlight state) and only re-renders inside animation windows. On a 60 s 1080×1920 clip at 30 fps, frame generation dropped from 11.5 s to 4.8 s with fade animation and from 11.1 s to 2.0 s without group animation, with byte-identical output verified per frame.

### Bug Fixes

**Pop animation crashed every render**
Renders with the "pop" animation failed because Pillow's `Image.transform()` rejects the LANCZOS resampling filter. The pop branch now uses BICUBIC (the highest quality `transform()` supports).

**Title-bar wordmark unreadable**
The "Cap" half of the CapForge title-bar wordmark rendered with an inverted color (white in light mode, black in dark mode) because a Tailwind v4 arbitrary value was misparsed as a font size instead of a text color. The color now flows through an inline style and follows the theme.

**Status toasts unreadable in light mode**
Success and error toasts showed dark text on a dark background in light mode: the toast surface colors referenced theme tokens that were never defined, so they always fell back to the dark-mode values. Proper light/dark toast surface tokens were added and the status icons now use theme-aware colors.

### Internal

**Test & CI foundation**
The project now has 44 frontend unit tests (groups, presets, render-config bridge), 51 backend tests including golden-frame parity tests for the renderer and a byte-exact frame-dedup equivalence suite, ESLint, and a GitHub Actions workflow running typecheck, tests, and lint on every push.

## v1.4.0

### New Features

**Autosave & crash recovery**
The active editing session is now snapshotted to app data a couple of seconds after each change. If the app crashes or is closed without saving, the next launch offers to restore that session (Restore / Discard). A muted "Saved HH:MM" indicator in the title bar shows the last autosave time. Explicitly saving a project — or starting a new one — clears the snapshot, so a leftover snapshot at launch always means an unexpected close.

**Timeline caption editing**
Caption blocks can now be dragged directly on the canvas timeline to retime them, with edge snapping, an adaptive ruler that adjusts tick density to the zoom level, and hover tooltips showing exact timings.

**Synced waveform & timeline**
Zoom and horizontal scroll now stay in lockstep between the WaveSurfer waveform and the canvas timeline, and the zoom level is preserved when you edit a segment instead of resetting.

**Richer Text editor**
Click any segment to edit it in place, move between segments with the keyboard, split or merge segments, and search across all subtitles to jump to a line.

**Richer Groups editor**
Added keyboard navigation between groups, drag-to-reorder for whole groups, inline speaker-label editing, and a round of interaction polish.

**Keyboard shortcut hints**
The Settings panel now includes a reference section listing the app's keyboard shortcuts.

**Reworked editing layout**
The editor panel moved to the left side of the window and the undo/redo controls moved into the title bar.

### Changes

**Per-word styling consolidated to the Groups editor**
Per-word style overrides (color, size, font, animation, position) are now set in one place — right-click a word in Groups view. The duplicate styling entry point in the Text editor was removed so the two views can no longer apply conflicting overrides to the same word.

### Bug Fixes

**Group styling wiped by later text edits**
Per-word style overrides set in the Groups editor were lost whenever subtitle text was edited afterward, because the group sync rebuilt words from the source segments. Overrides are now carried through the sync and survive text edits and segment add/delete.

**Manual group timing reset on text edit**
Dragged group start/end times were being overwritten with word-level timestamps during the text-edit sync. Manual bounds are now preserved.

**Group display ignored text edits after a manual group edit**
Once groups had been manually merged or split, later text edits did not appear in the Groups view — a React Strict Mode double-invoke walked the word counter past the end of the pool. The counter now resets correctly on each pass.

**Text edits silently reverted during playback**
Editing a subtitle's text could be undone by a re-render fired on every playback tick, so the change was never saved. The editor now initializes its content once on entry instead of on every render.

## v1.3.0

### New Features

**Per-word playback highlighting**
The active word now highlights in real time as the audio plays, giving precise visual feedback on which word is being spoken.

**Timeline playhead follow**
The subtitle timeline auto-pans during playback to keep the playhead in view — no more manually scrolling to find where you are.

**Edit mode auto-focus**
Switching to edit mode now jumps the editor to the segment at the current playback position, so you always land on the right subtitle.

**Delete subtitle in edit mode**
A delete button is now available in the timing bar of each subtitle row while in edit mode, allowing you to remove a subtitle without switching views.

**Undo/redo buttons**
Visible ↩ / ↪ buttons have been added to the editor tab bar. Undo and redo were already available via Cmd+Z / Cmd+Shift+Z — the buttons make them discoverable and show when the history is empty.

**Undo covers timeline edge drags**
Dragging a subtitle block's start or end edge on the canvas timeline is now fully undoable. Previously, timeline drag was the only edit that could not be undone.

### Bug Fixes

**Playhead not moving during playback**
Fixed a stale closure where the timeline draw function was captured before the audio duration was known, causing the playhead to stay frozen at the start position during playback.

**Subtitle add/remove corrupting other subtitles' timing**
Fixed a word-index misalignment in the group sync logic. When a subtitle was added or deleted while groups had been manually edited (merge/split), the sync would walk through the word pool using stale word counts, causing adjacent subtitles to display the wrong timing. The fix detects segment count changes and rebuilds groups from scratch in those cases, leaving the incremental sync only for edits where the word pool is stable.
