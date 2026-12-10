import { AnimatePresence, motion, useReducedMotion } from 'framer-motion';
import { Activity, ChevronDown, ChevronUp, Trash2 } from 'lucide-react';
import { GlassBadge, type BadgeTone } from '@/components/glass/GlassBadge';
import { GlassPanel } from '@/components/glass/GlassPanel';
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
  return (
    <GlassPanel className="flex shrink-0 flex-col overflow-hidden">
      {/* Header bar */}
      <div className="flex h-8 shrink-0 items-center justify-between border-b border-[rgba(241,245,249,0.07)] px-3">
        <button
          type="button"
          onClick={onToggle}
          aria-expanded={open}
          aria-controls="live-event-stream-panel"
          className="flex items-center gap-2 text-xs font-medium text-[#d8dee6] hover:text-[#f1f5f9]"
        >
          <Activity className="h-3.5 w-3.5 text-[#87afd7]" strokeWidth={1.5} />
          <span>Live Event Stream</span>
          <span className="rounded-[3px] bg-[rgba(241,245,249,0.07)] px-1.5 py-0.25 text-[10px] text-[#8b98a9] font-mono-tabular">
            {events.length}
          </span>
          {open ? (
            <ChevronDown className="h-3.5 w-3.5 text-[#7b889a]" strokeWidth={1.5} />
          ) : (
            <ChevronUp className="h-3.5 w-3.5 text-[#7b889a]" strokeWidth={1.5} />
          )}
        </button>

        <div className="flex items-center gap-2">
          <span className="hidden text-[10px] text-[#7b889a] font-mono-tabular sm:inline">
            SSE /api/ui/events · toggle `
          </span>
          {events.length > 0 && (
            <button
              type="button"
              onClick={onClear}
              className="flex items-center gap-1 rounded-[4px] px-1.5 py-0.5 text-[11px] text-[#7b889a] transition-colors hover:bg-[rgba(241,245,249,0.06)] hover:text-[#d8dee6]"
            >
              <Trash2 className="h-3 w-3" strokeWidth={1.5} />
              <span>Clear</span>
            </button>
          )}
        </div>
      </div>

      {/* Collapsible body */}
      <AnimatePresence initial={false}>
        {open && (
          <motion.div
            id="live-event-stream-panel"
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: 112, opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={prefersReducedMotion ? { duration: 0 } : { duration: 0.16, ease: 'easeOut' }}
            className="overflow-y-auto px-2 py-1"
          >
            {events.length === 0 ? (
              <div className="flex h-full items-center justify-center gap-2 text-xs text-[#7b889a] font-mono-tabular">
                <StatusDot tone="emerald" pulse />
                <span>Listening for MCP calls, repo_fingerprint_changed, reindex, and OCC events...</span>
              </div>
            ) : (
              <div className="flex flex-col gap-0.5">
                {events.map((event) => (
                  <div
                    key={event.id}
                    className={cn(
                      'flex items-center gap-2.5 rounded-[4px] px-2 py-1 text-[11px] transition-colors hover:bg-[#141820]',
                      (event.type === 'mcp.write.rejected' || event.type === 'plan.conflict') &&
                        'bg-[rgba(244,112,103,0.07)]',
                      (event.type === 'evidence.stale' ||
                        event.type === 'repo_fingerprint_changed') &&
                        'bg-[rgba(240,207,135,0.06)]',
                    )}
                  >
                    <span className="w-[84px] shrink-0 text-[#7b889a] font-mono-tabular">
                      {formatTimeMs(event.timestamp)}
                    </span>
                    <GlassBadge tone={eventTone(event.type)} className="w-[172px] shrink-0 justify-center">
                      {event.type}
                    </GlassBadge>
                    <span className="truncate text-[#d8dee6] font-mono-tabular">
                      {summarizePayload(event)}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </motion.div>
        )}
      </AnimatePresence>
    </GlassPanel>
  );
}
