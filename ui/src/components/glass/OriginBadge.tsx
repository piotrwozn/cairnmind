import type { ComponentType } from 'react';
import { AlertTriangle, UserCheck } from 'lucide-react';
import { CairnMark } from '@/components/glass/CairnMark';
import { cn } from '@/lib/utils';
import type { OriginCategory, OriginFilter, OriginMetadata } from '@/types/contracts';

function CairnMarkIcon({ className }: { className?: string; strokeWidth?: number }) {
  return <CairnMark mono size={10} className={className} />;
}

interface OriginBadgeProps {
  origin?: OriginMetadata | null;
  category?: OriginCategory;
  compact?: boolean;
  className?: string;
}

const ORIGIN_META: Record<
  OriginCategory,
  {
    label: string;
    shortLabel: string;
    classes: string;
    icon: ComponentType<{ className?: string; strokeWidth?: number }>;
    defaultTooltip: string;
  }
> = {
  ENGINE_VERIFIED: {
    label: 'ENGINE VERIFIED',
    shortLabel: 'ENGINE',
    classes: 'text-[#8fd08a] bg-[rgba(143,208,138,0.11)] border-[rgba(143,208,138,0.28)]',
    icon: CairnMarkIcon,
    defaultTooltip:
      'ENGINE VERIFIED: Hard proof verified directly by Cairnmind engine against SHA-256 hashes and verbatim quotes.',
  },
  HUMAN_REPO: {
    label: 'HUMAN / REPO',
    shortLabel: 'HUMAN',
    classes: 'text-[#87afd7] bg-[rgba(30,74,120,0.24)] border-[rgba(135,175,215,0.28)]',
    icon: UserCheck,
    defaultTooltip:
      'HUMAN / REPO: Authored manually by an engineer in UI or detected from repository files, GitHub PRs, or CI.',
  },
  MCP_DEGRADED: {
    label: 'MCP DEGRADED',
    shortLabel: 'DEGRADED',
    classes: 'text-[#f0cf87] bg-[rgba(240,207,135,0.11)] border-[rgba(240,207,135,0.32)]',
    icon: AlertTriangle,
    defaultTooltip:
      'MCP DEGRADED (origin_evidence: degraded): External agent write without archived conversation or direct engine verification. Review before trusting.',
  },
};

export function resolveOriginCategory(
  origin?: OriginMetadata | null,
  fallback?: OriginCategory,
): OriginCategory {
  if (origin?.category) return origin.category;
  if (origin?.origin_evidence === 'degraded') return 'MCP_DEGRADED';
  if (origin?.origin_evidence === 'human' || origin?.origin_evidence === 'repo_ci') return 'HUMAN_REPO';
  return fallback ?? 'ENGINE_VERIFIED';
}

export function matchesOriginFilter(
  origin: OriginMetadata | null | undefined,
  filter: OriginFilter,
): boolean {
  if (filter === 'ALL') return true;
  const cat = resolveOriginCategory(origin);
  if (filter === 'HUMAN') return cat === 'HUMAN_REPO';
  if (filter === 'DEGRADED') return cat === 'MCP_DEGRADED';
  // AGENT covers engine-verified agent writes and degraded MCP agent writes
  return cat === 'ENGINE_VERIFIED' || cat === 'MCP_DEGRADED';
}

/**
 * Unified Matte Swiss Industrial provenance badge (`ENGINE VERIFIED`, `HUMAN / REPO`, `MCP DEGRADED`).
 */
export function OriginBadge({ origin, category, compact = false, className }: OriginBadgeProps) {
  const resolved = category ?? resolveOriginCategory(origin);
  const spec = ORIGIN_META[resolved];
  const Icon = spec.icon;
  const tooltip = origin?.detail
    ? `${spec.label}${origin.source_label ? ` (${origin.source_label})` : ''}: ${origin.detail}`
    : spec.defaultTooltip;

  return (
    <span
      title={tooltip}
      className={cn(
        'inline-flex shrink-0 items-center gap-1 rounded-[4px] border px-1.5 py-0.5 text-[10px] leading-3.5 font-medium tracking-tight font-mono-tabular whitespace-nowrap',
        spec.classes,
        className,
      )}
    >
      <Icon className="h-2.5 w-2.5 shrink-0" strokeWidth={1.75} />
      <span>{compact ? spec.shortLabel : spec.label}</span>
    </span>
  );
}

interface OriginFilterBarProps {
  value: OriginFilter;
  onChange: (next: OriginFilter) => void;
  className?: string;
}

const FILTER_OPTIONS: Array<{ id: OriginFilter; label: string }> = [
  { id: 'ALL', label: 'All' },
  { id: 'HUMAN', label: 'Human' },
  { id: 'AGENT', label: 'Agent' },
  { id: 'DEGRADED', label: 'Degraded only' },
];

export function OriginFilterBar({ value, onChange, className }: OriginFilterBarProps) {
  return (
    <div
      role="group"
      aria-label="Filter by provenance origin"
      className={cn(
        'inline-flex items-center gap-0.5 rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#0b0e13] p-0.5',
        className,
      )}
    >
      {FILTER_OPTIONS.map((opt) => {
        const active = value === opt.id;
        return (
          <button
            key={opt.id}
            type="button"
            aria-pressed={active}
            onClick={() => onChange(opt.id)}
            className={cn(
              'rounded-[4px] px-2 py-0.5 text-[11px] font-medium transition-colors font-mono-tabular',
              active
                ? opt.id === 'DEGRADED'
                  ? 'border border-[rgba(240,207,135,0.32)] bg-[rgba(240,207,135,0.12)] text-[#f0cf87]'
                  : 'border border-[rgba(241,245,249,0.14)] bg-[#141820] text-[#f1f5f9]'
                : 'border border-transparent text-[#7b889a] hover:text-[#d8dee6]',
            )}
          >
            {opt.label}
          </button>
        );
      })}
    </div>
  );
}
