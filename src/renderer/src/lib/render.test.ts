import { describe, expect, test } from 'vitest'
import { buildRenderBody, dirname } from './render'
import { STUDIO_DEFAULTS, type StudioSettings } from '../components/studio/StudioPanel'
import type { Segment } from '../types/app'

/**
 * Golden object for buildRenderBody(STUDIO_DEFAULTS, …).
 *
 * This is the camelCase → snake_case bridge contract with the Python backend
 * (VideoRenderConfig in backend/models/schemas.py). If a field is added,
 * renamed, or its unit conversion changes, this test MUST fail — update it
 * together with the backend model, never casually.
 */
const GOLDEN_DEFAULT_CONFIG = {
  font_family: '',
  custom_font_path: null,
  font_size: 150,
  bold: false,
  tracking: 0,
  word_spacing: 0,

  stroke_width: 0,
  stroke_color: '#000000',

  text_color: '#FFFFFF',
  active_word_color: '#F5C842',

  bg_color: '#D4952A',
  bg_opacity: 0,
  bg_padding_h: 8,
  bg_padding_v: 8,
  bg_corner_radius: 16,
  bg_width_extra: 0,
  bg_height_extra: 0,

  text_offset_x: 0,
  text_offset_y: 0,
  text_align_h: 'center',
  text_align_v: 'middle',

  words_per_group: 3,
  gap_close_threshold: 0.25,
  last_group_hold: 1.0,
  caption_style: 'classic',
  lines: 1,
  max_width: 0.9,
  line_height: 1.2,

  position_x: 0.5,
  position_y: 0.82,

  resolution_w: 1920,
  resolution_h: 1080,
  fps: 30,

  output_format: 'webm',
  render_mode: 'overlay',
  video_bitrate: '8M',

  animation: 'fade',
  animation_duration: 0.12,
  word_transition: 'highlight',
  crossfade_duration: 0.06,

  reading_mode: 'wrap',
  rsvp_pivot_x: 0.35,
  rsvp_focus_color: '#E4851F',
  rsvp_context_opacity: 0.75,
  rsvp_slide_duration: 0.06,
  rsvp_edge_fade: 0.12,
  rsvp_reticle: true,

  highlight_radius: 16,
  highlight_padding_x: 17,
  highlight_padding_y: 17,
  highlight_opacity: 0.85,
  highlight_animation: 'jump',
  highlight_text_color: '#FFFFFF',
  highlight_offset_x: 0,
  highlight_offset_y: 0,
  underline_thickness: 4,
  underline_color: '',
  underline_offset_y: 2,
  underline_width: 0,
  bounce_strength: 0.18,
  scale_factor: 1.25,

  shadow_enabled: false,
  shadow_color: '#000000',
  shadow_opacity: 0.8,
  shadow_blur: 8,
  shadow_offset_x: 3,
  shadow_offset_y: 3,
}

const group = (text: string, start: number, end: number): Segment => ({
  id: `${text}:${start}`,
  start,
  end,
  text,
  words: text.split(' ').map((w, i) => ({ word: w, start: start + i, end: start + i + 1 })),
})

describe('buildRenderBody — golden config', () => {
  test('STUDIO_DEFAULTS maps to the exact snake_case backend config', () => {
    const body = buildRenderBody(STUDIO_DEFAULTS, [], false)
    // toEqual on the full object: a missing, extra, or renamed key fails loudly.
    expect(body.config).toEqual(GOLDEN_DEFAULT_CONFIG)
  })

  test('emits no extra top-level keys without output dir or edited groups', () => {
    const body = buildRenderBody(STUDIO_DEFAULTS, [], false)
    expect(Object.keys(body)).toEqual(['config'])
  })
})

