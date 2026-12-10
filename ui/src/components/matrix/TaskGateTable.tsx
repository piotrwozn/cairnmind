import { useMemo } from 'react';
import {
  createColumnHelper,
  flexRender,
  getCoreRowModel,
  useReactTable,
} from '@tanstack/react-table';
import { CheckCircle2, FlaskConical, History, RefreshCw, ShieldAlert } from 'lucide-react';
import { GlassBadge, statusToTone } from '@/components/glass/GlassBadge';
import { matchesOriginFilter, OriginBadge, OriginFilterBar } from '@/components/glass/OriginBadge';
import { cn, formatShortTime } from '@/lib/utils';
import type { OriginFilter, PlanSummary, PlanTask } from '@/types/contracts';

interface TaskGateTableProps {
  tasks: PlanTask[];
  activePlan?: PlanSummary | null;
  selectedTaskId: string | null;
  onSelectTask: (task: PlanTask) => void;
  onReverify: () => void;
  reverifying: boolean;
  writable?: boolean;
  readOnlyReason?: string | null;
  stalePulseIds: ReadonlySet<string>;
  originFilter: OriginFilter;
  onChangeOriginFilter: (filter: OriginFilter) => void;
  onOpenPlanVersions?: (planId: string) => void;
}

const columnHelper = createColumnHelper<PlanTask>();

