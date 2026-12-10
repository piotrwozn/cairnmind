import { useMemo } from 'react';
import {
  createColumnHelper,
  flexRender,
  getCoreRowModel,
  useReactTable,
} from '@tanstack/react-table';
import { motion } from 'framer-motion';
import { CheckCircle2, ShieldAlert, XCircle } from 'lucide-react';
import { GlassBadge, statusToTone } from '@/components/glass/GlassBadge';
import { matchesOriginFilter, OriginBadge, OriginFilterBar } from '@/components/glass/OriginBadge';
import { cn, formatTimeMs } from '@/lib/utils';
import type { GuardrailAuditEntry, OriginFilter } from '@/types/contracts';

interface GuardrailAuditTableProps {
  entries: GuardrailAuditEntry[];
  selectedAuditId: string | null;
  onSelectAudit: (entry: GuardrailAuditEntry) => void;
  rejectedPulseIds: ReadonlySet<string>;
  originFilter: OriginFilter;
  onChangeOriginFilter: (filter: OriginFilter) => void;
}

const columnHelper = createColumnHelper<GuardrailAuditEntry>();

export function GuardrailAuditTable({
  entries,
  selectedAuditId,
  onSelectAudit,
  rejectedPulseIds,
  originFilter,
  onChangeOriginFilter,
}: GuardrailAuditTableProps) {
  const filteredEntries = useMemo(
    () => entries.filter((e) => matchesOriginFilter(e.origin, originFilter)),
    [entries, originFilter],
  );

  const columns = useMemo(
    () => [
      columnHelper.accessor('timestamp', {
        header: 'Time (HH:mm:ss.SSS)',
        cell: (info) => (
          <span className="text-[#8e8e98] font-mono-tabular">{formatTimeMs(info.getValue())}</span>
        ),
      }),
      columnHelper.accessor('session_id', {
        header: 'Session',
        cell: (info) => (
          <div className="font-mono-tabular">
            <div className="text-[#e4e4e7]">{info.getValue()}</div>
            <div className="text-[10px] text-[#8e8e98]">{info.row.original.client}</div>
          </div>
        ),
      }),
      columnHelper.display({
        id: 'origin',
        header: 'Origin',
        cell: ({ row }) => <OriginBadge origin={row.original.origin} compact />,
      }),
      columnHelper.accessor('mcp_tool', {
        header: 'MCP Tool',
        cell: (info) => (
          <span className="rounded-[4px] border border-white/[0.08] bg-[#131317] px-1.5 py-0.5 text-[#34d399] font-mono-tabular">
            {info.getValue()}
          </span>
        ),
      }),
      columnHelper.accessor('verdict', {
        header: 'Verdict',
        cell: (info) => {
          const verdict = info.getValue();
          return (
            <GlassBadge tone={statusToTone(verdict)}>
              {verdict === 'ACCEPTED' ? (
                <CheckCircle2 className="h-3 w-3" strokeWidth={1.6} />
              ) : (
                <XCircle className="h-3 w-3" strokeWidth={1.6} />
              )}
              <span>{verdict}</span>
            </GlassBadge>
          );
        },
      }),
      columnHelper.accessor('reason_code', {
        header: 'Rule / Reason Code',
        cell: (info) => {
          const code = info.getValue();
          return (
            <div className="min-w-0">
              <button
                type="button"
                aria-label={`${code}: inspect ${info.row.original.mcp_tool} (${info.row.original.session_id})`}
                aria-pressed={info.row.original.id === selectedAuditId}
                onClick={() => onSelectAudit(info.row.original)}
                className={cn(
                  'block w-full truncate rounded-[3px] text-left font-mono-tabular text-[11px] font-medium hover:underline after:absolute after:inset-0',
                  code === 'OK' ? 'text-[#34d399]' : 'text-[#f87171]',
                )}
              >
                {code}
              </button>
              <div className="line-clamp-2 whitespace-normal break-words text-[11px] leading-snug text-[#a1a1aa]">
                {info.row.original.message}
              </div>
            </div>
          );
        },
      }),
    ],
    [onSelectAudit, selectedAuditId],
  );

  const table = useReactTable({
    data: filteredEntries,
    columns,
    getCoreRowModel: getCoreRowModel(),
  });

  const rejectedCount = filteredEntries.filter((e) => e.verdict === 'REJECTED').length;

  return (
    <div className="flex h-full min-h-0 flex-col overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-white/[0.08] px-4 py-3">
        <div className="flex items-center gap-2.5">
          <ShieldAlert className="h-4 w-4 text-[#f87171]" strokeWidth={1.6} />
          <h2 className="text-[14px] font-semibold tracking-tight text-[#fafafa]">
            Guardrail &amp; Rejection Audit Log
          </h2>
          <span className="text-[11px] text-[#8e8e98] font-mono-tabular">
            MCP Gate Enforcement
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <OriginFilterBar value={originFilter} onChange={onChangeOriginFilter} />
          <GlassBadge tone="rose">{rejectedCount} REJECTED</GlassBadge>
          <GlassBadge tone="zinc">{filteredEntries.length} TOTAL</GlassBadge>
        </div>
      </div>

      <div
        tabIndex={0}
        role="region"
        aria-label="Guardrail audit log"
        className="min-h-0 flex-1 overflow-auto [scrollbar-gutter:stable]"
      >
        {filteredEntries.length === 0 ? (
          <div className="flex h-40 items-center justify-center text-xs text-[#8e8e98] font-mono-tabular">
            No MCP guardrail events match the active filter.
          </div>
        ) : (
          <table aria-label="Guardrail audit log" className="w-full border-separate border-spacing-0 text-left text-xs">
            <thead className="sticky top-0 z-10 bg-[#0c0c0f]">
              {table.getHeaderGroups().map((headerGroup) => (
                <tr key={headerGroup.id}>
                  {headerGroup.headers.map((header) => (
                    <th
                      key={header.id}
                      scope="col"
                      className="whitespace-nowrap border-b border-white/[0.08] px-3 py-2 text-[10px] font-medium uppercase tracking-[0.05em] text-[#8e8e98] font-mono-tabular"
                    >
                      {header.isPlaceholder
                        ? null
                        : flexRender(header.column.columnDef.header, header.getContext())}
                    </th>
                  ))}
                </tr>
              ))}
            </thead>
            <tbody>
              {table.getRowModel().rows.map((row) => {
                const entry = row.original;
                const isSelected = entry.id === selectedAuditId;
                const isPulsing = rejectedPulseIds.has(entry.id);
                return (
                  <motion.tr
                    key={entry.id}
                    initial={isPulsing ? { opacity: 0, y: -6 } : false}
                    animate={{ opacity: 1, y: 0 }}
                    transition={{ duration: 0.16 }}
                    className={cn(
                      'relative cursor-pointer transition-colors duration-150',
                      isSelected
                        ? 'bg-[rgba(52,211,153,0.08)] hover:bg-[rgba(52,211,153,0.12)] shadow-[inset_2px_0_0_#34d399] forced-colors:outline forced-colors:outline-2 forced-colors:-outline-offset-2 forced-colors:outline-[Highlight]'
                        : isPulsing
                          ? 'bg-[rgba(248,113,113,0.14)]'
                          : 'hover:bg-[#131317]',
                    )}
                  >
                    {row.getVisibleCells().map((cell) => (
                      <td
                        key={cell.id}
                        className={cn(
                          'border-b border-white/[0.06] px-3 py-2.5 align-middle',
                          cell.column.id === 'reason_code' ? 'min-w-[200px] max-w-[280px] xl:max-w-[340px]' : 'whitespace-nowrap',
                        )}
                      >
                        {flexRender(cell.column.columnDef.cell, cell.getContext())}
                      </td>
                    ))}
                  </motion.tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}