describe('buildRenderBody — unit conversions', () => {
  test('percent-based settings are converted to fractions', () => {
    const body = buildRenderBody(
      { ...STUDIO_DEFAULTS, bgOpacity: 85, maxWidth: 70, posX: 25, posY: 90, animDuration: 50 },
      [],
      false
    )
    expect(body.config.bg_opacity).toBe(0.85)
    expect(body.config.max_width).toBe(0.7)
    expect(body.config.position_x).toBe(0.25)
    expect(body.config.position_y).toBe(0.9)
    expect(body.config.animation_duration).toBe(0.5)
  })

  test('the caption timing dials cross the bridge in plain seconds', () => {
    // Both are seconds on BOTH sides of the bridge — a pct() here would send
    // 0.004s and 0.02s, and the fraction heuristic in settingsSanitize would
    // have already destroyed the 2 before it ever got here.
    const body = buildRenderBody(
      { ...STUDIO_DEFAULTS, gapCloseThreshold: 0.4, lastGroupHold: 2 },
      [],
      false
    )
    expect(body.config.gap_close_threshold).toBe(0.4)
    expect(body.config.last_group_hold).toBe(2)
  })

  test('the RSVP band percentages become fractions', () => {
    const body = buildRenderBody(
      { ...STUDIO_DEFAULTS, readingMode: 'rsvp', rsvpPivotX: 35, rsvpEdgeFade: 12 },
      [],
      false
    )
    expect(body.config.reading_mode).toBe('rsvp')
    expect(body.config.rsvp_pivot_x).toBe(0.35)
    expect(body.config.rsvp_edge_fade).toBe(0.12)
  })

  test('rsvpSlideDuration crosses the bridge in plain seconds', () => {
    // The test that catches a wrong `fraction: true`/pct(): a 1s slide must
    // arrive as 1, not 0.01.
    const fast = buildRenderBody({ ...STUDIO_DEFAULTS, rsvpSlideDuration: 0.06 }, [], false)
    expect(fast.config.rsvp_slide_duration).toBe(0.06)

    const slow = buildRenderBody({ ...STUDIO_DEFAULTS, rsvpSlideDuration: 1 }, [], false)
    expect(slow.config.rsvp_slide_duration).toBe(1)
  })

  test('rsvpContextOpacity is already a fraction and is never rescaled', () => {
    const body = buildRenderBody({ ...STUDIO_DEFAULTS, rsvpContextOpacity: 0.4 }, [], false)
    expect(body.config.rsvp_context_opacity).toBe(0.4)
  })

  test('a zero on either timing dial survives as 0, not the default', () => {
    const body = buildRenderBody(
      { ...STUDIO_DEFAULTS, gapCloseThreshold: 0, lastGroupHold: 0 },
      [],
      false
    )
    expect(body.config.gap_close_threshold).toBe(0)
    expect(body.config.last_group_hold).toBe(0)
  })

  test('empty fontPath becomes null, non-empty passes through', () => {
    expect(buildRenderBody(STUDIO_DEFAULTS, [], false).config.custom_font_path).toBeNull()
    const withFont = buildRenderBody({ ...STUDIO_DEFAULTS, fontPath: '/f/Inter.ttf' }, [], false)
    expect(withFont.config.custom_font_path).toBe('/f/Inter.ttf')
  })
})

describe('buildRenderBody — overrides', () => {
  test('baked quick-render defaults the format to mp4', () => {
    const body = buildRenderBody(STUDIO_DEFAULTS, [], false, { renderMode: 'baked' })
    expect(body.config.render_mode).toBe('baked')
    expect(body.config.output_format).toBe('mp4')
  })

  test('explicit format override beats the baked-mp4 default', () => {
    const body = buildRenderBody(STUDIO_DEFAULTS, [], false, {
      renderMode: 'baked',
      format: 'mov',
    })
    expect(body.config.output_format).toBe('mov')
  })

  test('resolution/fps/bitrate overrides replace settings values', () => {
    const body = buildRenderBody(STUDIO_DEFAULTS, [], false, {
      resolution: [1080, 1920],
      fps: 60,
      bitrate: '40M',
    })
    expect(body.config.resolution_w).toBe(1080)
    expect(body.config.resolution_h).toBe(1920)
    expect(body.config.fps).toBe(60)
    expect(body.config.video_bitrate).toBe('40M')
  })
})

