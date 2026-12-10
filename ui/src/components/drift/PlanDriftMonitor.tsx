import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  AlertTriangle,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Compass,
  ExternalLink,
  FileCode2,
  FlaskConical,
  FolderTree,
  GitBranch,
  GitPullRequest,
  History,
  Loader2,
  Radio,
  Terminal,
  XCircle,
} from 'lucide-react';
import { fetchDriftMonitor, getCockpitAdapter } from '@/api/client';
import { GlassBadge, statusToTone } from '@/components/glass/GlassBadge';
import { OriginBadge } from '@/components/glass/OriginBadge';
import { StatusPulseHighlight } from '@/components/glass/StatusPulse';
import { cn, formatShortTime, shortHash } from '@/lib/utils';
import { WORKSPACE_PLAN_NOTE, WORKSPACE_RECORD_NOTE } from '@/lib/workspaceNote';
import type {
  ActiveView,
  DetectedDecisionStatus,
  DetectedSourceType,
  InspectorSelection,
} from '@/types/contracts';

interface PlanDriftMonitorProps {
  stalePulseIds: ReadonlySet<string>;
  onJumpTo: (view: ActiveView, selection: InspectorSelection) => void;
  onInspectBlastFile: (filePath: string, claimIds?: readonly string[]) => void;
  onOpenPlanVersions: (planId: string) => void;
}

const SOURCE_LABELS: Record<'all' | DetectedSourceType, string> = {
  all: 'All Sources',
  local_file: 'Local Files / ADR',
  github: 'GitHub PRs',
  ci: 'CI Scans',
};

function sourceIcon(sourceType: DetectedSourceType) {
  if (sourceType === 'github') return GitPullRequest;
  if (sourceType === 'ci') return Terminal;
  return FileCode2;
}

