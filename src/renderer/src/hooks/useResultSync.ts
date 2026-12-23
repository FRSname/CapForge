/**
 * Feeds the live source transcript to `lib/resultSync.ts`, which keeps the
 * backend's copy (what an agent reads and exports) equal to it.
 */

import { useCallback, useEffect, useMemo, useState } from 'react'
import type { Segment, TranscriptionResult as AppTranscriptionResult } from '../types/app'
import { api } from '../lib/api'
import type { TranscriptionResult } from '../lib/api'
import { ResultSync } from '../lib/resultSync'

export interface ResultSyncInput {
  /** Identity of the open transcript; a new one starts a new sync session. */
  sessionId: number
  /** Project metadata, null with no session open. */
  result: AppTranscriptionResult | null
  /** The **source** track's segments, whichever tab is open. */
  segments: Segment[]
  /** The results screen is up, so an agent edit can be applied to the editor. */
  active: boolean
}

export interface ResultSyncHandle {
  sync: ResultSync
  /** Stop syncing before another transcript is installed. */
  close: () => void
  /** Push again after a reconnect. */
  pushAgain: () => Promise<void>
}

export function wireResult(
  result: AppTranscriptionResult,
  segments: Segment[]
): TranscriptionResult {
  return {
    segments,
    language: result.language,
    duration: result.duration,
    audio_path: result.audioPath,
    alignment_degraded: Boolean(result.alignmentDegraded),
  }
}

export function useResultSync({
  sessionId,
  result,
  segments,
  active,
}: ResultSyncInput): ResultSyncHandle {
  const [sync] = useState(
    () =>
      new ResultSync({
        sessionRev: () => api.resultRev,
        fetch: () => api.getResultWithRev(),
        push: (body, rev) => api.pushResult(body, rev),
      })
  )

  useEffect(() => {
    sync.update(sessionId, result ? wireResult(result, segments) : null)
  }, [sync, sessionId, result, segments])

  useEffect(() => sync.setActive(active), [sync, active])

  const close = useCallback(() => sync.close(), [sync])
  const pushAgain = useCallback(() => sync.resync(), [sync])
  return useMemo(() => ({ sync, close, pushAgain }), [sync, close, pushAgain])
}