describe('buildRenderBody — custom groups', () => {
  const groups = [group('hello world', 0, 2), group('again', 5, 6)]

  test('omits custom_groups unless the user actually edited groups', () => {
    expect(buildRenderBody(STUDIO_DEFAULTS, groups, false).custom_groups).toBeUndefined()
    expect(buildRenderBody(STUDIO_DEFAULTS, [], true).custom_groups).toBeUndefined()
  })

  test('sends edited groups with timing and per-word overrides verbatim', () => {
    const styled: Segment[] = [
      {
        ...groups[0],
        words: groups[0].words.map((w, i) =>
          i === 0 ? { ...w, overrides: { text_color: '#FF0000' } } : w
        ),
      },
    ]
    const body = buildRenderBody(STUDIO_DEFAULTS, styled, true)
    expect(body.custom_groups).toHaveLength(1)
    expect(body.custom_groups![0]).toMatchObject({ text: 'hello world', start: 0, end: 2 })
    expect(body.custom_groups![0].words[0]).toMatchObject({
      word: 'hello',
      overrides: { text_color: '#FF0000' },
    })
  })

  test('words_per_group still ships with edited groups — row splitting reads it', () => {
    const settings: StudioSettings = { ...STUDIO_DEFAULTS, wordsPerGroup: 7, lines: 2 }

    const body = buildRenderBody(settings, groups, true)

    expect(body.custom_groups).toBeDefined()
    expect(body.config).toMatchObject({ words_per_group: 7, lines: 2 })
  })

  test('strips the renderer-only word id from the payload', () => {
    const idd: Segment[] = [
      { ...groups[0], words: groups[0].words.map((w, i) => ({ ...w, wid: `w${i}` })) },
    ]
    const body = buildRenderBody(STUDIO_DEFAULTS, idd, true)
    expect(body.custom_groups![0].words.every((w) => !('wid' in w))).toBe(true)
    expect(body.custom_groups![0].words[0]).toMatchObject({ word: 'hello' })
  })

  test('never leaks the frontend-only endEdited flag to the backend', () => {
    // `endEdited` is a renderer-side exemption marker (types/app.ts) and
    // CustomGroup has no such field — the map picks fields explicitly, which is
    // what keeps it out. Pinned so a future `...g` spread fails here.
    const edited: Segment[] = [{ ...groups[0], endEdited: true }, groups[1]]
    const body = buildRenderBody(STUDIO_DEFAULTS, edited, true)
    for (const g of body.custom_groups!) {
      expect('endEdited' in g).toBe(false)
    }
  })

  test('sends groups when only a position override exists, even with groupsEdited=false', () => {
    const overridden: Segment[] = [
      { ...groups[0], positionOverride: { position_x: 0.5, position_y: 0.15 } },
      groups[1],
    ]
    const body = buildRenderBody(STUDIO_DEFAULTS, overridden, false)
    expect(body.custom_groups).toHaveLength(2)
    expect(body.custom_groups![0]).toMatchObject({ position_x: 0.5, position_y: 0.15 })
    // Sparse contract: untouched groups carry no position keys at all
    expect('position_x' in body.custom_groups![1]).toBe(false)
    expect('position_y' in body.custom_groups![1]).toBe(false)
  })

  test('partial override emits only the axis that was set', () => {
    const overridden: Segment[] = [{ ...groups[0], positionOverride: { position_y: 0.2 } }]
    const body = buildRenderBody(STUDIO_DEFAULTS, overridden, false)
    expect(body.custom_groups![0].position_y).toBe(0.2)
    expect('position_x' in body.custom_groups![0]).toBe(false)
  })

  test('edited groups without overrides never gain position keys', () => {
    const body = buildRenderBody(STUDIO_DEFAULTS, groups, true)
    for (const g of body.custom_groups!) {
      expect('position_x' in g).toBe(false)
      expect('position_y' in g).toBe(false)
    }
  })

  test('includes output_dir only when provided', () => {
    expect(buildRenderBody(STUDIO_DEFAULTS, [], false, {}, '/tmp/out').output_dir).toBe('/tmp/out')
    expect(buildRenderBody(STUDIO_DEFAULTS, [], false).output_dir).toBeUndefined()
  })
})

describe('buildRenderBody — caption tracks', () => {
  const groups = [group('hello world', 0, 2), group('again', 5, 6)]

  test('emits no output_name_suffix for the source track', () => {
    // Default and explicit-empty must both leave the body byte-identical to what
    // a single-track project has always sent.
    expect(Object.keys(buildRenderBody(STUDIO_DEFAULTS, [], false))).toEqual(['config'])
    expect(Object.keys(buildRenderBody(STUDIO_DEFAULTS, [], false, {}, undefined, ''))).toEqual([
      'config',
    ])
  })

  test('emits the suffix for a translated track, on the body not the config', () => {
    const body = buildRenderBody(STUDIO_DEFAULTS, [], false, {}, undefined, '.pl')
    expect(body.output_name_suffix).toBe('.pl')
    // A track is not a style — VideoRenderConfig must never learn about it.
    expect('output_name_suffix' in body.config).toBe(false)
  })

  test('each custom group carries its renderer-side id', () => {
    const body = buildRenderBody(STUDIO_DEFAULTS, groups, true)
    expect(body.custom_groups!.map((g) => g.id)).toEqual([groups[0].id, groups[1].id])
  })

  test('drops word-less groups — no renderer may see an untranslated placeholder', () => {
    const withPlaceholder: Segment[] = [
      groups[0],
      {
        id: 'blank',
        start: 2,
        end: 4,
        text: '',
        words: [],
        sourceWords: [{ wid: 'w1', text: 'x' }],
      },
      groups[1],
    ]
    const body = buildRenderBody(STUDIO_DEFAULTS, withPlaceholder, true)
    expect(body.custom_groups).toHaveLength(2)
    expect(body.custom_groups!.map((g) => g.id)).toEqual([groups[0].id, groups[1].id])
  })

  test('an all-placeholder edited track still sends custom_groups, as []', () => {
    // The dangerous fallback: with no `custom_groups` key the backend re-chunks
    // from the stored transcription (`groups_for_render`), so a translated track
    // whose groups were *all* filtered out as word-less would render the
    // **source** captions. An explicit empty list says "draw nothing" instead.
    const blanks: Segment[] = [{ id: 'blank', start: 0, end: 1, text: '', words: [] }]
    const body = buildRenderBody(STUDIO_DEFAULTS, blanks, true)
    expect('custom_groups' in body).toBe(true)
    expect(body.custom_groups).toEqual([])
  })

  test('the same placeholders with groupsEdited=false send no custom_groups key', () => {
    // An unedited source track must keep the cheap backend re-chunking path.
    const blanks: Segment[] = [{ id: 'blank', start: 0, end: 1, text: '', words: [] }]
    expect('custom_groups' in buildRenderBody(STUDIO_DEFAULTS, blanks, false)).toBe(false)
  })
})

