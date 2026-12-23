/**
 * Keeps the backend's stored transcript equal to the one on screen, so an agent
 * reads and exports what the user sees, without either side erasing the other.
 *
 * The renderer owns the transcript. User edits are pushed on a short debounce;
 * an agent's write arrives as a `result_updated` event and is fetched. Every
 * push names the revision it was built on, and the backend refuses an older one,
 * so a push that loses the race to an agent write is turned into a fetch.
 *
 * **When an agent edit cannot simply be applied** (the user is typing, or has
 * edits the agent never saw) it is *held*: nothing is pushed until the user picks
 * a side, because a push would replace the agent's stored edit and applying
 * would replace the user's.
 *
 * **No loop:** an applied agent edit becomes the synced baseline, so the change
 * it makes to the segments compares equal and is not pushed back.
 *
 * Requests run one at a time. Framework-free: `hooks/useResultSync.ts` feeds it.
 */

import type { TranscriptionResult as AppTranscriptionResult } from '../types/app'
import type { TranscriptionResult, WordResult } from './api'
import { normalizeResult } from './api'

/** Same pace as the UI-state mirror (`hooks/useUiStateMirror.ts`). */
export const RESULT_PUSH_DEBOUNCE_MS = 300

export interface ResultTransport {
  /** The revision of the transcript this session was installed from. */
  sessionRev: () => string | null
  fetch: () => Promise<{ result: TranscriptionResult; rev: string | null }>
  /** `stale` means the backend holds a newer transcript and stored nothing. */
  push: (
    result: TranscriptionResult,
    rev: string | null
  ) => Promise<{ stale: boolean; rev: string | null }>
}

/** The app side of an agent edit (`components/AgentLiveSync.tsx`). */
export interface ResultSyncView {
  isEditing: () => boolean
  apply: (result: AppTranscriptionResult) => void
  /** An agent edit is waiting for the user's choice, or no longer is. */
  onHeldChange: (held: boolean) => void
  /** The stored transcript belongs to another file, so it was not applied. */
  onForeign: () => void
}

interface AgentEdit {
  result: TranscriptionResult
  rev: string | null
}

function wireWord(word: WordResult) {
  return {
    word: word.word,
    start: word.start,
    end: word.end,
    score: word.score ?? null,
    speaker: word.speaker ?? null,
  }
}

/** The transcript's stored content as one comparable string: no ids or styling. */
export function transcriptKey(result: TranscriptionResult): string {
  return JSON.stringify(
    result.segments.map((s) => ({
      start: s.start,
      end: s.end,
      text: s.text,
      speaker: s.speaker ?? null,
      words: (s.words ?? []).map(wireWord),
    }))
  )
}

export class ResultSync {
  private view: ResultSyncView | null = null
  private sessionId: number | null = null
  /** A session being replaced: late updates for it must not reopen it. */
  private closedSessionId: number | null = null
  private latest: TranscriptionResult | null = null
  private rev: string | null = null
  /** Content both sides are known to share. */
  private syncedKey = ''
  /** The session's first push always goes out: a restore may have failed to. */
  private pushDue = false
  /** Segments an agent edit is replacing; still `latest` until React renders. */
  private outgoing: TranscriptionResult['segments'] | null = null
  private held: AgentEdit | null = null
  private foreign = false
  private active = false
  /** An agent edit is stored that this session has not taken in yet. */
  private fetchDue = false
  private timer: ReturnType<typeof setTimeout> | null = null
  private queue: Promise<void> = Promise.resolve()

  constructor(private readonly transport: ResultTransport) {}

  bind(view: ResultSyncView): () => void {
    this.view = view
    return () => {
      if (this.view === view) this.view = null
    }
  }

  /** The live transcript changed, or another session took its place. */
  update(sessionId: number, latest: TranscriptionResult | null): void {
    if (!latest) {
      this.close()
      return
    }
    if (sessionId === this.closedSessionId) return
    if (sessionId !== this.sessionId) this.open(sessionId, latest)
    else if (this.outgoing !== latest.segments) this.outgoing = null
    this.latest = latest
    this.schedule()
  }

  /** Stop before another transcript is installed, so no late push lands on it. */
  close(): void {
    this.cancelTimer()
    this.closedSessionId = this.sessionId ?? this.closedSessionId
    this.sessionId = null
    this.latest = null
    this.outgoing = null
    this.fetchDue = false
    this.setHeld(null)
  }

  /** Whether the editor is on screen; an agent edit needs it to be applied. */
  setActive(active: boolean): void {
    this.active = active
    if (active && this.fetchDue) void this.agentUpdated()
  }

