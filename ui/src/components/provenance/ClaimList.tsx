import { useMemo, useState } from 'react';
import { motion } from 'framer-motion';
import { FileCode2, RefreshCw, Search } from 'lucide-react';
import { GlassBadge, statusToTone } from '@/components/glass/GlassBadge';
import { matchesOriginFilter, OriginBadge, OriginFilterBar } from '@/components/glass/OriginBadge';
import { StatusPulseHighlight } from '@/components/glass/StatusPulse';
import { cn, formatShortTime, shortHash, SPRING_PHYSICS } from '@/lib/utils';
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
      {/* Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[rgba(241,245,249,0.07)] px-3 py-2">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="text-xs font-semibold text-[#f1f5f9]">Provenance &amp; Quotes</h2>
          <div
            role="group"
            aria-label="Filter claims by provenance status"
            className="flex items-center gap-1 rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#0b0e13] p-0.5"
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
                    'relative rounded-[4px] px-2.5 py-1 text-[11px] font-medium transition-colors font-mono-tabular',
                    active ? 'text-[#f1f5f9]' : 'text-[#7b889a] hover:text-[#d8dee6]',
                    onlyStaleAndConflicts && tab !== 'STALE' && 'opacity-40 cursor-not-allowed',
                  )}
                >
                  {active && (
                    <motion.span
                      layoutId="active-tab-indicator"
                      transition={SPRING_PHYSICS}
                      className="pointer-events-none absolute inset-0 rounded-[4px] border border-[rgba(241,245,249,0.14)] bg-[#141820] forced-colors:outline forced-colors:outline-2 forced-colors:-outline-offset-2 forced-colors:outline-[Highlight]"
                    />
                  )}
                  <span className="relative z-10">{tab}</span>
                </button>
              );
            })}
          </div>

          <OriginFilterBar value={originFilter} onChange={onChangeOriginFilter} />
        </div>

        <div className="flex items-center gap-2">
          <div className="relative">
            <Search
              className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[#7b889a]"
              strokeWidth={1.5}
            />
            <input
              type="text"
              aria-label="Filter claims, paths, and quotes"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Filter claims, paths, quotes..."
              className="h-7 w-48 rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#0b0e13] pl-7 pr-2 text-xs text-[#f1f5f9] placeholder:text-[#7b889a] focus:border-[rgba(135,175,215,0.45)]"
            />
          </div>

          <button
            type="button"
            disabled={reverifying || !writable}
            title={!writable ? readOnlyReason || 'Read-only mode enabled' : 'Re-verify hashes on disk'}
            onClick={onReverify}
            className="flex h-7 items-center gap-1.5 rounded-[5px] border border-[rgba(135,175,215,0.28)] bg-[rgba(30,74,120,0.24)] px-2.5 text-xs font-medium text-[#87afd7] transition-colors hover:bg-[rgba(30,74,120,0.4)] hover:text-[#f1f5f9] disabled:cursor-not-allowed disabled:opacity-45"
          >
            <RefreshCw className={cn('h-3.5 w-3.5', reverifying && 'animate-spin')} strokeWidth={1.5} />
            <span>Re-verify</span>
          </button>
        </div>
      </div>

      {/* Master List */}
      <div className="min-h-0 flex-1 overflow-y-auto p-2">
        {filtered.length === 0 ? (
          <div className="flex h-40 items-center justify-center text-xs text-[#7b889a] font-mono-tabular">
            No claims match the active provenance filter.
          </div>
        ) : (
          <div className="flex flex-col gap-1">
            {filtered.map((claim) => {
              const isSelected = claim.id === selectedClaimId;
              const pulsing = stalePulseIds.has(claim.id);
              return (
                <StatusPulseHighlight key={claim.id} active={pulsing} tone="amber" className="rounded-[5px]">
                  <button
                    type="button"
                    aria-pressed={isSelected}
                    onClick={() => onSelectClaim(claim)}
                    className={cn(
                      'flex w-full flex-col gap-1.5 rounded-[5px] border p-2.5 text-left transition-colors duration-150',
                      isSelected
                        ? 'border-[rgba(135,175,215,0.45)] bg-[rgba(30,74,120,0.22)] forced-colors:outline forced-colors:outline-2 forced-colors:-outline-offset-2 forced-colors:outline-[Highlight]'
                        : 'border-[rgba(241,245,249,0.08)] bg-[#0b0e13] hover:bg-[#141820]',
                    )}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <GlassBadge tone="zinc">{claim.kind.toUpperCase()}</GlassBadge>
                          <OriginBadge origin={claim.origin} compact />
                          <span className="truncate text-xs font-semibold text-[#f1f5f9] font-mono-tabular">
                            {claim.key}
                          </span>
                        </div>
                        <p className="mt-1 truncate text-xs text-[#d8dee6]">{claim.title}</p>
                      </div>

                      <div className="flex shrink-0 items-center gap-1.5">
                        <GlassBadge tone={statusToTone(claim.drift_kind)}>
                          {claim.drift_kind}
                        </GlassBadge>
                        <GlassBadge tone={statusToTone(claim.provenance_status)}>
                          {claim.provenance_status}
                        </GlassBadge>
                      </div>
                    </div>

                    <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono-tabular text-[#7b889a]">
                      <span className="flex min-w-0 items-center gap-1.5">
                        <FileCode2 className="h-3.5 w-3.5 shrink-0 text-[#7b889a]" strokeWidth={1.5} />
                        <span className="truncate text-[#8b98a9]">
                          {claim.source_path || 'unscoped'}:L{claim.line_start}-{claim.line_end}
                        </span>
                      </span>
                      <span className="shrink-0">
                        rec:{shortHash(claim.recorded_sha256, 7)} · disk:
                        <span
                          className={
                            claim.recorded_sha256 === claim.current_disk_sha256
                              ? 'text-[#8fd08a]'
                              : 'text-[#f0cf87]'
                          }
                        >
                          {shortHash(claim.current_disk_sha256, 7)}
                        </span>{' '}
                        · {formatShortTime(claim.updated_at)}
                      </span>
                    </div>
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