describe('older project files (restore → render)', () => {
  // A project saved by an earlier build has no value for fields added since.
  // A plain missing field is harmless — JSON.stringify omits it and the backend
  // default applies. But `undefined / 100` is NaN, which serializes to null,
  // which Pydantic rejects on a non-Optional float → an opaque HTTP 422
  // ("Unprocessable Entity") the moment the user hits Render.
  const RECENTLY_ADDED: (keyof typeof STUDIO_DEFAULTS)[] = [
    'maxWidth',
    'bgOpacity',
    'posX',
    'posY',
    'animDuration',
    'captionStyle',
    'tracking',
    'resolution',
  ]

  const olderProjectSettings = () => {
    const settings: Record<string, unknown> = { ...STUDIO_DEFAULTS }
    for (const key of RECENTLY_ADDED) delete settings[key]
    return settings as unknown as typeof STUDIO_DEFAULTS
  }

  test('every numeric config value stays finite when fields are missing', () => {
    const { config } = buildRenderBody(olderProjectSettings(), [], false)

    for (const [key, value] of Object.entries(config)) {
      if (typeof value !== 'number') continue
      expect(Number.isFinite(value), `config.${key} must be finite, got ${value}`).toBe(true)
    }
  })

  test('no config value survives JSON round-trip as null', () => {
    // This is the exact failure the backend saw: NaN → JSON null → 422.
    const { config } = buildRenderBody(olderProjectSettings(), [], false)
    const roundTripped = JSON.parse(JSON.stringify(config)) as Record<string, unknown>

    const nulled = Object.entries(roundTripped)
      .filter(([key, value]) => value === null && config[key] !== null)
      .map(([key]) => key)

    expect(nulled).toEqual([])
  })

  test('a missing resolution falls back instead of throwing', () => {
    const settings = { ...STUDIO_DEFAULTS } as Record<string, unknown>
    delete settings.resolution

    // Destructuring `undefined` would throw before any request is sent.
    const { config } = buildRenderBody(settings as unknown as typeof STUDIO_DEFAULTS, [], false)

    expect(config.resolution_w).toBe(STUDIO_DEFAULTS.resolution[0])
    expect(config.resolution_h).toBe(STUDIO_DEFAULTS.resolution[1])
  })

  test('percentage fields fall back to the studio defaults, not zero', () => {
    const { config } = buildRenderBody(olderProjectSettings(), [], false)

    expect(config.max_width).toBe(STUDIO_DEFAULTS.maxWidth / 100)
    expect(config.position_x).toBe(STUDIO_DEFAULTS.posX / 100)
    expect(config.position_y).toBe(STUDIO_DEFAULTS.posY / 100)
    expect(config.animation_duration).toBe(STUDIO_DEFAULTS.animDuration / 100)
  })

  test('merging a partial project over defaults restores every key', () => {
    const merged = { ...STUDIO_DEFAULTS, ...olderProjectSettings() }

    expect(Object.keys(merged).sort()).toEqual(Object.keys(STUDIO_DEFAULTS).sort())
  })
})

describe('dirname', () => {
  test('strips the last path segment for POSIX and Windows separators', () => {
    expect(dirname('/a/b/c.mp4')).toBe('/a/b')
    expect(dirname('C:\\videos\\clip.mp4')).toBe('C:\\videos')
  })

  test('returns the input when there is no separator, empty for empty', () => {
    expect(dirname('clip.mp4')).toBe('clip.mp4')
    expect(dirname('')).toBe('')
  })
})