export function PlanDriftMonitor({
  stalePulseIds,
  onJumpTo,
  onInspectBlastFile,
  onOpenPlanVersions,
}: PlanDriftMonitorProps) {
  const [sourceFilter, setSourceFilter] = useState<'all' | DetectedSourceType>('all');
  const [directoryFilter, setDirectoryFilter] = useState<string>('');
  const [statusFilter, setStatusFilter] = useState<'all' | DetectedDecisionStatus>('pending');
  const [page, setPage] = useState(1);

  const adapter = getCockpitAdapter();
  const isMock = adapter.mode === 'mock';

  const { data: drift, isLoading } = useQuery({
    queryKey: ['ui-drift', sourceFilter, directoryFilter, statusFilter, page],
    queryFn: () =>
      fetchDriftMonitor({
        source: sourceFilter,
        directory: directoryFilter || undefined,
        status: statusFilter,
        page,
        page_size: 4,
      }),
    refetchOnWindowFocus: false,
  });

  const freshCounts = {
    FRESH: drift?.test_freshness.filter((t) => t.freshness === 'FRESH').length ?? 0,
    STALE: drift?.test_freshness.filter((t) => t.freshness === 'STALE').length ?? 0,
    REJECTED: drift?.test_freshness.filter((t) => t.freshness === 'REJECTED').length ?? 0,
  };

  return (
    <div className="flex h-full min-h-0 flex-col overflow-hidden">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-white/[0.08] px-4 py-3">
        <div className="flex items-center gap-2.5">
          <Compass className="h-4 w-4 text-[#34d399]" strokeWidth={1.6} />
          <h2 className="text-[14px] font-semibold tracking-tight text-[#fafafa]">Plan &amp; Drift Monitor</h2>
          <span className="hidden text-[11px] text-[#8e8e98] font-mono-tabular md:inline">
            Approved Plan vs Live Repository State
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {isMock && adapter.mockControls && (
            <button
              type="button"
              onClick={() => {
                void adapter.mockControls!.simulateFileEdit('src/cairnmind/evidence.py');
              }}
              title="Simulate a live IDE edit on src/cairnmind/evidence.py to verify repo_fingerprint_changed SSE refresh"
              className="flex h-7 items-center gap-1.5 rounded-[5px] border border-[rgba(251,191,36,0.3)] bg-[rgba(251,191,36,0.11)] px-2.5 text-[11px] font-medium text-[#fbbf24] transition-colors hover:bg-[rgba(251,191,36,0.18)]"
            >
              <Radio className="h-3.5 w-3.5" strokeWidth={1.5} />
              <span>Simulate IDE File Edit (SSE)</span>
            </button>
          )}
          <GlassBadge tone="sky">SSE repo_fingerprint_changed</GlassBadge>
        </div>
      </div>

      {isLoading && !drift ? (
        <div className="flex flex-1 items-center justify-center gap-2 text-xs text-[#a1a1aa] font-mono-tabular">
          <Loader2 className="h-4 w-4 animate-spin text-[#34d399]" strokeWidth={1.5} />
          <span>Comparing approved plan against repository state…</span>
        </div>
      ) : drift ? (
        <div className="min-h-0 flex-1 overflow-y-auto p-3">
          <div className="flex flex-col gap-3">
            {/* Top Comparison Strip: Last Approved Plan vs Current Repo State */}
            <div className="grid grid-cols-1 gap-2.5 lg:grid-cols-2">
              <div className="flex flex-col gap-2 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#09090b] p-3">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[11px] font-medium text-[#8e8e98] font-mono-tabular">
                    Last Approved Plan
                  </span>
                  {drift.approved_plan && (
                    <div className="flex items-center gap-1.5">
                      <OriginBadge origin={drift.approved_plan.origin} compact />
                      <button
                        type="button"
                        onClick={() => onOpenPlanVersions(drift.approved_plan!.id)}
                        title={`Open version history for plan ${drift.approved_plan.id} (v${drift.approved_plan.version})`}
                        aria-label={`Open version history for plan ${drift.approved_plan.id} (v${drift.approved_plan.version})`}
                        className="flex min-h-6 items-center gap-1 rounded-[4px] border border-[rgba(255,255,255,0.1)] bg-[#131317] px-1.5 text-[10px] text-[#34d399] font-mono-tabular hover:border-[rgba(52,211,153,0.35)]"
                      >
                        <History className="h-3 w-3" strokeWidth={1.5} />
                        <span>v{drift.approved_plan.version}</span>
                      </button>
                    </div>
                  )}
                </div>

                {drift.approved_plan ? (
                  <>
                    <div className="text-sm font-semibold text-[#fafafa]">
                      {drift.approved_plan.title}
                    </div>
                    <p className="text-xs text-[#a1a1aa]">{drift.approved_plan.goal}</p>
                    <div className="flex flex-wrap items-center gap-2 pt-0.5 text-[11px] font-mono-tabular text-[#8e8e98]">
                      <span>{drift.approved_plan.steps.length} steps</span>
                      <span>·</span>
                      <span>{drift.approved_plan.linked_files.length} linked files</span>
                      <span>·</span>
                      <span>updated {formatShortTime(drift.approved_plan.updated_at)}</span>
                    </div>
                  </>
                ) : (
                  <div className="text-xs text-[#8e8e98] font-mono-tabular">
                    No active approved plan yet. {WORKSPACE_PLAN_NOTE}
                  </div>
                )}
              </div>

              <div className="flex flex-col gap-2 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#09090b] p-3">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[11px] font-medium text-[#8e8e98] font-mono-tabular">
                    Current Repository State
                  </span>
                  <GlassBadge tone={drift.repo_state.dirty_files_count > 0 ? 'amber' : 'emerald'}>
                    {drift.repo_state.dirty_files_count > 0
                      ? `${drift.repo_state.dirty_files_count} DRIFTED FILES`
                      : 'IN SYNC'}
                  </GlassBadge>
                </div>

                <div className="spec-ledger grid-cols-2 text-[11px] font-mono-tabular">
                  <div className="spec-cell">
                    <div className="text-[10px] text-[#8e8e98]">Branch / HEAD</div>
                    <div className="flex items-center gap-1 text-[#d4d4d8]">
                      <GitBranch className="h-3 w-3 text-[#34d399]" strokeWidth={1.5} />
                      <span>
                        {drift.repo_state.branch ?? 'detached'} @{' '}
                        {shortHash(drift.repo_state.head, 7)}
                      </span>
                    </div>
                  </div>
                  <div className="spec-cell">
                    <div className="text-[10px] text-[#8e8e98]">Worktree Fingerprint</div>
                    <div className="truncate text-[#d4d4d8]">
                      {shortHash(drift.repo_state.fingerprint, 16)}
                    </div>
                  </div>
                </div>

                {/* Test Freshness Quick Summary */}
                <div className="flex flex-wrap items-center gap-2 pt-0.5">
                  <span className="text-[11px] text-[#8e8e98]">Test Freshness:</span>
                  <GlassBadge tone="emerald">{freshCounts.FRESH} FRESH</GlassBadge>
                  <GlassBadge tone="amber">{freshCounts.STALE} STALE</GlassBadge>
                  <GlassBadge tone="rose">{freshCounts.REJECTED} REJECTED</GlassBadge>
                </div>
              </div>
            </div>

            {/* Middle Split: Drifted Files + Test Freshness per Task */}
            <div className="grid grid-cols-1 gap-3 xl:grid-cols-2">
              {/* Drifted Files */}
              <div className="flex flex-col gap-2 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#09090b] p-3">
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-1.5">
                    <AlertTriangle className="h-3.5 w-3.5 text-[#fbbf24]" strokeWidth={1.5} />
                    <h3 className="text-xs font-semibold text-[#fafafa]">
                      File &amp; Evidence Drift ({drift.drift_items.length})
                    </h3>
                  </div>
                  <span className="text-[10px] text-[#8e8e98] font-mono-tabular">
                    Human &amp; Agent Edits
                  </span>
                </div>

                {drift.drift_items.length === 0 ? (
                  <div className="rounded-[4px] border border-[rgba(52,211,153,0.28)] bg-[rgba(52,211,153,0.07)] p-3 text-xs text-[#34d399] font-mono-tabular">
                    Zero drift · all linked source files match recorded plan &amp; evidence fingerprints.
                  </div>
                ) : (
                  <div className="flex flex-col gap-1.5">
                    {drift.drift_items.map((item) => {
                      const pulsing = item.impacted_claim_ids.some((id) => stalePulseIds.has(id));
                      return (
                        <StatusPulseHighlight key={item.id} active={pulsing} tone="amber" className="rounded-[5px]">
                          <div className="flex flex-col gap-1.5 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#0c0c0f] p-2.5">
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <span className="flex min-w-0 items-center gap-1.5 font-mono-tabular text-xs font-medium text-[#fafafa]">
                                <FileCode2 className="h-3.5 w-3.5 shrink-0 text-[#fbbf24]" strokeWidth={1.5} />
                                <span className="truncate">{item.file_path}</span>
                              </span>
                              <div className="flex items-center gap-1.5">
                                <OriginBadge origin={item.origin} compact />
                                <GlassBadge tone={item.drift_type === 'QUOTE_MUTATED' ? 'rose' : 'amber'}>
                                  {item.drift_type}
                                </GlassBadge>
                              </div>
                            </div>

                            <p className="text-[11px] text-[#a1a1aa]">{item.summary}</p>

                            <div className="flex flex-wrap items-center justify-between gap-2 text-[10px] font-mono-tabular text-[#8e8e98]">
                              <span>
                                rec:{shortHash(item.recorded_sha256, 7)} -&gt; cur:
                                <span className="text-[#fbbf24]">{shortHash(item.current_sha256, 7)}</span>
                              </span>

                              <div className="flex flex-wrap items-center gap-1">
                                {item.impacted_task_ids.map((tid) => (
                                  <button
                                    key={tid}
                                    type="button"
                                    onClick={() => onJumpTo('matrix', { kind: 'task', id: tid })}
                                    className="inline-flex min-h-6 items-center rounded-[4px] border border-[rgba(255,255,255,0.08)] bg-[#09090b] px-2 text-[#34d399] hover:bg-[#131317]"
                                  >
                                    {tid}
                                  </button>
                                ))}
                                <button
                                  type="button"
                                  onClick={() => onInspectBlastFile(item.file_path, item.impacted_claim_ids)}
                                  className="inline-flex min-h-6 items-center gap-0.5 rounded-[4px] border border-[rgba(52,211,153,0.28)] bg-[rgba(52,211,153,0.10)] px-2 text-[#34d399] hover:bg-[rgba(52,211,153,0.18)]"
                                >
                                  <span>Blast</span>
                                  <ExternalLink className="h-2.5 w-2.5" strokeWidth={1.5} />
                                </button>
                              </div>
                            </div>
                          </div>
                        </StatusPulseHighlight>
                      );
                    })}
                  </div>
                )}
              </div>

              {/* Test Freshness per Task */}
              <div className="flex flex-col gap-2 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#09090b] p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5">
                    <FlaskConical className="h-3.5 w-3.5 text-[#34d399]" strokeWidth={1.5} />
                    <h3 className="text-xs font-semibold text-[#fafafa]">
                      Test Freshness per Task ({drift.test_freshness.length})
                    </h3>
                  </div>
                  <div className="flex flex-wrap items-center gap-3 text-[10px] text-[#a1a1aa] font-mono-tabular">
                    <span className="inline-flex items-center gap-1">
                      <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-[#34d399]" />
                      <span>Fresh</span>
                    </span>
                    <span className="inline-flex items-center gap-1">
                      <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-[#fbbf24]" />
                      <span>Stale</span>
                    </span>
                    <span className="inline-flex items-center gap-1">
                      <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-[#f87171]" />
                      <span>Rejected</span>
                    </span>
                  </div>
                </div>

                <div className="flex flex-col gap-1.5">
                  {drift.test_freshness.map((row) => {
                    const tone =
                      row.freshness === 'FRESH'
                        ? 'emerald'
                        : row.freshness === 'STALE'
                          ? 'amber'
                          : 'rose';
                    const Icon =
                      row.freshness === 'FRESH'
                        ? CheckCircle2
                        : row.freshness === 'STALE'
                          ? AlertTriangle
                          : XCircle;
                    return (
                      <button
                        key={row.task_id}
                        type="button"
                        onClick={() => onJumpTo('matrix', { kind: 'task', id: row.task_id })}
                        className="flex items-center justify-between gap-2 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#0c0c0f] px-2.5 py-2 text-left transition-colors hover:bg-[#131317]"
                      >
                        <span className="block min-w-0 flex-1">
                          <span className="flex flex-wrap items-center gap-1.5">
                            <span className="text-xs font-semibold text-[#34d399] font-mono-tabular">
                              {row.task_id}
                            </span>
                            <OriginBadge origin={row.origin} compact />
                            <span className="truncate text-xs text-[#d4d4d8]">{row.task_title}</span>
                          </span>
                          <span className="mt-0.5 block truncate text-[11px] text-[#8e8e98] font-mono-tabular">
                            {row.profile_name} · {row.reason}
                          </span>
                        </span>

                        <GlassBadge tone={tone} className="shrink-0">
                          <Icon className="h-3 w-3" strokeWidth={1.5} />
                          <span>{row.freshness}</span>
                        </GlassBadge>
                      </button>
                    );
                  })}
                </div>
              </div>
            </div>

            {/* Bottom Section: Detected Project Decisions & Plans (Repo / GitHub / CI) */}
            <div className="flex flex-col gap-2.5 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#09090b] p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                  <FolderTree className="h-4 w-4 text-[#34d399]" strokeWidth={1.5} />
                  <h3 className="text-xs font-semibold text-[#fafafa]">
                    Detected Project Decisions &amp; Plans
                  </h3>
                  <GlassBadge tone="zinc">{drift.detected_decisions.total} matching</GlassBadge>
                </div>

                {/* Source & Directory & Status filters */}
                <div className="flex flex-wrap items-center gap-1.5">
                  <div
                    role="group"
                    aria-label="Filter detected decisions by source"
                    className="flex flex-wrap items-center gap-0.5 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#0c0c0f] p-0.5"
                  >
                    {(['all', 'local_file', 'github', 'ci'] as const).map((src) => {
                      const active = sourceFilter === src;
                      const count =
                        src === 'all'
                          ? Object.values(drift.detected_decisions.source_counts).reduce((a, b) => a + b, 0)
                          : drift.detected_decisions.source_counts[src];
                      return (
                        <button
                          key={src}
                          type="button"
                          aria-pressed={active}
                          onClick={() => {
                            setSourceFilter(src);
                            setPage(1);
                          }}
                          className={cn(
                            'inline-flex min-h-6 items-center rounded-[4px] px-2 py-0.5 text-[11px] font-mono-tabular transition-colors',
                            active
                              ? 'border border-[rgba(255,255,255,0.14)] bg-[#131317] text-[#fafafa] forced-colors:outline forced-colors:outline-2 forced-colors:-outline-offset-2 forced-colors:outline-[Highlight]'
                              : 'border border-transparent text-[#8e8e98] hover:text-[#d4d4d8]',
                          )}
                        >
                          {SOURCE_LABELS[src]} ({count})
                        </button>
                      );
                    })}
                  </div>

                  <select
                    aria-label="Filter detected decisions by directory"
                    value={directoryFilter}
                    onChange={(e) => {
                      setDirectoryFilter(e.target.value);
                      setPage(1);
                    }}
                    className="h-7 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#0c0c0f] px-2 text-[11px] text-[#d4d4d8] font-mono-tabular focus:border-[rgba(52,211,153,0.45)]"
                  >
                    <option value="">All directories</option>
                    {drift.detected_decisions.directories.map((dir) => (
                      <option key={dir} value={dir}>
                        {dir}
                      </option>
                    ))}
                  </select>

                  <select
                    aria-label="Filter detected decisions by status"
                    value={statusFilter}
                    onChange={(e) => {
                      setStatusFilter(e.target.value as 'all' | DetectedDecisionStatus);
                      setPage(1);
                    }}
                    className="h-7 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#0c0c0f] px-2 text-[11px] text-[#d4d4d8] font-mono-tabular focus:border-[rgba(52,211,153,0.45)]"
                  >
                    <option value="pending">Pending only</option>
                    <option value="all">All statuses</option>
                    <option value="accepted">Accepted</option>
                    <option value="ignored">Ignored</option>
                  </select>
                </div>
              </div>
              <p className="text-[11px] text-[#8e8e98]">{WORKSPACE_RECORD_NOTE}</p>

              {drift.detected_decisions.items.length === 0 ? (
                <div className="rounded-[4px] border border-dashed border-[rgba(255,255,255,0.08)] p-5 text-center text-xs text-[#8e8e98] font-mono-tabular">
                  No detected project decisions match the selected directory/source filters.
                </div>
              ) : (
                <div className="flex flex-col gap-1.5">
                  {drift.detected_decisions.items.map((item) => {
                    const SrcIcon = sourceIcon(item.source_type);
                    const isPending = item.status === 'pending';
                    return (
                      <div
                        key={item.id}
                        className="flex flex-col gap-2 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#0c0c0f] p-2.5 sm:flex-row sm:items-center sm:justify-between"
                      >
                        <div className="min-w-0 flex-1 space-y-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <GlassBadge tone="zinc">{item.kind.toUpperCase()}</GlassBadge>
                            <OriginBadge origin={item.origin} compact />
                            <span className="flex items-center gap-1 text-[11px] text-[#34d399] font-mono-tabular">
                              <SrcIcon className="h-3 w-3" strokeWidth={1.5} />
                              <span>{item.source_ref}</span>
                            </span>
                            <span className="text-[10px] text-[#8e8e98] font-mono-tabular">
                              {item.directory}
                            </span>
                            {!isPending && (
                              <GlassBadge tone={statusToTone(item.status === 'accepted' ? 'ACCEPTED' : 'STALE')}>
                                {item.status.toUpperCase()}
                              </GlassBadge>
                            )}
                          </div>
                          <div className="text-xs font-semibold text-[#fafafa]">{item.title}</div>
                          <p className="text-[11px] text-[#a1a1aa]">{item.summary}</p>
                        </div>

                        <div className="flex shrink-0 items-center gap-1.5">
                          <span className="text-[11px] text-[#8e8e98] font-mono-tabular">{formatShortTime(item.detected_at)}</span>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}

              {/* Pagination Bar */}
              <div className="flex items-center justify-between border-t border-[rgba(255,255,255,0.07)] pt-2 text-[11px] font-mono-tabular text-[#a1a1aa]">
                <span>
                  Page {drift.detected_decisions.page} / {drift.detected_decisions.total_pages} ·{' '}
                  {drift.detected_decisions.total} total
                </span>
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    disabled={drift.detected_decisions.page <= 1}
                    onClick={() => setPage((p) => Math.max(1, p - 1))}
                    className="flex h-6 items-center gap-1 rounded-[4px] border border-[rgba(255,255,255,0.08)] bg-[#0c0c0f] px-2 text-[#d4d4d8] hover:bg-[#131317] disabled:opacity-40"
                  >
                    <ChevronLeft className="h-3 w-3" strokeWidth={1.5} />
                    <span>Prev</span>
                  </button>
                  <button
                    type="button"
                    disabled={drift.detected_decisions.page >= drift.detected_decisions.total_pages}
                    onClick={() =>
                      setPage((p) => Math.min(drift.detected_decisions.total_pages, p + 1))
                    }
                    className="flex h-6 items-center gap-1 rounded-[4px] border border-[rgba(255,255,255,0.08)] bg-[#0c0c0f] px-2 text-[#d4d4d8] hover:bg-[#131317] disabled:opacity-40"
                  >
                    <span>Next</span>
                    <ChevronRight className="h-3 w-3" strokeWidth={1.5} />
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
