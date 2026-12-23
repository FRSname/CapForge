import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import type { Segment, TranscriptionResult as AppTranscriptionResult } from '../types/app'
import type { TranscriptionResult } from './api'
import { RESULT_PUSH_DEBOUNCE_MS, ResultSync } from './resultSync'
import type { ResultTransport } from './resultSync'

const AUDIO = '/videos/talk.mp4'

function wire(text: string, audioPath = AUDIO): TranscriptionResult {
  const words = text.split(' ').map((word, i) => ({ word, start: i, end: i + 1 }))
  return {
    segments: [{ id: 's1', start: 0, end: words.length, text, words }],
    language: 'en',
    duration: 10,
    audio_path: audioPath,
  }
}

const textOf = (result: { segments: Array<{ text: string }> } | null) =>
  result?.segments.map((s) => s.text).join(' | ')

/** The backend's rules (`stale_result_response`), pinned by test_result_revision.py. */
class FakeBackend implements ResultTransport {
  stored: TranscriptionResult | null
  count = 1
  pushes: string[] = []
  offline = false
  /** Lets a test act while a request is on the wire. */
  onPush: (() => void) | null = null

  constructor(stored: TranscriptionResult) {
    this.stored = stored
  }
  rev = () => `r${this.count}`
  sessionRev = () => 'r1'
  replace(result: TranscriptionResult) {
    this.stored = JSON.parse(JSON.stringify(result)) as TranscriptionResult
    this.count += 1
  }
  fetch = async () => ({ result: this.stored as TranscriptionResult, rev: this.rev() })
  push = async (result: TranscriptionResult, rev: string | null) => {
    if (this.offline) throw new Error('offline')
    const hook = this.onPush
    this.onPush = null
    hook?.()
    if (this.stored && rev !== this.rev()) return { stale: true, rev: this.rev() }
    this.replace(result)
    this.pushes.push(textOf(result) ?? '')
    return { stale: false, rev: this.rev() }
  }
}

/** The renderer: owns the segments and re-publishes them on every change. */
class FakeApp {
  screen: TranscriptionResult
  sessionId = 1
  editing = false
  held = false
  applied: string[] = []
  foreign = 0
  readonly sync: ResultSync

  constructor(
    readonly backend: FakeBackend,
    first: TranscriptionResult
  ) {
    this.screen = first
    this.sync = new ResultSync(backend)
    this.sync.bind({
      isEditing: () => this.editing,
      apply: (r) => this.render(r),
      onHeldChange: (held) => (this.held = held),
      onForeign: () => (this.foreign += 1),
    })
    this.sync.setActive(true)
    this.sync.update(this.sessionId, first)
  }

  /** Apply an agent edit the way the editor does: new objects, minted word ids. */
  private render(result: AppTranscriptionResult) {
    this.applied.push(textOf(result) ?? '')
    const segments = result.segments.map((s: Segment) => ({
      ...s,
      words: s.words.map((w, i) => ({ ...w, wid: `w${i}` })),
    }))
    this.screen = { ...this.screen, segments: segments as never }
    this.sync.update(this.sessionId, this.screen)
  }

  userEdit(text: string) {
    this.screen = wire(text)
    this.sync.update(this.sessionId, this.screen)
  }

  /** What `PUT /api/agent/result` does: store, then announce. */
  agentWrite(text: string, audioPath = AUDIO) {
    this.backend.replace(wire(text, audioPath))
    return this.sync.agentUpdated()
  }
}

const settle = () => vi.advanceTimersByTimeAsync(RESULT_PUSH_DEBOUNCE_MS * 2)