  /** The agent replaced the stored transcript. */
  agentUpdated(): Promise<void> {
    if (this.sessionId === null) return Promise.resolve()
    this.fetchDue = true
    return this.enqueue(() => this.takeAgentEdit())
  }

  /** Send the transcript again: the backend may have restarted and lost it. */
  resync(): Promise<void> {
    this.pushDue = true
    return this.enqueue(() => this.push({ evenIfHeld: true }))
  }

  /** The user chose the agent's version. */
  applyHeld(): void {
    const edit = this.held
    if (!edit) return
    this.setHeld(null)
    this.adopt(edit)
  }

  /** The user chose their own version: it replaces the agent's. */
  dismissHeld(): void {
    const edit = this.held
    if (!edit) return
    this.setHeld(null)
    this.rev = edit.rev
    this.pushDue = true
    this.schedule()
  }

  private open(sessionId: number, first: TranscriptionResult): void {
    this.close()
    this.sessionId = sessionId
    this.rev = this.transport.sessionRev()
    this.syncedKey = transcriptKey(first)
    this.pushDue = true
    this.foreign = false
  }

  private enqueue(task: () => Promise<void>): Promise<void> {
    this.queue = this.queue.then(task).catch((err: unknown) => {
      // Best-effort, like the UI-state mirror: the next edit or the next
      // reconnect sends it again, and a revision mismatch is caught then.
      console.warn('[resultSync] transcript sync failed:', err)
    })
    return this.queue
  }

  private cancelTimer(): void {
    if (this.timer) clearTimeout(this.timer)
    this.timer = null
  }

  private schedule(): void {
    this.cancelTimer()
    this.timer = setTimeout(() => {
      this.timer = null
      void this.enqueue(() => this.push({ evenIfHeld: false }))
    }, RESULT_PUSH_DEBOUNCE_MS)
  }

  private setHeld(edit: AgentEdit | null): void {
    const changed = Boolean(edit) !== Boolean(this.held)
    this.held = edit
    if (changed) this.view?.onHeldChange(edit !== null)
  }

  private async push({ evenIfHeld }: { evenIfHeld: boolean }): Promise<void> {
    const { latest, sessionId } = this
    if (!latest || this.foreign) return
    if (this.held && !evenIfHeld) return
    if (this.outgoing === latest.segments) return
    const key = transcriptKey(latest)
    if (!this.pushDue && key === this.syncedKey) return

    const answer = await this.transport.push(latest, this.rev)
    if (this.sessionId !== sessionId) return
    if (answer.stale) {
      this.fetchDue = true
      await this.takeAgentEdit()
      return
    }
    this.rev = answer.rev
    this.syncedKey = key
    this.pushDue = false
    // The backend had lost the held edit; choosing a side starts from this push.
    if (this.held) this.setHeld({ ...this.held, rev: answer.rev })
  }

  private async takeAgentEdit(): Promise<void> {
    // Off the results screen there is no editor to apply it to: `setActive`.
    if (!this.fetchDue || !this.active || this.sessionId === null) return
    const { sessionId } = this
    const edit = await this.transport.fetch()
    if (this.sessionId !== sessionId || !this.latest) return
    this.fetchDue = false
    if (edit.result.audio_path !== this.latest.audio_path) {
      this.foreign = true
      this.setHeld(null)
      this.view?.onForeign()
      return
    }
    this.foreign = false
    if (this.matchesScreen(edit)) {
      // Our own write whose answer was lost, or an edit both sides made.
      this.rev = edit.rev
      this.syncedKey = transcriptKey(edit.result)
      this.pushDue = false
      this.setHeld(null)
      return
    }
    if (this.held || this.view?.isEditing() || this.hasUnsentEdits()) this.setHeld(edit)
    else this.adopt(edit)
  }

  private matchesScreen(edit: AgentEdit): boolean {
    if (!this.latest || this.outgoing === this.latest.segments) return false
    return transcriptKey(this.latest) === transcriptKey(edit.result)
  }

  private hasUnsentEdits(): boolean {
    if (!this.latest || this.outgoing === this.latest.segments) return false
    return transcriptKey(this.latest) !== this.syncedKey
  }

  private adopt(edit: AgentEdit): void {
    this.cancelTimer()
    this.rev = edit.rev
    this.syncedKey = transcriptKey(edit.result)
    this.pushDue = false
    this.outgoing = this.latest?.segments ?? null
    this.view?.apply(normalizeResult(edit.result))
  }
}
