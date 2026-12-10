import { AnimatePresence, motion, useReducedMotion } from 'framer-motion';
import { Activity, ChevronDown, ChevronUp, Trash2 } from 'lucide-react';
import { GlassBadge, type BadgeTone } from '@/components/glass/GlassBadge';
import { StatusDot } from '@/components/glass/StatusPulse';
import { cn, formatTimeMs } from '@/lib/utils';
import type { UiEventType, UiSseEvent } from '@/types/contracts';

interface EventDockProps {
  open: boolean;
  onToggle: () => void;
  events: UiSseEvent[];
  onClear: () => void;
}

function eventTone(type: UiEventType): BadgeTone {
  switch (type) {
    case 'mcp.write.rejected':
    case 'plan.conflict':
      return 'rose';
    case 'evidence.stale':
    case 'repo_fingerprint_changed':
      return 'amber';
    case 'mcp.write.accepted':
    case 'session.ack':
      return 'emerald';
    default:
      return 'sky';
  }
}

function summarizePayload(event: UiSseEvent): string {
  const p = event.payload;
  if (typeof p.message === 'string' && p.message) return p.message;
  if (event.type === 'reindex.progress') {
    const pct = typeof p.percent === 'number' ? `${p.percent}%` : '';
    const stage = typeof p.stage === 'string' ? p.stage : 'indexing';
    return `${stage} ${pct}`.trim();
  }
  if (event.type === 'repo_fingerprint_changed') {
    const file = typeof p.file_path === 'string' ? p.file_path : 'repo';
    const sha = typeof p.new_sha256 === 'string' ? p.new_sha256.slice(0, 7) : '';
    return `${file} -> ${sha}`.trim();
  }
  if (event.type === 'state.updated') {
    const rev = p.state_rev !== undefined ? `state_rev=#${String(p.state_rev)}` : '';
    const reason = typeof p.reason === 'string' ? p.reason : 'sync';
    const session = typeof p.session_id === 'string' ? ` session=${p.session_id}` : '';
    return `${reason} ${rev}${session}`.trim();
  }
  return JSON.stringify(p);
}

export function EventDock({ open, onToggle, events, onClear }: EventDockProps) {
  const prefersReducedMotion = useReducedMotion();
  const latest = events[0];

  return (
    <footer aria-label="Live event telemetry" className="flex shrink-0 flex-col border-t border-white/[0.08] bg-[#0c0c0f]">
      {/* Slim 30px status bar (Railway / VS Code style) */}
      <div className="flex h-7.5 shrink-0 items-center justify-between px-4">
        <div className="flex min-w-0 items-center gap-3">
          <button
            type="button"
            onClick={onToggle}
            aria-expanded={open}
            aria-controls={open ? 'live-event-stream-panel' : undefined}
            className="flex min-h-[26px] shrink-0 items-center gap-2 text-[11px] font-medium text-[#e4e4e7] hover:text-[#fafafa]"
          >
            <Activity className="h-3.5 w-3.5 text-[#34d399]" strokeWidth={1.6} />
            <span>Live Event Stream</span>
            <span className="rounded-[3px] bg-white/[0.06] px-1.5 py-0.25 text-[10px] text-[#a1a1aa] font-mono-tabular">
              {events.length}
            </span>
            {open ? (
              <ChevronDown className="h-3.5 w-3.5 text-[#8e8e98]" strokeWidth={1.6} />
            ) : (
              <ChevronUp className="h-3.5 w-3.5 text-[#8e8e98]" strokeWidth={1.6} />
            )}
          </button>

          {!open && latest && (
            <span className="hidden truncate text-[11px] text-[#8e8e98] font-mono-tabular sm:inline">
              {formatTimeMs(latest.timestamp)} · {latest.type} · {summarizePayload(latest)}
            </span>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-2">
          <span className="hidden text-[10px] text-[#8e8e98] font-mono-tabular sm:inline">
            SSE /api/ui/events · toggle{' '}
            <kbd className="rounded-[3px] border border-white/[0.12] bg-[#131317] px-1 py-0.25 text-[#a1a1aa]">
              `
            </kbd>
          </span>
          {events.length > 0 && (
            <button
              type="button"
              onClick={onClear}
              className="flex min-h-[26px] items-center gap-1 rounded-[4px] px-1.5 py-0.5 text-[11px] text-[#8e8e98] transition-colors hover:bg-white/[0.06] hover:text-[#e4e4e7]"
            >
              <Trash2 className="h-3 w-3" strokeWidth={1.5} />
              <span>Clear</span>
            </button>
          )}
        </div>
      </div>

      {/* Expandable Railway-style timestamped log drawer */}
      <AnimatePresence initial={false}>
        {open && (
          <motion.div
            id="live-event-stream-panel"
            tabIndex={0}
            role="region"
            aria-label="Live event telemetry stream"
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: 120, opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={prefersReducedMotion ? { duration: 0 } : { duration: 0.16, ease: 'easeOut' }}
            className="overflow-y-auto border-t border-white/[0.06] bg-[#09090b] px-3 py-1.5"
          >
            {events.length === 0 ? (
              <div className="flex h-full items-center justify-center gap-2 text-xs text-[#8e8e98] font-mono-tabular">
                <StatusDot tone="emerald" pulse />
                <span>Listening for MCP calls, repo_fingerprint_changed, reindex, and OCC events...</span>
              </div>
            ) : (
              <div className="flex flex-col gap-0.5">
                {events.map((event) => (
                  <div
                    key={event.id}
                    className={cn(
                      'flex flex-wrap sm:flex-nowrap items-center gap-x-2.5 gap-y-1 border-l-2 px-2.5 py-1 text-[11px] transition-colors hover:bg-[#131317]',
                      event.type === 'mcp.write.rejected' || event.type === 'plan.conflict'
                        ? 'border-l-[#f87171] bg-[rgba(248,113,113,0.06)]'
                        : event.type === 'evidence.stale' || event.type === 'repo_fingerprint_changed'
                          ? 'border-l-[#fbbf24] bg-[rgba(251,191,36,0.05)]'
                          : 'border-l-[#34d399]/60',
                    )}
                  >
                    <span className="w-[84px] shrink-0 text-[#8e8e98] font-mono-tabular">
                      {formatTimeMs(event.timestamp)}
                    </span>
                    <GlassBadge tone={eventTone(event.type)} className="w-auto sm:w-[172px] shrink-0 justify-center">
                      {event.type}
                    </GlassBadge>
                    <span className="min-w-0 flex-1 truncate text-[#e4e4e7] font-mono-tabular">
                      {summarizePayload(event)}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </motion.div>
        )}
      </AnimatePresence>
    </footer>
  );
}
