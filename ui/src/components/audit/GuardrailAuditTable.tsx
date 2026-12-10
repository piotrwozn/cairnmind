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
          <span className="text-[#8b98a9] font-mono-tabular">{formatTimeMs(info.getValue())}</span>
        ),
      }),
      columnHelper.accessor('session_id', {
        header: 'Session',
        cell: (info) => (
          <div className="font-mono-tabular">
            <div className="text-[#d8dee6]">{info.getValue()}</div>
            <div className="text-[10px] text-[#7b889a]">{info.row.original.client}</div>
          </div>
        ),
      }),
      columnHelper.display({
        id: 'origin',
        header: 'Origin',
        cell: ({ row }) => <OriginBadge origin={row.original.origin} />,
      }),
      columnHelper.accessor('mcp_tool', {
        header: 'MCP Tool',
        cell: (info) => (
          <span className="rounded-[4px] bg-[#0b0e13] border border-[rgba(241,245,249,0.08)] px-1.5 py-0.5 text-[#87afd7] font-mono-tabular">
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
                <CheckCircle2 className="h-3 w-3" strokeWidth={1.5} />
              ) : (
                <XCircle className="h-3 w-3" strokeWidth={1.5} />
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
                onClick={(e) => {
                  e.stopPropagation();
                  onSelectAudit(info.row.original);
                }}
                className={cn(
                  'block w-full truncate rounded-[3px] text-left font-mono-tabular text-[11px] font-medium hover:underline',
                  code === 'OK' ? 'text-[#8fd08a]' : 'text-[#f47067]',
                )}
              >
                {code}
              </button>
              <div className="truncate text-[11px] text-[#8b98a9]">{info.row.original.message}</div>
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
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[rgba(241,245,249,0.07)] px-3 py-2">
        <div className="flex items-center gap-2">
          <ShieldAlert className="h-4 w-4 text-[#f47067]" strokeWidth={1.5} />
          <h2 className="text-xs font-semibold text-[#f1f5f9]">
            Guardrail &amp; Rejection Audit Log
          </h2>
          <span className="text-[11px] text-[#7b889a] font-mono-tabular">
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
        className="min-h-0 flex-1 overflow-auto"
      >
        {filteredEntries.length === 0 ? (
          <div className="flex h-40 items-center justify-center text-xs text-[#7b889a] font-mono-tabular">
            No MCP guardrail events match the active filter.
          </div>
        ) : (
          <table aria-label="Guardrail audit log" className="w-full border-collapse text-left text-xs">
            <thead className="sticky top-0 z-10 bg-[#0d1016]">
              {table.getHeaderGroups().map((headerGroup) => (
                <tr key={headerGroup.id} className="border-b border-[rgba(241,245,249,0.12)]">
                  {headerGroup.headers.map((header) => (
                    <th
                      key={header.id}
                      scope="col"
                      className="px-3 py-2 text-[11px] font-medium text-[#8b98a9] font-mono-tabular"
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
                    onClick={() => onSelectAudit(entry)}
                    className={cn(
                      'cursor-pointer border-b border-[rgba(241,245,249,0.06)] transition-colors duration-150',
                      isSelected
                        ? 'bg-[rgba(30,74,120,0.22)] hover:bg-[rgba(30,74,120,0.28)] forced-colors:outline forced-colors:outline-2 forced-colors:-outline-offset-2 forced-colors:outline-[Highlight]'
                        : isPulsing
                          ? 'bg-[rgba(244,112,103,0.14)]'
                          : 'hover:bg-[#141820]',
                    )}
                  >
                    {row.getVisibleCells().map((cell) => (
                      <td key={cell.id} className="max-w-[360px] px-3 py-2 align-middle">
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
