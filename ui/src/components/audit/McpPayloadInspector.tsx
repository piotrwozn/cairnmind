import { Code2, ShieldAlert } from 'lucide-react';
import { GlassBadge, statusToTone } from '@/components/glass/GlassBadge';
import { OriginBadge } from '@/components/glass/OriginBadge';
import { formatTimeMs } from '@/lib/utils';
import type { GuardrailAuditEntry } from '@/types/contracts';

interface McpPayloadInspectorProps {
  entry: GuardrailAuditEntry;
}

export function McpPayloadInspector({ entry }: McpPayloadInspectorProps) {
  const isRejected = entry.verdict === 'REJECTED';

  return (
    <div className="flex flex-col gap-3">
      {/* Header metadata */}
      <div className="flex flex-col gap-2 rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#0b0e13] p-2.5 text-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="font-mono-tabular font-semibold text-[#87afd7]">{entry.mcp_tool}</span>
          <div className="flex items-center gap-1.5">
            <OriginBadge origin={entry.origin} compact />
            <GlassBadge tone={statusToTone(entry.verdict)}>{entry.verdict}</GlassBadge>
          </div>
        </div>

        <div className="spec-ledger grid-cols-2 text-[11px] font-mono-tabular">
          <div className="spec-cell">
            <div className="text-[10px] text-[#7b889a]">time</div>
            <div className="text-[#d8dee6]">{formatTimeMs(entry.timestamp)}</div>
          </div>
          <div className="spec-cell">
            <div className="text-[10px] text-[#7b889a]">client</div>
            <div className="text-[#d8dee6]">{entry.client}</div>
          </div>
          <div className="spec-cell col-span-2 truncate">
            <div className="text-[10px] text-[#7b889a]">session</div>
            <div className="truncate text-[#f1f5f9]">{entry.session_id}</div>
          </div>
          <div className="spec-cell col-span-2">
            <div className="text-[10px] text-[#7b889a]">rule</div>
            <div className={isRejected ? 'text-[#f47067]' : 'text-[#8fd08a]'}>
              {entry.reason_code}
            </div>
          </div>
        </div>

        <p className="border-t border-[rgba(241,245,249,0.07)] pt-2 text-xs text-[#d8dee6]">{entry.message}</p>
      </div>

      {/* Split JSON Diff Inspector */}
      <div className="grid grid-cols-1 gap-2.5">
        <div className="flex flex-col overflow-hidden rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#0b0e13]">
          <div className="flex items-center gap-1.5 border-b border-[rgba(241,245,249,0.07)] bg-[#101318] px-2.5 py-1.5 text-[11px] font-medium text-[#d8dee6]">
            <Code2 className="h-3.5 w-3.5 text-[#87afd7]" strokeWidth={1.5} />
            <span>LLM MCP Arguments</span>
          </div>
          <pre
            tabIndex={0}
            role="region"
            aria-label="LLM MCP arguments JSON"
            className="max-h-[220px] overflow-auto whitespace-pre-wrap break-words p-2.5 text-[11px] leading-relaxed text-[#d8dee6] font-mono-tabular"
          >
            {JSON.stringify(entry.arguments, null, 2)}
          </pre>
        </div>

        <div
          className={
            isRejected
              ? 'flex flex-col overflow-hidden rounded-[5px] border border-[rgba(244,112,103,0.3)] bg-[rgba(244,112,103,0.06)]'
              : 'flex flex-col overflow-hidden rounded-[5px] border border-[rgba(143,208,138,0.28)] bg-[rgba(143,208,138,0.06)]'
          }
        >
          <div className="flex items-center gap-1.5 border-b border-[rgba(241,245,249,0.07)] bg-[#101318] px-2.5 py-1.5 text-[11px] font-medium text-[#d8dee6]">
            <ShieldAlert
              className={isRejected ? 'h-3.5 w-3.5 text-[#f47067]' : 'h-3.5 w-3.5 text-[#8fd08a]'}
              strokeWidth={1.5}
            />
            <span>{isRejected ? 'Contract Violation Detail' : 'Verification Verdict Detail'}</span>
          </div>
          <pre
            tabIndex={0}
            role="region"
            aria-label={isRejected ? 'Contract violation detail JSON' : 'Verification verdict detail JSON'}
            className={
              isRejected
                ? 'max-h-[220px] overflow-auto whitespace-pre-wrap break-words p-2.5 text-[11px] leading-relaxed text-[#f47067] font-mono-tabular'
                : 'max-h-[220px] overflow-auto whitespace-pre-wrap break-words p-2.5 text-[11px] leading-relaxed text-[#8fd08a] font-mono-tabular'
            }
          >
            {JSON.stringify(entry.violation_detail, null, 2)}
          </pre>
        </div>
      </div>
    </div>
  );
}
