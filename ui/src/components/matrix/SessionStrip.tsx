import { AlertTriangle, CheckCircle2, Cpu, Trash2 } from 'lucide-react';
import { GlassBadge } from '@/components/glass/GlassBadge';
import { StatusDot } from '@/components/glass/StatusPulse';
import { cn, formatShortTime } from '@/lib/utils';
import type { AgentSession } from '@/types/contracts';

interface SessionStripProps {
  sessions: AgentSession[];
  selectedSessionId: string | null;
  onSelectSession: (session: AgentSession) => void;
  onDropSession: (sessionId: string) => void;
  droppingSessionId: string | null;
  writable?: boolean;
  readOnlyReason?: string | null;
}

/**
 * Compact Vercel/Tailscale single-band MCP Session Bar.
 * Eliminates heavy 3-card Bento grid so the Task & Gate table stays center-stage.
 */
export function SessionStrip({
  sessions,
  selectedSessionId,
  onSelectSession,
  onDropSession,
  droppingSessionId,
  writable = true,
  readOnlyReason,
}: SessionStripProps) {
  return (
    <div className="shrink-0 border-b border-white/[0.08] bg-[#0c0c0f]/80 px-4 py-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex items-center gap-2 pr-1">
            <Cpu className="h-3.5 w-3.5 text-[#34d399]" strokeWidth={1.6} />
            <h2 className="text-[11px] font-medium uppercase tracking-[0.05em] text-[#a1a1aa] font-mono-tabular">
              MCP Sessions
            </h2>
            <span className="text-[11px] text-[#8e8e98] font-mono-tabular">
              ({sessions.length} connected)
            </span>
          </div>

          {sessions.length === 0 ? (
            <span className="text-xs text-[#8e8e98] font-mono-tabular">
              No active MCP sessions bound to this project.
            </span>
          ) : (
            <div className="flex flex-wrap items-center gap-1.5">
              {sessions.map((session) => {
                const isSynced = session.sync_status === 'SYNCED';
                const isSelected = selectedSessionId === session.id;
                const isDropping = droppingSessionId === session.id;

                return (
                  <div
                    key={session.id}
                    className={cn(
                      'inline-flex items-center rounded-[6px] border transition-colors duration-150',
                      isSelected
                        ? 'border-[rgba(52,211,153,0.45)] bg-[rgba(52,211,153,0.1)] forced-colors:outline forced-colors:outline-2 forced-colors:outline-[Highlight]'
                        : isSynced
                          ? 'border-white/[0.08] bg-[#131317] hover:border-white/[0.15]'
                          : 'border-[rgba(251,191,36,0.32)] bg-[rgba(251,191,36,0.07)] hover:border-[rgba(251,191,36,0.5)]',
                    )}
                  >
                    <button
                      type="button"
                      aria-pressed={isSelected}
                      onClick={() => onSelectSession(session)}
                      title={`${session.id} · last seen ${formatShortTime(session.last_seen_at)}`}
                      className="flex min-h-[26px] items-center gap-2 px-2.5 py-1 text-left text-[11px]"
                    >
                      <StatusDot tone={isSynced ? 'emerald' : 'amber'} pulse={isSynced} />
                      <span className="font-medium text-[#fafafa] font-mono-tabular">
                        {session.client}
                      </span>
                      <span className="text-[#8e8e98] font-mono-tabular">
                        #{session.acknowledged_rev}/#{session.current_state_rev}
                      </span>
                      {isSynced ? (
                        <span className="inline-flex items-center gap-1 text-[10px] font-medium text-[#34d399] font-mono-tabular">
                          <CheckCircle2 className="h-3 w-3" strokeWidth={1.6} />
                          <span>SYNCED</span>
                        </span>
                      ) : (
                        <span
                          title="OUTDATED_ACK · Next write will reject"
                          className="inline-flex items-center gap-1 text-[10px] font-medium text-[#fbbf24] font-mono-tabular"
                        >
                          <AlertTriangle className="h-3 w-3" strokeWidth={1.6} />
                          <span>OUTDATED_ACK</span>
                        </span>
                      )}
                      {session.degraded && (
                        <GlassBadge tone="zinc" className="py-0 text-[10px]">
                          DEGRADED
                        </GlassBadge>
                      )}
                    </button>

                    <button
                      type="button"
                      disabled={isDropping || !writable}
                      onClick={() => onDropSession(session.id)}
                      title={
                        !writable
                          ? readOnlyReason || 'Read-only mode enabled'
                          : 'Drop stale or orphaned session lock'
                      }
                      aria-label="Drop Session"
                      className="flex h-full min-h-[26px] min-w-[26px] items-center justify-center gap-1 border-l border-white/[0.08] px-2 py-1 text-[10px] font-medium text-[#8e8e98] transition-colors hover:bg-[rgba(248,113,113,0.12)] hover:text-[#f87171] disabled:cursor-not-allowed disabled:opacity-45"
                    >
                      <Trash2 className="h-3 w-3" strokeWidth={1.5} />
                      <span className="sr-only xl:not-sr-only">
                        {isDropping ? 'Dropping…' : 'Drop Session'}
                      </span>
                    </button>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
