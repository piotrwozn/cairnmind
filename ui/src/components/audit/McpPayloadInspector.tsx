import { useState } from 'react';
import { Check, Code2, Copy, ShieldAlert } from 'lucide-react';
import { GlassBadge, statusToTone } from '@/components/glass/GlassBadge';
import { OriginBadge } from '@/components/glass/OriginBadge';
import { formatTimeMs } from '@/lib/utils';
import type { GuardrailAuditEntry } from '@/types/contracts';

interface McpPayloadInspectorProps {
  entry: GuardrailAuditEntry;
}

export function McpPayloadInspector({ entry }: McpPayloadInspectorProps) {
  const isRejected = entry.verdict === 'REJECTED';
  const [copiedKey, setCopiedKey] = useState<'args' | 'detail' | null>(null);

  const handleCopyJson = async (key: 'args' | 'detail', payload: unknown) => {
    try {
      await navigator.clipboard.writeText(JSON.stringify(payload, null, 2));
      setCopiedKey(key);
      window.setTimeout(() => setCopiedKey((cur) => (cur === key ? null : cur)), 1800);
    } catch {
      // ignore clipboard unavailability
    }
  };

  return (
    <div className="flex flex-col gap-4">
      <div className="space-y-2 border-b border-white/[0.06] pb-3.5 text-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="font-mono-tabular text-[13px] font-semibold text-[#34d399]">
            {entry.mcp_tool}
          </span>
          <div className="flex items-center gap-1.5">
            <OriginBadge origin={entry.origin} compact />
            <GlassBadge tone={statusToTone(entry.verdict)}>{entry.verdict}</GlassBadge>
          </div>
        </div>

        <div className="prop-list font-mono-tabular">
          <div className="prop-row">
            <span className="text-[11px] text-[#8e8e98]">time</span>
            <span className="text-[11px] text-[#d4d4d8]">{formatTimeMs(entry.timestamp)}</span>
          </div>
          <div className="prop-row">
            <span className="text-[11px] text-[#8e8e98]">client</span>
            <span className="text-[11px] text-[#d4d4d8]">{entry.client}</span>
          </div>
          <div className="prop-row">
            <span className="text-[11px] text-[#8e8e98]">session</span>
            <span className="truncate text-[11px] text-[#fafafa]">{entry.session_id}</span>
          </div>
          <div className="prop-row">
            <span className="text-[11px] text-[#8e8e98]">rule</span>
            <span className={isRejected ? 'text-[11px] text-[#f87171]' : 'text-[11px] text-[#34d399]'}>
              {entry.reason_code}
            </span>
          </div>
        </div>

        <p className="pt-1 text-xs leading-relaxed text-[#e4e4e7]">{entry.message}</p>
      </div>

      {/* Split JSON Diff Inspector */}
      <div className="grid grid-cols-1 gap-3">
        <div className="flex flex-col overflow-hidden rounded-[6px] border border-white/[0.1] bg-[#09090b]">
          <div className="flex items-center justify-between gap-2 border-b border-white/[0.08] bg-[#111114] px-3 py-1.5 text-[11px] font-medium text-[#e4e4e7]">
            <span className="flex items-center gap-1.5">
              <Code2 className="h-3.5 w-3.5 text-[#34d399]" strokeWidth={1.6} />
              <span>LLM MCP Arguments</span>
            </span>
            <button
              type="button"
              onClick={() => void handleCopyJson('args', entry.arguments)}
              className="inline-flex h-6 items-center gap-1 rounded-[4px] px-1.5 text-[10px] font-mono-tabular text-[#a1a1aa] hover:bg-white/[0.06] hover:text-[#fafafa]"
            >
              {copiedKey === 'args' ? <Check className="h-3 w-3 text-[#34d399]" /> : <Copy className="h-3 w-3" />}
              <span>{copiedKey === 'args' ? 'Copied' : 'Copy JSON'}</span>
            </button>
          </div>
          <pre
            tabIndex={0}
            role="region"
            aria-label="LLM MCP arguments JSON"
            className="max-h-[220px] overflow-auto whitespace-pre-wrap break-words p-3 text-[11px] leading-relaxed text-[#d4d4d8] font-mono-tabular"
          >
            {JSON.stringify(entry.arguments, null, 2)}
          </pre>
        </div>

        <div
          className={
            isRejected
              ? 'flex flex-col overflow-hidden rounded-[6px] border border-white/[0.1] border-l-2 border-l-[#f87171] bg-[#09090b]'
              : 'flex flex-col overflow-hidden rounded-[6px] border border-white/[0.1] border-l-2 border-l-[#34d399] bg-[#09090b]'
          }
        >
          <div className="flex items-center justify-between gap-2 border-b border-white/[0.08] bg-[#111114] px-3 py-1.5 text-[11px] font-medium text-[#e4e4e7]">
            <span className="flex items-center gap-1.5">
              <ShieldAlert
                className={isRejected ? 'h-3.5 w-3.5 text-[#f87171]' : 'h-3.5 w-3.5 text-[#34d399]'}
                strokeWidth={1.6}
              />
              <span>{isRejected ? 'Contract Violation Detail' : 'Verification Verdict Detail'}</span>
            </span>
            <button
              type="button"
              onClick={() => void handleCopyJson('detail', entry.violation_detail)}
              className="inline-flex h-6 items-center gap-1 rounded-[4px] px-1.5 text-[10px] font-mono-tabular text-[#a1a1aa] hover:bg-white/[0.06] hover:text-[#fafafa]"
            >
              {copiedKey === 'detail' ? <Check className="h-3 w-3 text-[#34d399]" /> : <Copy className="h-3 w-3" />}
              <span>{copiedKey === 'detail' ? 'Copied' : 'Copy JSON'}</span>
            </button>
          </div>
          <pre
            tabIndex={0}
            role="region"
            aria-label={isRejected ? 'Contract violation detail JSON' : 'Verification verdict detail JSON'}
            className="max-h-[220px] overflow-auto whitespace-pre-wrap break-words p-3 text-[11px] leading-relaxed text-[#d4d4d8] font-mono-tabular"
          >
            {JSON.stringify(entry.violation_detail, null, 2)}
          </pre>
        </div>
      </div>
    </div>
  );
}
