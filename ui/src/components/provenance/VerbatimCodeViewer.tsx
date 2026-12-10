import { useQuery } from '@tanstack/react-query';
import { AlertCircle, FileCode2, Loader2 } from 'lucide-react';
import { HashComparisonBar } from '@/components/provenance/HashComparisonBar';
import { fetchFileContext } from '@/api/client';
import { cn } from '@/lib/utils';
import type { EvidenceClaim } from '@/types/contracts';

interface VerbatimCodeViewerProps {
  claim: EvidenceClaim;
}

export function VerbatimCodeViewer({ claim }: VerbatimCodeViewerProps) {
  const lineStart = Math.max(1, claim.line_start - 4);
  const lineEnd = Math.max(claim.line_end + 4, lineStart + 18);

  const { data, isLoading, error } = useQuery({
    queryKey: ['ui-file-context', claim.id, claim.source_path, lineStart, lineEnd],
    queryFn: () => fetchFileContext(claim.source_path, lineStart, lineEnd, claim.id),
    enabled: Boolean(claim.source_path),
    staleTime: 10_000,
  });

  const highlightedRange: [number, number] | null = (() => {
    const lines = data?.lines;
    if (!claim.verbatim_quote || !lines?.length) return null;
    const joined = lines.map((l) => l.text).join('\n');
    const normalizedQuote = claim.verbatim_quote.replace(/\r\n/g, '\n');
    const idx = joined.indexOf(normalizedQuote);
    if (idx >= 0) {
      const startOffset = joined.slice(0, idx).split('\n').length - 1;
      const lineSpan = normalizedQuote.split('\n').length;
      const firstLine = lines[startOffset]?.number ?? claim.line_start;
      return [firstLine, firstLine + lineSpan - 1];
    }
    if (claim.drift_kind === 'QUOTE_MUTATED') {
      return [claim.line_start, claim.line_end];
    }
    return null;
  })();

  const lineMatchesQuote = (lineNo: number): boolean => {
    if (!highlightedRange) return false;
    return lineNo >= highlightedRange[0] && lineNo <= highlightedRange[1];
  };

  return (
    <div className="flex flex-col gap-3">
      <HashComparisonBar
        recordedSha256={claim.recorded_sha256}
        currentDiskSha256={data?.current_disk_sha256 ?? claim.current_disk_sha256}
        driftKind={claim.drift_kind}
      />

      {/* Stored Verbatim Quote */}
      <div className="space-y-1.5">
        <div className="flex items-center justify-between text-[11px] font-mono-tabular">
          <span className="text-[#a1a1aa]">Stored Verbatim Quote</span>
          <span className="text-[#8e8e98]">
            L{claim.line_start}-L{claim.line_end}
          </span>
        </div>
        <pre
          tabIndex={0}
          role="region"
          aria-label="Stored verbatim quote"
          className={cn(
            'overflow-x-auto break-words rounded-[6px] border p-2.5 text-[11px] leading-relaxed font-mono-tabular whitespace-pre-wrap',
            claim.drift_kind === 'MATCH' &&
              'border-[rgba(52,211,153,0.28)] bg-[rgba(52,211,153,0.07)] text-[#34d399]',
            claim.drift_kind === 'FILE_DRIFT_QUOTE_INTACT' &&
              'border-[rgba(251,191,36,0.28)] bg-[rgba(251,191,36,0.07)] text-[#fbbf24]',
            (claim.drift_kind === 'QUOTE_MUTATED' || claim.drift_kind === 'FILE_MISSING') &&
              'border-[rgba(248,113,113,0.3)] bg-[rgba(248,113,113,0.07)] text-[#f87171]',
          )}
        >
          {claim.verbatim_quote || '(No verbatim quote stored on this claim)'}
        </pre>
      </div>

      {/* Live Disk Code Snippet (Cursor / Devin style guttered code frame) */}
      <div className="flex flex-col overflow-hidden rounded-[6px] border border-white/[0.1] bg-[#09090b]">
        <div className="flex items-center justify-between border-b border-white/[0.08] bg-[#111114] px-3 py-1.5 text-[11px] font-mono-tabular">
          <span className="flex min-w-0 items-center gap-1.5 text-[#e4e4e7]">
            <FileCode2 className="h-3.5 w-3.5 shrink-0 text-[#34d399]" strokeWidth={1.6} />
            <span className="truncate">{claim.source_path || 'No file path'}</span>
          </span>
          {data && (
            <span className="shrink-0 text-[#8e8e98]">
              L{data.line_start}-{data.line_end} / {data.total_lines}
            </span>
          )}
        </div>

        {!claim.source_path ? (
          <div className="p-3 text-xs text-[#8e8e98] font-mono-tabular">
            This claim is not backed by a repository file path.
          </div>
        ) : isLoading ? (
          <div className="flex items-center justify-center gap-2 p-6 text-xs text-[#a1a1aa] font-mono-tabular">
            <Loader2 className="h-3.5 w-3.5 animate-spin text-[#34d399]" strokeWidth={1.6} />
            <span>Loading disk snippet...</span>
          </div>
        ) : error ? (
          <div className="flex items-center gap-2 p-3 text-xs text-[#f87171] font-mono-tabular">
            <AlertCircle className="h-4 w-4 shrink-0" strokeWidth={1.6} />
            <span>{error instanceof Error ? error.message : 'Unable to read file context'}</span>
          </div>
        ) : (
          <div
            tabIndex={0}
            role="region"
            aria-label="Live disk code snippet"
            className="max-h-[320px] overflow-auto py-2 pr-3 font-mono-tabular text-[11px] leading-5"
          >
            {(data?.lines ?? []).map((line) => {
              const highlighted = lineMatchesQuote(line.number);
              return (
                <div
                  key={line.number}
                  className={cn(
                    'flex px-2.5 pr-4',
                    highlighted &&
                      claim.drift_kind === 'MATCH' &&
                      'border-l-2 border-[#34d399] bg-[rgba(52,211,153,0.1)]',
                    highlighted &&
                      claim.drift_kind === 'FILE_DRIFT_QUOTE_INTACT' &&
                      'border-l-2 border-[#fbbf24] bg-[rgba(251,191,36,0.1)]',
                    highlighted &&
                      claim.drift_kind === 'QUOTE_MUTATED' &&
                      'border-l-2 border-[#f87171] bg-[rgba(248,113,113,0.1)]',
                    !highlighted && 'border-l-2 border-transparent',
                  )}
                >
                  <span className="w-9 shrink-0 select-none pr-3 text-right text-[#8e8e98]">
                    {line.number}
                  </span>
                  <span
                    className={cn(
                      'min-w-0 flex-1 whitespace-pre-wrap break-words pr-2',
                      highlighted ? 'text-[#fafafa]' : 'text-[#a1a1aa]',
                    )}
                  >
                    {line.text || ' '}
                  </span>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