export function TaskGateTable({
  tasks,
  activePlan,
  selectedTaskId,
  onSelectTask,
  onReverify,
  reverifying,
  writable = true,
  readOnlyReason,
  stalePulseIds,
  originFilter,
  onChangeOriginFilter,
  onOpenPlanVersions,
}: TaskGateTableProps) {
  const filteredTasks = useMemo(
    () => tasks.filter((t) => matchesOriginFilter(t.origin, originFilter)),
    [originFilter, tasks],
  );

  const columns = useMemo(
    () => [
      columnHelper.accessor('id', {
        header: 'Task',
        cell: (info) => (
          <span className="whitespace-nowrap text-[11px] font-medium text-[#a1a1aa] font-mono-tabular">
            {info.getValue()}
          </span>
        ),
      }),
      columnHelper.accessor('title', {
        header: 'Title',
        cell: (info) => (
          <div className="min-w-0 max-w-[175px] xl:max-w-[200px] 2xl:max-w-[285px]">
            <button
              type="button"
              aria-pressed={info.row.original.id === selectedTaskId}
              onClick={() => onSelectTask(info.row.original)}
              className="block w-full line-clamp-2 whitespace-normal break-words rounded-[3px] text-left text-[12.5px] leading-[1.35] font-medium text-[#fafafa] hover:text-[#34d399] after:absolute after:inset-0"
            >
              {info.getValue()}
            </button>
            <div className="truncate text-[11px] text-[#8e8e98] font-mono-tabular">
              {info.row.original.step_key} · v{info.row.original.version}
            </div>
          </div>
        ),
      }),
      columnHelper.display({
        id: 'origin',
        header: 'Origin',
        cell: ({ row }) => <OriginBadge origin={row.original.origin} compact />,
      }),
      columnHelper.accessor('state', {
        header: 'State',
        cell: (info) => {
          const tone = statusToTone(info.getValue());
          return (
            <span className="inline-flex items-center gap-1.5 whitespace-nowrap font-mono-tabular text-[11px] font-medium text-[#e4e4e7]">
              <span
                aria-hidden="true"
                className={cn(
                  'h-1.5 w-1.5 rounded-full',
                  tone === 'emerald'
                    ? 'bg-[#34d399]'
                    : tone === 'rose'
                      ? 'bg-[#f87171]'
                      : tone === 'sky'
                        ? 'bg-[#60a5fa]'
                        : 'bg-[#fbbf24]',
                )}
              />
              <span>{info.getValue().toUpperCase()}</span>
            </span>
          );
        },
      }),
      columnHelper.display({
        id: 'evidence_health',
        header: 'Evidence',
        cell: ({ row }) => {
          const { evidence_verified: verified, evidence_total: total } = row.original;
          const pct = total > 0 ? Math.round((verified / total) * 100) : 0;
          const tone = total > 0 && verified === total ? 'emerald' : 'amber';
          return (
            <div className="flex items-center gap-2 whitespace-nowrap font-mono-tabular text-[11px]">
              {tone === 'emerald' ? (
                <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-[#34d399]" strokeWidth={1.6} />
              ) : (
                <ShieldAlert className="h-3.5 w-3.5 shrink-0 text-[#fbbf24]" strokeWidth={1.6} />
              )}
              <span className={tone === 'emerald' ? 'text-[#34d399]' : 'text-[#fbbf24]'}>
                {verified}/{total} Verified
              </span>
              <progress
                className="cm-progress hidden h-1.5 w-10 2xl:block"
                aria-hidden="true"
                value={pct}
                max={100}
                data-tone={tone === 'emerald' ? 'ok' : 'warn'}
              />
            </div>
          );
        },
      }),
      columnHelper.display({
        id: 'test_gate',
        header: 'Test Gate',
        cell: ({ row }) => {
          const gate = row.original.test_gate;
          const tone = statusToTone(gate.status);
          return (
            <div className="flex items-center gap-1.5 whitespace-nowrap font-mono-tabular">
              <FlaskConical className="hidden h-3.5 w-3.5 shrink-0 text-[#8e8e98] 2xl:block" strokeWidth={1.5} />
              <span className="hidden max-w-[80px] truncate text-[#d4d4d8] 2xl:inline">{gate.profile_name}</span>
              <GlassBadge tone={tone} className="shrink-0 whitespace-nowrap">
                <span>{gate.status}</span>
                {gate.sha256_short && <span className="opacity-80">@{gate.sha256_short}</span>}
              </GlassBadge>
            </div>
          );
        },
      }),
      columnHelper.accessor('updated_at', {
        header: 'Updated',
        cell: (info) => (
          <span className="whitespace-nowrap text-[#8e8e98] font-mono-tabular">
            {formatShortTime(info.getValue())}
          </span>
        ),
      }),
    ],
    [onSelectTask, selectedTaskId],
  );

  const table = useReactTable({
    data: filteredTasks,
    columns,
    getCoreRowModel: getCoreRowModel(),
  });

  const planTitle = activePlan?.title ?? tasks[0]?.plan_title ?? 'Active Plan';

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
      {/* Spacious Vercel/Tailscale Section Header & Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-white/[0.08] px-4 py-3">
        <div className="flex min-w-0 items-center gap-2.5">
          <h2 className="text-[14px] font-semibold tracking-tight text-[#fafafa]">
            Task &amp; Gate Tree
          </h2>
          <span aria-hidden="true" className="text-[#52525b]">·</span>
          <span className="truncate text-xs text-[#a1a1aa] font-mono-tabular">{planTitle}</span>
          {activePlan && (
            <>
              <OriginBadge origin={activePlan.origin} compact />
              {onOpenPlanVersions && (
                <button
                  type="button"
                  onClick={() => onOpenPlanVersions(activePlan.id)}
                  title="Open plan version history & time-travel diff"
                  aria-label={`Open version history for plan ${activePlan.title} (v${activePlan.version})`}
                  className="flex h-6 items-center gap-1 rounded-[4px] border border-white/[0.1] bg-[#131317] px-1.5 text-[10px] font-medium text-[#d4d4d8] font-mono-tabular transition-colors hover:border-white/[0.2] hover:text-[#fafafa]"
                >
                  <History className="h-3 w-3 text-[#34d399]" strokeWidth={1.5} />
                  <span>v{activePlan.version}</span>
                </button>
              )}
            </>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <OriginFilterBar value={originFilter} onChange={onChangeOriginFilter} />

          <button
            type="button"
            disabled={reverifying || !writable}
            title={!writable ? readOnlyReason || 'Read-only mode enabled' : 'Scan worktree hashes and re-verify claims'}
            onClick={onReverify}
            className="flex h-7 items-center gap-1.5 rounded-[5px] bg-[#fafafa] px-2.5 text-xs font-medium text-[#09090b] transition-colors hover:bg-[#e4e4e7] disabled:cursor-not-allowed disabled:opacity-45"
          >
            <RefreshCw className={cn('h-3.5 w-3.5', reverifying && 'animate-spin')} strokeWidth={1.8} />
            <span>{reverifying ? 'Re-verifying…' : 'Re-verify Fingerprints'}</span>
          </button>
        </div>
      </div>

      {/* Full-bleed Hairline Table */}
      <div
        tabIndex={0}
        role="region"
        aria-label="Task and gate table"
        className="min-h-0 flex-1 overflow-auto [scrollbar-gutter:stable]"
      >
        {filteredTasks.length === 0 ? (
          <div className="flex h-40 items-center justify-center text-xs text-[#8e8e98] font-mono-tabular">
            No tasks match the current filter.
          </div>
        ) : (
          <table aria-label="Task and gate table" className="w-full border-separate border-spacing-0 text-left text-xs">
            <thead className="sticky top-0 z-10 bg-[#0c0c0f]">
              {table.getHeaderGroups().map((headerGroup) => (
                <tr key={headerGroup.id}>
                  {headerGroup.headers.map((header) => (
                    <th
                      key={header.id}
                      scope="col"
                      className={cn(
                        'whitespace-nowrap border-b border-white/[0.08] px-2 py-2 text-[10px] font-medium uppercase tracking-[0.05em] text-[#8e8e98] font-mono-tabular',
                        header.column.id === 'updated_at' && 'hidden 2xl:table-cell',
                      )}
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
                const task = row.original;
                const isSelected = task.id === selectedTaskId;
                const pulsing = task.claim_ids.some((cid) => stalePulseIds.has(cid));
                return (
                  <tr
                    key={row.id}
                    className={cn(
                      'relative cursor-pointer transition-colors duration-150',
                      isSelected
                        ? 'bg-[rgba(52,211,153,0.08)] hover:bg-[rgba(52,211,153,0.12)] shadow-[inset_2px_0_0_#34d399] forced-colors:outline forced-colors:outline-2 forced-colors:-outline-offset-2 forced-colors:outline-[Highlight]'
                        : 'hover:bg-[#131317]',
                      pulsing && 'bg-[rgba(251,191,36,0.1)]',
                    )}
                  >
                    {row.getVisibleCells().map((cell) => (
                      <td
                        key={cell.id}
                        className={cn(
                          'border-b border-white/[0.06] px-2 py-2.5 align-middle',
                          cell.column.id === 'title' ? 'max-w-[185px] xl:max-w-[210px] 2xl:max-w-[295px]' : 'whitespace-nowrap',
                          cell.column.id === 'updated_at' && 'hidden 2xl:table-cell',
                        )}
                      >
                        {flexRender(cell.column.columnDef.cell, cell.getContext())}
                      </td>
                    ))}
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}
