import type { ReactNode } from 'react';
import { cn } from '@/lib/utils';

export type BadgeTone = 'emerald' | 'amber' | 'rose' | 'sky' | 'zinc';

interface GlassBadgeProps {
  tone?: BadgeTone;
  children: ReactNode;
  className?: string;
  mono?: boolean;
}

const TONE_CLASSES: Record<BadgeTone, string> = {
  emerald: 'text-[#8fd08a] bg-[rgba(143,208,138,0.11)] border-[rgba(143,208,138,0.28)]',
  amber: 'text-[#f0cf87] bg-[rgba(240,207,135,0.11)] border-[rgba(240,207,135,0.28)]',
  rose: 'text-[#f47067] bg-[rgba(244,112,103,0.11)] border-[rgba(244,112,103,0.30)]',
  sky: 'text-[#87afd7] bg-[rgba(30,74,120,0.24)] border-[rgba(135,175,215,0.28)]',
  zinc: 'text-[#d8dee6] bg-[rgba(241,245,249,0.04)] border-[rgba(241,245,249,0.08)]',
};

export function GlassBadge({
  tone = 'zinc',
  children,
  className,
  mono = true,
}: GlassBadgeProps) {
  return (
    <span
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
