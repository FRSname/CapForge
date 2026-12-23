/**
 * The `POST /api/export` request body — built in one place because two panels
 * send it: the StudioPanel's Export card and the Publish footer's per-track
 * SRT/VTT buttons.
 *
 * Pure module: no React, no `window`, no I/O.
 */

import type { Segment } from '../types/app'
import { displayGroupsFor } from './tracks'
import type { CaptionTrack } from './tracks'

/**
 * A *translated* caption track, sent with an export so the exporter writes that
 * track's lines and names the file after its language.
 */
export interface ExportTrack {
  id: string
  lang: string
  /** The track's display groups (gaps closed) — one cue each. */
  segments: Segment[]
}

/**
 * What an export writes. Always sent: the backend's stored transcript does not
 * follow edits made here, so a request without it would export the unedited
 * text and timing (#23).
 */
export type ExportSource = { segments: Segment[] } | { track: ExportTrack }

/**
 * The live content of a caption track. The source track exports its segments,
 * not its groups: the exporters split segments into readable cues themselves.
 */
export function exportSourceFor(track: CaptionTrack): ExportSource {
  if (track.isSource) return { segments: track.segments }
  return { track: { id: track.id, lang: track.lang, segments: displayGroupsFor(track) } }
}

/** Backend rejects empty output_dir; only include the field when set. */
export function buildExportParams(
  formats: string[],
  outputDir: string,
  source: ExportSource
): Record<string, unknown> {
  return { formats, ...(outputDir ? { output_dir: outputDir } : {}), ...source }
}
