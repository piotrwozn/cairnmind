import { useEffect, useState } from 'react';
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  ClipboardCopy,
  Download,
  Loader2,
  ShieldAlert,
  X,
} from 'lucide-react';
import { exportTeamSnapshot } from '@/api/client';
import { CairnMark } from '@/components/glass/CairnMark';
import { GlassBadge } from '@/components/glass/GlassBadge';
import { ModalDialog } from '@/components/glass/ModalDialog';
import { shortHash } from '@/lib/utils';
import type { ExportSnapshotResponse } from '@/types/contracts';

interface ExportSnapshotModalProps {
  open: boolean;
  writable: boolean;
  readOnlyReason?: string | null;
  onClose: () => void;
}

export function ExportSnapshotModal({
  open,
  writable,
  readOnlyReason,
  onClose,
}: ExportSnapshotModalProps) {
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<ExportSnapshotResponse | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  const runExport = async (preview: boolean) => {
    setLoading(true);
    setErrorMsg(null);
    try {
      const res = await exportTeamSnapshot(preview);
      setResult(res);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : 'Export failed');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (open) {
      // Always start with a safe dry-run preview so redaction gate runs immediately even in read-only mode.
      void runExport(true);
    }
  }, [open]);

  const handleCopyJson = async () => {
    if (!result) return;
    try {
      await navigator.clipboard.writeText(JSON.stringify(result.payload_preview, null, 2));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // ignore clipboard restrictions
    }
  };

  const handleDownload = () => {
    if (!result) return;
    const blob = new Blob([JSON.stringify(result.payload_preview, null, 2)], {
      type: 'application/json',
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = result.artifact_filename;
    a.click();
    URL.revokeObjectURL(url);
  };

  return (
    <ModalDialog
      open={open}
      onClose={onClose}
      labelledBy="export-modal-title"
      className="max-w-[660px]"
    >
      <div className="flex h-11 shrink-0 items-center justify-between border-b border-[rgba(241,245,249,0.08)] px-4">
        <div className="flex items-center gap-2">
          <CairnMark size={16} className="shrink-0" />
          <h2 id="export-modal-title" className="text-xs font-semibold text-[#f1f5f9]">
            Export Safe Snapshot (team)
          </h2>
          {result && (
            <GlassBadge
              tone={
                result.redaction_gate.status === 'PASS'
                  ? 'emerald'
                  : result.redaction_gate.status === 'REDACTED'
                    ? 'amber'
                    : 'rose'
              }
            >
              REDACTION GATE: {result.redaction_gate.status}
            </GlassBadge>
          )}
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close export modal"
          title="Close (Esc)"
          className="flex h-6 w-6 items-center justify-center rounded-[4px] text-[#8b98a9] transition-colors hover:bg-[rgba(241,245,249,0.08)] hover:text-[#f1f5f9]"
        >
          <X className="h-4 w-4" strokeWidth={1.5} />
        </button>
      </div>

      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-4">
        {errorMsg && (
          <div
            role="alert"
            className="rounded-[5px] border border-[rgba(244,112,103,0.3)] bg-[rgba(244,112,103,0.1)] px-3 py-1.5 text-xs text-[#f47067]"
          >
            {errorMsg}
          </div>
        )}

        {loading && !result ? (
          <div className="flex h-44 items-center justify-center gap-2 text-xs text-[#8b98a9] font-mono-tabular">
            <Loader2 className="h-4 w-4 animate-spin text-[#87afd7]" strokeWidth={1.5} />
            <span>Running redaction gate &amp; assembling safe team snapshot…</span>
          </div>
        ) : result ? (
          <>
            {/* Redaction Gate + Summary */}
            <div className="spec-ledger grid-cols-2 text-center font-mono-tabular sm:grid-cols-5">
              <div className="spec-cell">
                <div className="text-base font-semibold text-[#8fd08a]">
                  {result.summary.confirmed_records}
                </div>
                <div className="text-[10px] text-[#8b98a9]">Confirmed</div>
              </div>
              <div className="spec-cell">
                <div className="text-base font-semibold text-[#87afd7]">
                  {result.summary.plans_included}
                </div>
                <div className="text-[10px] text-[#8b98a9]">Plans</div>
              </div>
              <div className="spec-cell">
                <div className="text-base font-semibold text-[#d8dee6]">
                  {result.summary.held_proposed}
                </div>
                <div className="text-[10px] text-[#7b889a]">Held Proposed</div>
              </div>
              <div className="spec-cell">
                <div className="text-base font-semibold text-[#f0cf87]">
                  {result.summary.held_degraded}
                </div>
                <div className="text-[10px] text-[#8b98a9]">Held Degraded</div>
              </div>
              <div className="spec-cell">
                <div className="text-base font-semibold text-[#d8dee6]">
                  {result.redaction_gate.secrets_redacted}
                </div>
                <div className="text-[10px] text-[#7b889a]">Redacted</div>
              </div>
            </div>

            {(() => {
              const gateStatus = result.redaction_gate.status;
              const bannerTone =
                gateStatus === 'PASS'
                  ? 'border-[rgba(143,208,138,0.24)] bg-[rgba(143,208,138,0.06)] text-[#8fd08a]'
                  : gateStatus === 'REDACTED'
                    ? 'border-[rgba(240,207,135,0.28)] bg-[rgba(240,207,135,0.08)] text-[#f0cf87]'
                    : 'border-[rgba(244,112,103,0.3)] bg-[rgba(244,112,103,0.1)] text-[#f47067]';
              return (
                <div
                  className={`flex flex-wrap items-center justify-between gap-2 rounded-[5px] border px-3 py-2 text-[11px] font-mono-tabular ${bannerTone}`}
                >
                  <span className="flex items-center gap-1.5">
                    {gateStatus === 'PASS' ? (
                      <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-[#8fd08a]" strokeWidth={1.5} />
                    ) : gateStatus === 'REDACTED' ? (
                      <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-[#f0cf87]" strokeWidth={1.5} />
                    ) : (
                      <ShieldAlert className="h-3.5 w-3.5 shrink-0 text-[#f47067]" strokeWidth={1.5} />
                    )}
                    <span>
                      Scanned {result.redaction_gate.secrets_scanned} secret rules ·{' '}
                      {result.summary.excluded_transcripts} private transcripts excluded
                    </span>
                  </span>
                  <span className="text-[#8b98a9]">sha256:{shortHash(result.snapshot_sha256, 12)}</span>
                </div>
              );
            })()}

            {result.redaction_gate.findings.length > 0 && (
              <div className="rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#101318] p-2.5 text-[11px] font-mono-tabular">
                <div className="mb-1.5 text-[10px] font-semibold uppercase tracking-wider text-[#8b98a9]">
                  Redaction Gate Findings ({result.redaction_gate.findings.length})
                </div>
                <ul className="space-y-1">
                  {result.redaction_gate.findings.map((finding, idx) => (
                    <li
                      key={`${finding.rule}-${finding.location}-${idx}`}
                      className="flex flex-wrap items-center justify-between gap-2 text-[#d8dee6]"
                    >
                      <span className="min-w-0 truncate">
                        <span className="font-medium text-[#f1f5f9]">{finding.rule}</span>
                        {' · '}
                        <span className="text-[#8b98a9]">{finding.location}</span>
                      </span>
                      <GlassBadge
                        tone={finding.action.toUpperCase() === 'BLOCK' ? 'rose' : 'amber'}
                      >
                        {finding.action}
                      </GlassBadge>
                    </li>
                  ))}
                </ul>
              </div>
            )}

            <div className="flex flex-col overflow-hidden rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#0b0e13]">
              <div className="flex items-center justify-between border-b border-[rgba(241,245,249,0.07)] bg-[#101318] px-3 py-1.5 text-[11px] font-mono-tabular text-[#8b98a9]">
                <span>{result.artifact_filename}</span>
                <span>{result.preview ? 'DRY-RUN PREVIEW' : 'EXPORTED'}</span>
              </div>
              <pre
                tabIndex={0}
                role="region"
                aria-label="Export snapshot payload JSON preview"
                className="max-h-60 overflow-auto p-3 text-[11px] leading-relaxed text-[#d8dee6] font-mono-tabular"
              >
                {JSON.stringify(result.payload_preview, null, 2)}
              </pre>
            </div>
          </>
        ) : null}
      </div>

      <div className="flex min-h-12 shrink-0 flex-wrap items-center justify-between gap-2 border-t border-[rgba(241,245,249,0.08)] bg-[#0b0e13] px-4 py-2">
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            disabled={!result}
            onClick={() => void handleCopyJson()}
            className="flex h-7 items-center gap-1.5 rounded-[5px] border border-[rgba(241,245,249,0.12)] bg-[#141820] px-2.5 text-xs text-[#d8dee6] transition-colors hover:border-[rgba(241,245,249,0.2)] hover:text-[#f1f5f9] disabled:opacity-40"
          >
            {copied ? (
              <Check className="h-3.5 w-3.5 text-[#8fd08a]" strokeWidth={1.5} />
            ) : (
              <ClipboardCopy className="h-3.5 w-3.5 text-[#8b98a9]" strokeWidth={1.5} />
            )}
            <span>{copied ? 'Copied JSON' : 'Copy JSON'}</span>
          </button>
          <button
            type="button"
            disabled={!result}
            onClick={handleDownload}
            className="flex h-7 items-center gap-1.5 rounded-[5px] border border-[rgba(241,245,249,0.12)] bg-[#141820] px-2.5 text-xs text-[#d8dee6] transition-colors hover:border-[rgba(241,245,249,0.2)] hover:text-[#f1f5f9] disabled:opacity-40"
          >
            <Download className="h-3.5 w-3.5 text-[#87afd7]" strokeWidth={1.5} />
            <span>Download .json</span>
          </button>
        </div>

        <button
          type="button"
          disabled={!writable || loading || result?.redaction_gate.status === 'BLOCKED'}
          title={
            result?.redaction_gate.status === 'BLOCKED'
              ? 'Export blocked by redaction gate findings'
              : writable
                ? 'Finalize team export snapshot'
                : readOnlyReason || 'Read-only mode: preview & download only'
          }
          onClick={() => void runExport(false)}
          className="flex h-7 items-center gap-1.5 rounded-[5px] border border-[rgba(143,208,138,0.35)] bg-[rgba(143,208,138,0.14)] px-3 text-xs font-medium text-[#8fd08a] transition-colors hover:bg-[rgba(143,208,138,0.24)] hover:text-[#f1f5f9] disabled:cursor-not-allowed disabled:opacity-40"
        >
          {loading && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
          <span>Commit Safe Team Export</span>
        </button>
      </div>
    </ModalDialog>
  );
}
