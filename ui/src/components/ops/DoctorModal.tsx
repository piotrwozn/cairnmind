import { useQuery } from '@tanstack/react-query';
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Database,
  Loader2,
  RefreshCw,
  Server,
  X,
} from 'lucide-react';
import { fetchDoctor } from '@/api/client';
import { GlassBadge } from '@/components/glass/GlassBadge';
import { ModalDialog } from '@/components/glass/ModalDialog';
import { cn, formatShortTime } from '@/lib/utils';

interface DoctorModalProps {
  open: boolean;
  onClose: () => void;
}

export function DoctorModal({ open, onClose }: DoctorModalProps) {
  const { data, isLoading, isError, error, refetch, isFetching } = useQuery({
    queryKey: ['ui-doctor'],
    queryFn: fetchDoctor,
    enabled: open,
    refetchOnWindowFocus: false,
  });

  return (
    <ModalDialog
      open={open}
      onClose={onClose}
      labelledBy="doctor-modal-title"
      className="max-w-[640px]"
    >
      <div className="flex h-11 shrink-0 items-center justify-between border-b border-[rgba(241,245,249,0.08)] px-4">
        <div className="flex items-center gap-2">
          <Activity className="h-4 w-4 text-[#87afd7]" strokeWidth={1.5} />
          <h2 id="doctor-modal-title" className="text-xs font-semibold text-[#f1f5f9]">
            Doctor &amp; System Healthcheck
          </h2>
          {data && (
            <GlassBadge
              tone={
                data.status === 'HEALTHY'
                  ? 'emerald'
                  : data.status === 'WARNING'
                    ? 'amber'
                    : 'rose'
              }
            >
              {data.status}
            </GlassBadge>
          )}
        </div>
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => void refetch()}
            disabled={isFetching}
            className="flex h-6 items-center gap-1 rounded-[4px] border border-[rgba(241,245,249,0.1)] bg-[#141820] px-2 text-[11px] text-[#d8dee6] transition-colors hover:border-[rgba(241,245,249,0.18)] hover:text-[#f1f5f9]"
          >
            <RefreshCw className={cn('h-3 w-3', isFetching && 'animate-spin')} strokeWidth={1.5} />
            <span>Re-run</span>
          </button>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close doctor modal"
            title="Close (Esc)"
            className="flex h-6 w-6 items-center justify-center rounded-[4px] text-[#8b98a9] transition-colors hover:bg-[rgba(241,245,249,0.08)] hover:text-[#f1f5f9]"
          >
            <X className="h-4 w-4" strokeWidth={1.5} />
          </button>
        </div>
      </div>

      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-4">
        {isLoading ? (
          <div className="flex h-40 items-center justify-center gap-2 text-xs text-[#8b98a9] font-mono-tabular">
            <Loader2 className="h-4 w-4 animate-spin text-[#87afd7]" strokeWidth={1.5} />
            <span>Running GET /api/doctor…</span>
          </div>
        ) : isError || !data ? (
          <div
            role="alert"
            className="flex flex-col items-start gap-2 rounded-[5px] border border-[rgba(244,112,103,0.3)] bg-[rgba(244,112,103,0.1)] p-3 text-xs text-[#f47067]"
          >
            <span>
              {error instanceof Error ? error.message : 'Unable to run Doctor healthcheck.'}
            </span>
            <button
              type="button"
              onClick={() => void refetch()}
              className="flex h-7 items-center gap-1.5 rounded-[4px] border border-[rgba(244,112,103,0.35)] bg-[#141820] px-2.5 text-xs text-[#f1f5f9] hover:border-[rgba(244,112,103,0.55)]"
            >
              Retry
            </button>
          </div>
        ) : (
          <>
            {/* Storage & LLM cards */}
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
              <div className="space-y-1.5 rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#101318] p-3">
                <div className="flex items-center justify-between">
                  <span className="flex items-center gap-1.5 text-[11px] font-medium text-[#8b98a9]">
                    <Database className="h-3.5 w-3.5 text-[#87afd7]" strokeWidth={1.5} />
                    <span>Storage Backend</span>
                  </span>
                  <GlassBadge tone="sky">{data.backend_mode.toUpperCase()}</GlassBadge>
                </div>
                <div className="text-[11px] font-mono-tabular text-[#d8dee6]">
                  Access:{' '}
                  <span className={data.writable ? 'text-[#8fd08a]' : 'text-[#f0cf87]'}>
                    {data.writable ? 'READ-WRITE' : 'READ-ONLY'}
                  </span>
                </div>
                <div className="text-[11px] font-mono-tabular text-[#7b889a]">
                  Index freshness:{' '}
                  <span
                    className={
                      data.index_freshness.status === 'FRESH'
                        ? 'text-[#8fd08a]'
                        : 'text-[#f0cf87]'
                    }
                  >
                    {data.index_freshness.status}
                  </span>{' '}
                  · {data.index_freshness.files_indexed} files
                </div>
              </div>

              <div className="space-y-1.5 rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#101318] p-3">
                <div className="flex items-center justify-between">
                  <span className="flex items-center gap-1.5 text-[11px] font-medium text-[#8b98a9]">
                    <Server className="h-3.5 w-3.5 text-[#87afd7]" strokeWidth={1.5} />
                    <span>Knowledge Models</span>
                  </span>
                  <GlassBadge tone={data.llm_status.configured ? 'emerald' : 'amber'}>
                    {data.llm_status.configured ? 'ENABLED' : 'TIER 0 FTS'}
                  </GlassBadge>
                </div>
                <div className="truncate text-[11px] font-mono-tabular text-[#d8dee6]">
                  chat: {data.llm_status.chat_model ?? 'disabled'}
                </div>
                <div className="truncate text-[11px] font-mono-tabular text-[#7b889a]">
                  embed: {data.llm_status.embedding_model ?? 'disabled'} · fallback:{' '}
                  {data.llm_status.fallback}
                </div>
              </div>
            </div>

            {/* Scaling Thresholds */}
            <div className="space-y-2 rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#0b0e13] p-3">
              <h3 className="text-[10px] font-semibold uppercase tracking-wider text-[#7b889a]">
                Scaling Thresholds &amp; Capacity
              </h3>
              <div className="space-y-2">
                {data.scaling_thresholds.map((item) => {
                  const pct = Math.min(100, Math.round((item.current / Math.max(1, item.threshold)) * 100));
                  return (
                    <div key={item.metric} className="space-y-1 text-[11px] font-mono-tabular">
                      <div className="flex items-center justify-between">
                        <span className="text-[#d8dee6]">{item.metric}</span>
                        <span className="flex items-center gap-1.5">
                          <span className="text-[#8b98a9]">
                            {item.current} / {item.threshold} {item.unit}
                          </span>
                          <GlassBadge
                            tone={
                              item.status === 'OK'
                                ? 'emerald'
                                : item.status === 'WARN'
                                  ? 'amber'
                                  : 'rose'
                            }
                          >
                            {item.status}
                          </GlassBadge>
                        </span>
                      </div>
                      <progress
                        className="cm-progress h-1.5 w-full"
                        value={pct}
                        max={100}
                        aria-label={`${item.metric} capacity`}
                        data-tone={item.status === 'OK' ? 'ok' : item.status === 'WARN' ? 'warn' : 'danger'}
                      />
                    </div>
                  );
                })}
              </div>
            </div>

            {/* Warnings */}
            <div className="space-y-1.5 rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#0b0e13] p-3">
              <h3 className="text-[10px] font-semibold uppercase tracking-wider text-[#7b889a]">
                Diagnostics ({data.warnings.length})
              </h3>
              {data.warnings.length === 0 ? (
                <div className="flex items-center gap-2 text-xs text-[#8fd08a]">
                  <CheckCircle2 className="h-3.5 w-3.5" strokeWidth={1.5} />
                  <span>All storage, index, and provenance checks passed.</span>
                </div>
              ) : (
                <ul className="space-y-1 text-xs text-[#f0cf87]">
                  {data.warnings.map((w) => (
                    <li key={w} className="flex items-start gap-1.5">
                      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#f0cf87]" strokeWidth={1.5} />
                      <span>{w}</span>
                    </li>
                  ))}
                </ul>
              )}
              <div className="pt-1 text-[10px] text-[#7b889a] font-mono-tabular">
                checked at {formatShortTime(data.checked_at)} · worktree fp:{' '}
                {data.index_freshness.worktree_fingerprint ?? '—'}
              </div>
            </div>
          </>
        )}
      </div>
    </ModalDialog>
  );
}