describe('ResultSync', () => {
  let backend: FakeBackend
  let app: FakeApp

  beforeEach(async () => {
    vi.useFakeTimers()
    backend = new FakeBackend(wire('hello wrold'))
    app = new FakeApp(backend, wire('hello wrold'))
    await settle()
    backend.pushes = []
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  test('a user edit reaches the stored transcript', async () => {
    app.userEdit('hello world')
    await settle()
    expect(textOf(backend.stored)).toBe('hello world')
  })

  test('a burst of edits costs one push, of the last one', async () => {
    app.userEdit('a')
    app.userEdit('a b')
    app.userEdit('a b c')
    await settle()
    expect(backend.pushes).toEqual(['a b c'])
  })

  test('deleting every segment is pushed too', async () => {
    app.screen = { ...app.screen, segments: [] }
    app.sync.update(app.sessionId, app.screen)
    await settle()
    expect(backend.stored?.segments).toEqual([])
  })

  test('new objects with the same content are not pushed', async () => {
    app.userEdit('hello wrold')
    await settle()
    expect(backend.pushes).toEqual([])
  })

  test('an applied agent edit is not pushed back', async () => {
    await app.agentWrite('hello agent')
    await settle()
    expect(app.applied).toEqual(['hello agent'])
    expect(backend.pushes).toEqual([])
  })

  test('undoing an applied agent edit is pushed', async () => {
    await app.agentWrite('hello agent')
    app.userEdit('hello wrold')
    await settle()
    expect(textOf(backend.stored)).toBe('hello wrold')
  })

  test('two agent edits in a row both apply', async () => {
    void app.agentWrite('one')
    await app.agentWrite('two')
    await settle()
    expect(textOf(app.screen)).toBe('two')
    expect(app.held).toBe(false)
  })

  test('a second agent edit applies even before the first has rendered', async () => {
    const applied: string[] = []
    app.sync.bind({
      isEditing: () => false,
      apply: (r) => applied.push(textOf(r) ?? ''),
      onHeldChange: (held) => (app.held = held),
      onForeign: () => undefined,
    })
    await app.agentWrite('one')
    await app.agentWrite('two')
    await settle()
    expect(applied).toEqual(['one', 'two'])
    expect(app.held).toBe(false)
    expect(backend.pushes).toEqual([])
  })

  describe('a push that loses the race to an agent write', () => {
    test('waiting on the debounce: neither edit is dropped', async () => {
      app.userEdit('user edit')
      // Stored, but the event has not been handled yet.
      backend.replace(wire('agent edit'))
      await settle()

      expect(textOf(backend.stored)).toBe('agent edit')
      expect(textOf(app.screen)).toBe('user edit')
      expect(app.held).toBe(true)
    })

    test('already on the wire: neither edit is dropped', async () => {
      backend.onPush = () => backend.replace(wire('agent edit'))
      app.userEdit('user edit')
      await settle()

      expect(textOf(backend.stored)).toBe('agent edit')
      expect(textOf(app.screen)).toBe('user edit')
      expect(app.held).toBe(true)
    })

    test('the event arriving first holds instead of overwriting the user', async () => {
      app.userEdit('user edit')
      await app.agentWrite('agent edit')
      await settle()
      expect(app.applied).toEqual([])
      expect(app.held).toBe(true)
      expect(textOf(backend.stored)).toBe('agent edit')
    })
  })

  describe('an agent edit held while the user is typing', () => {
    beforeEach(async () => {
      app.editing = true
      await app.agentWrite('agent edit')
    })

    test('stays stored when the user commits what they typed', async () => {
      expect(app.held).toBe(true)
      app.userEdit('user typed')
      app.editing = false
      await settle()
      expect(textOf(backend.stored)).toBe('agent edit')
      expect(backend.pushes).toEqual([])
    })

    test('Apply takes the agent version and does not echo it', async () => {
      app.userEdit('user typed')
      app.sync.applyHeld()
      await settle()
      expect(textOf(app.screen)).toBe('agent edit')
      expect(app.held).toBe(false)
      expect(backend.pushes).toEqual([])
    })

    test('Keep mine sends the user version', async () => {
      app.userEdit('user typed')
      app.sync.dismissHeld()
      await settle()
      expect(textOf(backend.stored)).toBe('user typed')
      expect(app.held).toBe(false)
    })

    test('Keep mine restores the stored transcript even with nothing typed', async () => {
      app.sync.dismissHeld()
      await settle()
      expect(textOf(backend.stored)).toBe('hello wrold')
    })

    test('a newer agent edit replaces the held one', async () => {
      app.editing = false
      await app.agentWrite('newer agent edit')
      expect(app.held).toBe(true)
      app.sync.applyHeld()
      await settle()
      expect(textOf(app.screen)).toBe('newer agent edit')
    })

    test('a backend restart keeps both sides', async () => {
      backend.stored = null
      backend.count = 50
      await app.sync.resync()
      expect(textOf(backend.stored)).toBe('hello wrold')
      expect(app.held).toBe(true)
      app.sync.applyHeld()
      app.userEdit('agent edit, then mine')
      await settle()
      expect(textOf(backend.stored)).toBe('agent edit, then mine')
    })
  })

  describe('reconnecting', () => {
    test('a restarted backend gets the transcript back', async () => {
      backend.stored = null
      backend.count = 50
      await app.sync.resync()
      expect(textOf(backend.stored)).toBe('hello wrold')
    })

    test('an agent edit made while the socket was down is taken in', async () => {
      backend.replace(wire('agent edit'))
      await app.sync.resync()
      expect(textOf(app.screen)).toBe('agent edit')
      expect(textOf(backend.stored)).toBe('agent edit')
    })

    test('an edit that failed to send goes out on reconnect', async () => {
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
      backend.offline = true
      app.userEdit('offline edit')
      await settle()
      expect(warn).toHaveBeenCalled()
      backend.offline = false
      await app.sync.resync()
      expect(textOf(backend.stored)).toBe('offline edit')
    })
  })

  describe('sessions', () => {
    test("a closed session's last edit never lands on the next transcript", async () => {
      app.userEdit('old video edit')
      app.sync.close()
      backend.replace(wire('restored', '/videos/other.mp4'))
      // A late render of the old session, before the new one is installed.
      app.sync.update(app.sessionId, wire('old video edit'))
      await settle()
      expect(textOf(backend.stored)).toBe('restored')
    })

    test('the next session syncs again', async () => {
      app.sync.close()
      backend.sessionRev = backend.rev
      app.sessionId = 2
      app.userEdit('second video')
      app.userEdit('second video edited')
      await settle()
      expect(textOf(backend.stored)).toBe('second video edited')
    })

    test("another file's transcript is neither applied nor overwritten", async () => {
      await app.agentWrite('someone else', '/videos/other.mp4')
      app.userEdit('my edit')
      await settle()
      expect(app.applied).toEqual([])
      expect(app.foreign).toBe(1)
      expect(textOf(backend.stored)).toBe('someone else')
    })

    test('off the results screen an agent edit waits for the editor', async () => {
      app.sync.setActive(false)
      await app.agentWrite('agent edit')
      expect(app.applied).toEqual([])
      app.sync.setActive(true)
      await settle()
      expect(app.applied).toEqual(['agent edit'])
    })
  })
})
