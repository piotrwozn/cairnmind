import type { ReactNode } from 'react';
import { cn } from '@/lib/utils';

export type BadgeTone = 'emerald' | 'amber' | 'rose' | 'sky' | 'zinc';

interface GlassBadgeProps {
  tone?: BadgeTone;
  children: ReactNode;
  className?: string;
  mono?: boolean;
  title?: string;
}

const TONE_CLASSES: Record<BadgeTone, string> = {
  emerald: 'text-[#34d399] bg-[rgba(52,211,153,0.10)] border-[rgba(52,211,153,0.28)]',
  amber: 'text-[#fbbf24] bg-[rgba(251,191,36,0.10)] border-[rgba(251,191,36,0.28)]',
  rose: 'text-[#f87171] bg-[rgba(248,113,113,0.10)] border-[rgba(248,113,113,0.30)]',
  sky: 'text-[#60a5fa] bg-[rgba(96,165,250,0.10)] border-[rgba(96,165,250,0.28)]',
  zinc: 'text-[#d4d4d8] bg-white/[0.04] border-white/[0.1]',
};

export function GlassBadge({
  tone = 'zinc',
  children,
  className,
  mono = true,
  title,
}: GlassBadgeProps) {
  return (
    <span
      title={title}
      className={cn(
        'inline-flex items-center gap-1.5 rounded-[4px] border px-1.5 py-0.5 text-[11px] leading-4 font-medium tracking-tight',
        mono && 'font-mono-tabular',
        TONE_CLASSES[tone],
        className,
      )}
    >
      {children}
    </span>
  );
}

export function statusToTone(status: string): BadgeTone {
  switch (status.toUpperCase()) {
    case 'VERIFIED':
    case 'SYNCED':
    case 'PASS':
    case 'ACCEPTED':
    case 'MATCH':
    case 'DONE':
    case 'OK':
      return 'emerald';
    case 'STALE':
    case 'OUTDATED_ACK':
    case 'STALE_CODE':
    case 'FILE_DRIFT_QUOTE_INTACT':
    case 'NEEDS_TEST':
    case 'NEEDS_REVIEW':
    case 'MISSING':
      return 'amber';
    case 'REJECTED':
    case 'CONFLICT':
    case 'FAIL':
    case 'QUOTE_MUTATED':
    case 'FILE_MISSING':
    case 'BLOCKED':
      return 'rose';
    case 'ACTIVE':
    case 'IN_PROGRESS':
      return 'sky';
    default:
      return 'zinc';
  }
}
