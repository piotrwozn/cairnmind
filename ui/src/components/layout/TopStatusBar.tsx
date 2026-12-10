import {
  Activity,
  Cpu,
  Download,
  FolderGit2,
  GitBranch,
  Lock,
  RefreshCw,
  Search,
  Terminal,
} from 'lucide-react';
import { getCockpitAdapter } from '@/api/client';
import type { ConnectionState } from '@/api/events';
import { CairnMark } from '@/components/glass/CairnMark';
import { GlassBadge } from '@/components/glass/GlassBadge';
import { GlassPanel } from '@/components/glass/GlassPanel';
import { StatusDot } from '@/components/glass/StatusPulse';
import { cn } from '@/lib/utils';
import type { ReindexProgressState, UiSnapshot } from '@/types/contracts';

interface TopStatusBarProps {
  snapshot: UiSnapshot | undefined;
  connection: ConnectionState;
  reindexProgress: ReindexProgressState | null;
  reindexing: boolean;
  onOpenPalette: () => void;
  onOpenAskDrawer: () => void;
  onReindex: () => void;
  onOpenDoctor: () => void;
  onOpenExport: () => void;
}

export function TopStatusBar({
  snapshot,
  connection,
  reindexProgress,
  reindexing,
  onOpenPalette,
  onOpenAskDrawer,
  onReindex,
  onOpenDoctor,
  onOpenExport,
}: TopStatusBarProps) {
  const project = snapshot?.project;
  const writable = snapshot?.capabilities?.writable ?? true;
  const readOnlyReason = snapshot?.capabilities?.read_only_reason;
  const activeSessions = snapshot?.sessions.length ?? 0;
  const outdatedSessions =
    snapshot?.sessions.filter((s) => s.sync_status === 'OUTDATED_ACK').length ?? 0;
  const stateRev = snapshot?.state_rev ?? 0;

  const adapter = getCockpitAdapter();
  const isMock = adapter.mode === 'mock';

  return (
    <header className="shrink-0">
      <GlassPanel className="flex h-10 items-center justify-between gap-2 px-3">
        {/* Left: Cairn mark + Project identity + repo root path */}
        <div className="flex min-w-0 items-center gap-2">
          <div className="flex items-center gap-1.5 text-[#f1f5f9]">
            <CairnMark size={18} className="shrink-0" />
            <h1 className="text-xs font-semibold tracking-tight">cairnmind</h1>
          </div>

        <span className="h-3.5 w-px bg-[rgba(241,245,249,0.1)]" />

        <div className="flex min-w-0 items-center gap-1.5">
          <span className="truncate text-xs font-medium text-[#d8dee6]">
            {project?.name ?? 'Connecting…'}
          </span>
          <span className="hidden items-center gap-1 truncate text-[11px] text-[#7b889a] font-mono-tabular 2xl:inline-flex">
            <FolderGit2 className="h-3.5 w-3.5 shrink-0 text-[#7b889a]" strokeWidth={1.5} />
            <span className="truncate max-w-[200px]">{project?.root ?? '—'}</span>
          </span>
          {project?.branch && (
            <GlassBadge tone="zinc" className="hidden xl:inline-flex">
              <GitBranch className="h-3 w-3 text-[#8b98a9]" strokeWidth={1.5} />
              <span>{project.branch}</span>
              {project.head && <span className="text-[#7b889a]">@ {project.head.slice(0, 7)}</span>}
            </GlassBadge>
          )}
          {project?.mode === 'mock' && <GlassBadge tone="sky">MOCK</GlassBadge>}
          {!writable && (
            <GlassBadge tone="amber">
              <Lock className="h-2.5 w-2.5" strokeWidth={1.75} />
              <span>READ-ONLY</span>
            </GlassBadge>
          )}
        </div>
      </div>

      {/* Center / Right Quick Actions + Live Status + Ctrl+K */}
      <div className="flex shrink-0 items-center gap-1.5">
        {/* Live SSE Re-index Progress Bar */}
        {reindexProgress && (
          <div className="hidden items-center gap-2 rounded-[5px] border border-[rgba(135,175,215,0.28)] bg-[rgba(30,74,120,0.24)] px-2 py-0.5 text-[10px] text-[#d8dee6] font-mono-tabular lg:flex">
            <RefreshCw
              className={cn('h-3 w-3 text-[#87afd7]', reindexProgress.active && 'animate-spin')}
              strokeWidth={1.5}
            />
            <span className="max-w-[110px] truncate">{reindexProgress.stage}</span>
            <progress
              aria-label="Repository re-index progress"
              value={reindexProgress.percent}
              max={100}
              className="cm-progress h-1.5 w-14"
            />
            <span>{reindexProgress.percent}%</span>
          </div>
        )}

        {/* Quick Actions Bar */}
        <div className="flex items-center gap-1 border-r border-[rgba(241,245,249,0.08)] pr-1.5">
          <button
            type="button"
            onClick={onOpenAskDrawer}
            title="Open Quick Ask Drawer from any view"
            className="flex h-7 items-center gap-1 rounded-[5px] border border-[rgba(135,175,215,0.28)] bg-[rgba(30,74,120,0.24)] px-2 text-[11px] font-medium text-[#87afd7] transition-colors hover:bg-[rgba(30,74,120,0.4)] hover:text-[#f1f5f9]"
          >
            <Terminal className="h-3.5 w-3.5" strokeWidth={1.5} />
            <span className="sr-only sm:not-sr-only">Ask</span>
          </button>

          <button
            type="button"
            disabled={!writable || reindexing}
            onClick={onReindex}
            title={
              writable
                ? 'Re-index repository (POST /api/actions/reindex with SSE progress)'
                : readOnlyReason || 'Read-only mode: re-index disabled'
            }
            className="flex h-7 items-center gap-1 rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#141820] px-2 text-[11px] font-medium text-[#d8dee6] transition-colors hover:border-[rgba(241,245,249,0.15)] hover:text-[#f1f5f9] disabled:cursor-not-allowed disabled:opacity-40"
          >
            <RefreshCw className={cn('h-3.5 w-3.5', reindexing && 'animate-spin text-[#87afd7]')} strokeWidth={1.5} />
            <span className="sr-only xl:not-sr-only">Re-index</span>
          </button>

          <button
            type="button"
            onClick={onOpenDoctor}
            title="Run Doctor / Healthcheck (GET /api/doctor)"
            className="flex h-7 items-center gap-1 rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#141820] px-2 text-[11px] font-medium text-[#d8dee6] transition-colors hover:border-[rgba(241,245,249,0.15)] hover:text-[#f1f5f9]"
          >
            <Activity className="h-3.5 w-3.5 text-[#8fd08a]" strokeWidth={1.5} />
            <span className="sr-only xl:not-sr-only">Doctor</span>
          </button>

          <button
            type="button"
            onClick={onOpenExport}
            title="Export Safe Snapshot (team) with Redaction Gate"
            className="flex h-7 items-center gap-1 rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#141820] px-2 text-[11px] font-medium text-[#d8dee6] transition-colors hover:border-[rgba(241,245,249,0.15)] hover:text-[#f1f5f9]"
          >
            <Download className="h-3.5 w-3.5 text-[#8b98a9]" strokeWidth={1.5} />
            <span className="sr-only xl:not-sr-only">Export</span>
          </button>

          {isMock && adapter.mockControls && (
            <button
              type="button"
              onClick={() => {
                const flags = adapter.mockControls!.getMockFlags();
                adapter.mockControls!.setReadOnly(!flags.readOnly);
              }}
              title="Toggle simulated --read-only capability in ?mock=1"
              className={cn(
                'flex h-7 items-center gap-1 rounded-[5px] border px-1.5 text-[10px] font-mono-tabular transition-colors',
                !writable
                  ? 'border-[rgba(240,207,135,0.35)] bg-[rgba(240,207,135,0.12)] text-[#f0cf87]'
                  : 'border-[rgba(241,245,249,0.08)] bg-[#0b0e13] text-[#7b889a] hover:text-[#d8dee6]',
              )}
            >
              <Lock className="h-3 w-3" strokeWidth={1.5} />
              <span>RO</span>
            </button>
          )}
        </div>

        {/* Status indicators */}
        <GlassBadge tone={connection === 'LIVE' ? 'emerald' : 'amber'}>
          <StatusDot tone={connection === 'LIVE' ? 'emerald' : 'amber'} pulse />
          <span>{connection}</span>
        </GlassBadge>

        <GlassBadge tone="zinc" className="hidden sm:inline-flex">
          <span className="text-[#7b889a]">rev:</span>
          <span className="text-[#f1f5f9]">#{stateRev}</span>
        </GlassBadge>

        <GlassBadge tone={outdatedSessions > 0 ? 'amber' : 'sky'} className="hidden lg:inline-flex">
          <Cpu className="h-3 w-3" strokeWidth={1.5} />
          <span>{activeSessions}</span>
          {outdatedSessions > 0 && <span className="text-[#f0cf87]">({outdatedSessions} stale)</span>}
        </GlassBadge>

        <button
          type="button"
          onClick={onOpenPalette}
          className="flex h-7 items-center gap-1.5 rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#0b0e13] px-2 text-xs text-[#8b98a9] transition-colors duration-150 hover:border-[rgba(241,245,249,0.16)] hover:text-[#f1f5f9]"
        >
          <Search className="h-3.5 w-3.5 text-[#7b889a]" strokeWidth={1.5} />
          <span className="sr-only 2xl:not-sr-only">Ask, drafts, hashes…</span>
          <kbd className="rounded-[3px] border border-[rgba(241,245,249,0.12)] bg-[#141820] px-1 py-0.5 text-[10px] text-[#8b98a9] font-mono-tabular">
            Ctrl+K
          </kbd>
        </button>
      </div>
      </GlassPanel>
    </header>
  );
}
