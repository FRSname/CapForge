import { describe, expect, test } from 'vitest'
import { buildExportParams, exportSourceFor } from './exportParams'
import { STUDIO_DEFAULTS } from '../components/studio/StudioPanel'
import type { CaptionTrack } from './tracks'
import type { Segment } from '../types/app'

const segment = (id: string, text: string, start: number, end: number): Segment => ({
  id,
  start,
  end,
  text,
  words: [{ word: text, start, end }],
})

const makeTrack = (over: Partial<CaptionTrack> = {}): CaptionTrack => ({
  id: 'src',
  label: 'Original',
  lang: 'en',
  isSource: true,
  segments: [segment('s1', 'edited', 0.2, 1)],
  groups: [segment('g1', 'grouped', 0.2, 1)],
  groupsEdited: false,
  segmentsEdited: true,
  settings: STUDIO_DEFAULTS,
  appliedPreset: null,
  ...over,
})

describe('exportSourceFor', () => {
  test('the source track exports its live segments, not its groups', () => {
    const track = makeTrack()
    expect(exportSourceFor(track)).toEqual({ segments: track.segments })
  })

  test('a translated track exports its display groups under its language', () => {
    const track = makeTrack({ id: 'tpl', lang: 'pl', isSource: false })
    const source = exportSourceFor(track)
    expect(source).toMatchObject({ track: { id: 'tpl', lang: 'pl' } })
    expect(source).not.toHaveProperty('segments')
    expect('track' in source && source.track.segments[0].text).toBe('grouped')
  })
})

describe('buildExportParams', () => {
  const segments = [segment('s1', 'edited', 0.2, 1)]

  test('carries the edited segments', () => {
    expect(buildExportParams(['srt_word'], '/out', { segments })).toEqual({
      formats: ['srt_word'],
      output_dir: '/out',
      segments,
    })
  })

  test('sends an empty transcript as an empty list', () => {
    expect(buildExportParams(['vtt'], '/out', { segments: [] })).toHaveProperty('segments', [])
  })

  test('leaves out an empty output folder', () => {
    expect(buildExportParams(['vtt'], '', { segments })).not.toHaveProperty('output_dir')
  })
})
