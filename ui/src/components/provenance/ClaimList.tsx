import { useMemo, useState } from 'react';
import { FileCode2, RefreshCw, Search } from 'lucide-react';
import { GlassBadge, statusToTone } from '@/components/glass/GlassBadge';
import { matchesOriginFilter, OriginBadge, OriginFilterBar } from '@/components/glass/OriginBadge';
import { StatusPulseHighlight } from '@/components/glass/StatusPulse';
import { cn, formatShortTime, shortHash } from '@/lib/utils';
import type { EvidenceClaim, OriginFilter } from '@/types/contracts';

type ProvenanceFilter = 'ALL' | 'VERIFIED' | 'STALE';

interface ClaimListProps {
  claims: EvidenceClaim[];
  selectedClaimId: string | null;
  onSelectClaim: (claim: EvidenceClaim) => void;
  onlyStaleAndConflicts: boolean;
  stalePulseIds: ReadonlySet<string>;
  onReverify: () => void;
  reverifying: boolean;
  writable?: boolean;
  readOnlyReason?: string | null;
  originFilter: OriginFilter;
  onChangeOriginFilter: (filter: OriginFilter) => void;
}

const TABS: ProvenanceFilter[] = ['ALL', 'VERIFIED', 'STALE'];

export function ClaimList({
  claims,
  selectedClaimId,
  onSelectClaim,
  onlyStaleAndConflicts,
  stalePulseIds,
  onReverify,
  reverifying,
  writable = true,
  readOnlyReason,
  originFilter,
  onChangeOriginFilter,
}: ClaimListProps) {
  const [filter, setFilter] = useState<ProvenanceFilter>('ALL');
  const [search, setSearch] = useState('');

  const effectiveFilter: ProvenanceFilter = onlyStaleAndConflicts ? 'STALE' : filter;

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    return claims.filter((claim) => {
      if (effectiveFilter === 'VERIFIED' && claim.provenance_status !== 'VERIFIED') return false;
      if (effectiveFilter === 'STALE' && claim.provenance_status === 'VERIFIED') return false;
      if (!matchesOriginFilter(claim.origin, originFilter)) return false;
      if (!q) return true;
      return (
        claim.key.toLowerCase().includes(q) ||
        claim.title.toLowerCase().includes(q) ||
        claim.source_path.toLowerCase().includes(q) ||
        claim.verbatim_quote.toLowerCase().includes(q) ||
        claim.recorded_sha256.toLowerCase().includes(q)
      );
    });
  }, [claims, effectiveFilter, originFilter, search]);

  return (
    <div className="flex h-full min-h-0 flex-col overflow-hidden">
      {/* Header + Underline Tabs (Linear / Webflow pattern) */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-white/[0.08] px-4 py-3">
        <div className="flex flex-wrap items-center gap-4">
          <h2 className="text-[14px] font-semibold tracking-tight text-[#fafafa]">
            Provenance &amp; Quotes
          </h2>

          <div
            role="group"
            aria-label="Filter claims by provenance status"
            className="flex items-center gap-1"
          >
            {TABS.map((tab) => {
              const active = effectiveFilter === tab;
              return (
                <button
                  key={tab}
                  type="button"
                  aria-pressed={active}
                  disabled={onlyStaleAndConflicts && tab !== 'STALE'}
                  onClick={() => setFilter(tab)}
                  className={cn(
                    'relative border-b-2 px-2.5 py-1 text-[11px] font-medium transition-colors font-mono-tabular',
                    active
                      ? 'border-[#34d399] text-[#fafafa]'
                      : 'border-transparent text-[#8e8e98] hover:text-[#e4e4e7]',
                    onlyStaleAndConflicts && tab !== 'STALE' && 'cursor-not-allowed opacity-40',
                  )}
                >
                  {tab}
                </button>
              );
            })}
          </div>

          <OriginFilterBar value={originFilter} onChange={onChangeOriginFilter} />
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="relative min-w-0">
            <Search
              className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[#8e8e98]"
              strokeWidth={1.6}
            />
            <input
              type="text"
              aria-label="Filter claims, paths, and quotes"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Filter claims, paths, or quotes..."
              className="h-7 w-56 sm:w-64 rounded-[5px] border border-white/[0.08] bg-[#111114] pl-8 pr-2.5 text-xs text-[#fafafa] placeholder:text-[#8e8e98] focus:border-[#34d399]"
            />
          </div>

          <button
            type="button"
            disabled={reverifying || !writable}
            title={!writable ? readOnlyReason || 'Read-only mode enabled' : 'Re-verify hashes on disk'}
            onClick={onReverify}
            className="flex h-7 items-center gap-1.5 rounded-[5px] bg-[#fafafa] px-2.5 text-xs font-medium text-[#09090b] transition-colors hover:bg-[#e4e4e7] disabled:cursor-not-allowed disabled:opacity-45"
          >
            <RefreshCw className={cn('h-3.5 w-3.5', reverifying && 'animate-spin')} strokeWidth={1.8} />
            <span>Re-verify</span>
          </button>
        </div>
      </div>

      {/* Full-bleed hairline list (zero floating card boxes) */}
      <div className="min-h-0 flex-1 overflow-y-auto">
        {filtered.length === 0 ? (
          <div className="flex h-40 items-center justify-center text-xs text-[#8e8e98] font-mono-tabular">
            No claims match the active provenance filter.
          </div>
        ) : (
          <div className="divide-y divide-white/[0.06]">
            {filtered.map((claim) => {
              const isSelected = claim.id === selectedClaimId;
              const pulsing = stalePulseIds.has(claim.id);
              const matched = claim.recorded_sha256 === claim.current_disk_sha256;
              return (
                <StatusPulseHighlight key={claim.id} active={pulsing} tone="amber">
                  <button
                    type="button"
                    aria-pressed={isSelected}
                    onClick={() => onSelectClaim(claim)}
                    className={cn(
                      'flex w-full flex-col gap-2 px-5 py-3.5 text-left transition-colors duration-150',
                      isSelected
                        ? 'bg-[rgba(52,211,153,0.08)] shadow-[inset_2px_0_0_#34d399] forced-colors:outline forced-colors:outline-2 forced-colors:-outline-offset-2 forced-colors:outline-[Highlight]'
                        : 'hover:bg-[#131317]',
                    )}
                  >
                    <span className="flex flex-wrap items-start justify-between gap-2">
                      <span className="block min-w-0 flex-1">
                        <span className="flex flex-wrap items-center gap-2">
                          <span className="text-[10px] font-medium uppercase tracking-wider text-[#8e8e98] font-mono-tabular">
                            {claim.kind}
                          </span>
                          <OriginBadge origin={claim.origin} compact />
                          <span className="truncate text-xs font-medium text-[#a1a1aa] font-mono-tabular">
                            {claim.key}
                          </span>
                        </span>
                        <span className="mt-1 block truncate text-[13px] font-medium text-[#fafafa]">
                          {claim.title}
                        </span>
                      </span>

                      <span className="flex shrink-0 items-center gap-1.5">
                        <GlassBadge tone={statusToTone(claim.drift_kind)}>
                          {claim.drift_kind}
                        </GlassBadge>
                        <GlassBadge tone={statusToTone(claim.provenance_status)}>
                          {claim.provenance_status}
                        </GlassBadge>
                      </span>
                    </span>

                    {claim.verbatim_quote && (
                      <span
                        className={cn(
                          'block truncate border-l-2 pl-2.5 text-[11px] font-mono-tabular',
                          claim.provenance_status === 'VERIFIED'
                            ? 'border-[#34d399]/60 text-[#d4d4d8]'
                            : 'border-[#fbbf24]/70 text-[#fbbf24]',
                        )}
                      >
                        {claim.verbatim_quote}
                      </span>
                    )}

                    <span className="flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono-tabular text-[#8e8e98]">
                      <span className="flex min-w-0 items-center gap-1.5">
                        <FileCode2 className="h-3.5 w-3.5 shrink-0 text-[#8e8e98]" strokeWidth={1.5} />
                        <span className="truncate text-[#a1a1aa]">
                          {claim.source_path || 'unscoped'}:L{claim.line_start}-{claim.line_end}
                        </span>
                      </span>
                      <span className="shrink-0">
                        rec:{shortHash(claim.recorded_sha256, 7)} · disk:
                        <span className={matched ? 'text-[#34d399]' : 'text-[#fbbf24]'}>
                          {shortHash(claim.current_disk_sha256, 7)}
                        </span>{' '}
                        · {formatShortTime(claim.updated_at)}
                      </span>
                    </span>
                  </button>
                </StatusPulseHighlight>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
