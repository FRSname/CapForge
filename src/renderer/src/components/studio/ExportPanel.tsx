/**
 * Export panel — output picker + SRT/VTT/ASS subtitle-file exports.
 *
 * The two primary quick-render buttons live in ExportFooter (pinned at the
 * bottom of the StudioPanel aside). Custom Render (the controls + "Render
 * with current settings" button) lives in CustomRenderPanel below this card.
 *
 * The render lifecycle is owned by useRender() in StudioPanel — all panels
 * share one controller so progress is consistent regardless of which button
 * triggered the render.
 */

import { StudioCard } from './StudioCard'
import { Button } from '../ui/Button'
import { api } from '../../lib/api'
import { dirname } from '../../lib/render'
import type { RenderController } from '../../hooks/useRender'
import { useToast } from '../../hooks/useToast'
import { buildExportParams } from '../../lib/exportParams'
import type { ExportSource } from '../../lib/exportParams'

interface ExportPanelProps {
  audioPath: string
  render: RenderController
  outputDir: string
  onOutputDir: (dir: string) => void
  /** The active track's live content; null (no session) disables the exports. */
  source: ExportSource | null
}

export function ExportPanel({
  audioPath,
  render,
  outputDir,
  onOutputDir,
  source,
}: ExportPanelProps) {
  const { busy } = render
  const { toast } = useToast()

  // Empty outputDir means "Same as source" — derive the source file's folder.
  const effectiveOutputDir = outputDir || dirname(audioPath)

  const exportDisabled = busy || !source

  function exportSubtitles(format: string, label: string) {
    if (!source) return
    api
      .exportResult(buildExportParams([format], effectiveOutputDir, source))
      .then(() => toast(`Exported ${label}`, 'success'))
      .catch((e) => toast(e.message || 'Export failed', 'error'))
  }

  return (
    <StudioCard title="Export" defaultOpen>
      {/* Output folder picker */}
      <div className="flex items-center gap-1.5 mb-2">
        <span className="text-2xs shrink-0" style={{ color: 'var(--color-text-3)' }}>
          Output:
        </span>
        <span
          className="flex-1 min-w-0 text-xs-plus truncate px-1.5 py-1 rounded border border-[var(--color-border)] bg-[var(--color-surface)]"
          style={{ color: 'var(--color-text-2)' }}
          title={outputDir || `Same as source (${effectiveOutputDir})`}
        >
          {outputDir ? outputDir.split(/[\\/]/).pop() || outputDir : 'Same as source'}
        </span>
        <Button
          variant="ghost"
          className="text-xs-plus py-1 px-2 shrink-0"
          onClick={async () => {
            const dir = await window.subforge.pickOutputDir()
            if (dir) onOutputDir(dir)
          }}
          disabled={busy}
        >
          Browse
        </Button>
        {outputDir && (
          <Button
            variant="ghost"
            className="text-xs-plus py-1 px-2 shrink-0"
            onClick={() => onOutputDir('')}
            disabled={busy}
            title="Reset to Same as source"
          >
            ✕
          </Button>
        )}
      </div>

      {/* SRT / VTT export row */}
      <div className="flex gap-1.5 mt-1">
        <Button
          variant="ghost"
          className="flex-1 text-xs-plus py-1 justify-center"
          onClick={() => exportSubtitles('srt_word', 'SRT (word-aligned)')}
          disabled={exportDisabled}
          title="Word-aligned SRT (per-word timing)"
        >
          .SRT (Word)
        </Button>
        <Button
          variant="ghost"
          className="flex-1 text-xs-plus py-1 justify-center"
          onClick={() => exportSubtitles('srt_standard', 'SRT')}
          disabled={exportDisabled}
          title="Classic SRT (sentence timing)"
        >
          .SRT
        </Button>
        <Button
          variant="ghost"
          className="flex-1 text-xs-plus py-1 justify-center"
          onClick={() => exportSubtitles('vtt', 'VTT')}
          disabled={exportDisabled}
        >
          .VTT
        </Button>
        <Button
          variant="ghost"
          className="flex-1 text-xs-plus py-1 justify-center"
          onClick={() => exportSubtitles('ass', 'ASS (karaoke)')}
          disabled={exportDisabled}
          title="ASS (karaoke) — per-word highlight timing for Premiere/Resolve/ffmpeg"
        >
          .ASS
        </Button>
        <Button
          variant="ghost"
          className="flex-1 text-xs-plus py-1 justify-center"
          onClick={() => exportSubtitles('hyperframes', 'HyperFrames transcript')}
          disabled={exportDisabled}
          title="HyperFrames transcript ([{text,start,end}] word array) for npx hyperframes"
        >
          HyperFrames
        </Button>
      </div>
    </StudioCard>
  )
}
