import { AlertTriangle, CheckCircle2, Cpu, PlugZap, Trash2 } from 'lucide-react';
import { GlassBadge } from '@/components/glass/GlassBadge';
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
    <div className="shrink-0 border-b border-[rgba(241,245,249,0.07)] px-3 py-2.5">
      <div className="mb-2 flex items-center justify-between">
        <div className="flex items-center gap-2">
          <Cpu className="h-3.5 w-3.5 text-[#87afd7]" strokeWidth={1.5} />
          <h2 className="text-[11px] font-semibold text-[#d8dee6]">
            Active Agent Sessions
          </h2>
          <span className="text-[11px] text-[#7b889a] font-mono-tabular">
            ({sessions.length} connected)
          </span>
        </div>
        <span className="text-[11px] text-[#7b889a] font-mono-tabular">
          OCC write alignment vs state_rev
        </span>
      </div>

      {sessions.length === 0 ? (
        <div className="flex h-16 items-center justify-center rounded-[5px] border border-dashed border-[rgba(241,245,249,0.08)] bg-[#0b0e13] text-xs text-[#7b889a] font-mono-tabular">
          No active MCP sessions bound to this project.
        </div>
      ) : (
        <div className="flex gap-1.5 overflow-x-auto pb-0.5">
          {sessions.map((session) => {
            const isSynced = session.sync_status === 'SYNCED';
            const isSelected = selectedSessionId === session.id;
            const isDropping = droppingSessionId === session.id;

            return (
              <div
                key={session.id}
                className={cn(
                  'group flex min-w-[290px] max-w-[340px] shrink-0 flex-col gap-1.5 rounded-[5px] border p-2.5 transition-colors duration-150',
                  isSelected
                    ? 'border-[rgba(135,175,215,0.45)] bg-[rgba(30,74,120,0.24)] forced-colors:outline forced-colors:outline-2 forced-colors:-outline-offset-2 forced-colors:outline-[Highlight]'
                    : isSynced
                      ? 'border-[rgba(241,245,249,0.08)] bg-[#0b0e13] hover:bg-[#141820]'
                      : 'border-[rgba(240,207,135,0.28)] bg-[rgba(240,207,135,0.06)] hover:bg-[rgba(240,207,135,0.1)]',
                )}
              >
                <div className="flex items-start justify-between gap-2">
                  <button
                    type="button"
                    aria-pressed={isSelected}
                    onClick={() => onSelectSession(session)}
                    className="flex min-w-0 flex-1 flex-col gap-1.5 rounded-[4px] text-left"
                  >
                    <div className="flex min-w-0 items-center gap-1.5">
                      <PlugZap
                        className={cn(
                          'h-3.5 w-3.5 shrink-0',
                          isSynced ? 'text-[#8fd08a]' : 'text-[#f0cf87]',
                        )}
                        strokeWidth={1.5}
                      />
                      <span className="truncate text-xs font-semibold text-[#f1f5f9] font-mono-tabular">
                        {session.client}
                      </span>
                      {session.degraded && (
                        <GlassBadge tone="zinc" className="text-[10px]">
                          DEGRADED
                        </GlassBadge>
                      )}
                    </div>

                    <div className="flex w-full items-center justify-between gap-2 text-[11px] font-mono-tabular">
                      <span className="truncate text-[#8b98a9]">{session.id}</span>
                      <span className="shrink-0 text-[#7b889a]">
                        ack_rev:{' '}
                        <span className={isSynced ? 'text-[#8fd08a]' : 'text-[#f0cf87]'}>
                          #{session.acknowledged_rev}
                        </span>
                        <span className="text-[#7b889a]"> / #{session.current_state_rev}</span>
                      </span>
                    </div>

                    <div className="flex w-full items-center justify-between gap-2 pt-0.5">
                      {isSynced ? (
                        <GlassBadge tone="emerald">
                          <CheckCircle2 className="h-3 w-3" strokeWidth={1.5} />
                          <span>SYNCED</span>
                        </GlassBadge>
                      ) : (
                        <GlassBadge tone="amber" className="max-w-full truncate">
                          <AlertTriangle className="h-3 w-3 shrink-0" strokeWidth={1.5} />
                          <span className="truncate">OUTDATED_ACK · Next write will reject</span>
                        </GlassBadge>
                      )}
                      <span className="shrink-0 text-[10px] text-[#7b889a] font-mono-tabular">
                        {formatShortTime(session.last_seen_at)}
                      </span>
                    </div>
                  </button>

                  <button
                    type="button"
                    disabled={isDropping || !writable}
                    onClick={() => onDropSession(session.id)}
                    title={!writable ? readOnlyReason || 'Read-only mode enabled' : 'Drop stale or orphaned session lock'}
                    className="flex h-6 shrink-0 items-center gap-1 rounded-[4px] border border-[rgba(241,245,249,0.08)] bg-[#101318] px-2 text-[10px] font-medium text-[#8b98a9] transition-colors duration-150 hover:border-[rgba(244,112,103,0.35)] hover:bg-[rgba(244,112,103,0.12)] hover:text-[#f47067] disabled:cursor-not-allowed disabled:opacity-45"
                  >
                    <Trash2 className="h-3 w-3" strokeWidth={1.5} />
                    <span>{isDropping ? 'Dropping…' : 'Drop Session'}</span>
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
