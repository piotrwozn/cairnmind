import { AlertTriangle, CheckCircle2, FileX2, Hash, ShieldAlert } from 'lucide-react';
import { GlassBadge, statusToTone } from '@/components/glass/GlassBadge';
import { shortHash } from '@/lib/utils';
import type { DriftKind } from '@/types/contracts';

interface HashComparisonBarProps {
  recordedSha256: string;
  currentDiskSha256: string;
  driftKind: DriftKind;
}

function driftSummary(driftKind: DriftKind): { text: string; icon: typeof CheckCircle2 } {
  switch (driftKind) {
    case 'MATCH':
      return { text: 'File SHA-256 matches recorded snapshot and verbatim quote verified.', icon: CheckCircle2 };
    case 'FILE_DRIFT_QUOTE_INTACT':
      return {
        text: 'File hash drifted since capture, but the exact verbatim quote still exists on disk.',
        icon: AlertTriangle,
      };
    case 'QUOTE_MUTATED':
      return {
        text: 'File hash drifted AND the verbatim quote was mutated or deleted on disk.',
        icon: ShieldAlert,
      };
    case 'FILE_MISSING':
      return { text: 'Cited source file no longer exists on disk.', icon: FileX2 };
  }
}

export function HashComparisonBar({
  recordedSha256,
  currentDiskSha256,
  driftKind,
}: HashComparisonBarProps) {
  const { text, icon: Icon } = driftSummary(driftKind);
  const matched = Boolean(recordedSha256 && currentDiskSha256 && recordedSha256 === currentDiskSha256);

  return (
    <div className="flex flex-col gap-2 border-b border-white/[0.06] pb-3.5">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 text-[11px] font-medium text-[#a1a1aa]">
          <Hash className="h-3.5 w-3.5 text-[#8e8e98]" strokeWidth={1.6} />
          <span>SHA-256 Fingerprint</span>
        </div>
        <GlassBadge tone={statusToTone(driftKind)}>{driftKind}</GlassBadge>
      </div>

      <div className="prop-list font-mono-tabular">
        <div className="prop-row">
          <span className="text-[11px] text-[#8e8e98]">recorded_sha256</span>
          <span className="truncate text-[11px] text-[#d4d4d8]" title={recordedSha256}>
            {shortHash(recordedSha256, 16)}
          </span>
        </div>
        <div className="prop-row">
          <span className="text-[11px] text-[#8e8e98]">current_disk_sha256</span>
          <span
            className={matched ? 'truncate text-[11px] text-[#34d399]' : 'truncate text-[11px] text-[#fbbf24]'}
            title={currentDiskSha256}
          >
            {shortHash(currentDiskSha256, 16)}
          </span>
        </div>
      </div>

      <div className="flex items-start gap-1.5 text-[11px] text-[#a1a1aa]">
        <Icon
          className={
            driftKind === 'MATCH'
              ? 'mt-0.5 h-3.5 w-3.5 shrink-0 text-[#34d399]'
              : driftKind === 'FILE_DRIFT_QUOTE_INTACT'
                ? 'mt-0.5 h-3.5 w-3.5 shrink-0 text-[#fbbf24]'
                : 'mt-0.5 h-3.5 w-3.5 shrink-0 text-[#f87171]'
          }
          strokeWidth={1.6}
        />
        <span>{text}</span>
      </div>
    </div>
  );
}
