import {
  AlertTriangle,
  Compass,
  FilePlus2,
  FileSearch,
  GitFork,
  Layers,
  PanelLeftClose,
  PanelLeftOpen,
  ShieldAlert,
  Terminal,
} from 'lucide-react';
import { CairnMark } from '@/components/glass/CairnMark';
import { cn } from '@/lib/utils';
import type { ActiveView } from '@/types/contracts';

interface NavRailProps {
  activeView: ActiveView;
  onSelectView: (view: ActiveView) => void;
  collapsed: boolean;
  onToggleCollapse: () => void;
  onlyStaleAndConflicts: boolean;
  onToggleOnlyStale: () => void;
  counts: {
    staleTasks: number;
    staleClaims: number;
    rejectedAudit: number;
    graphNodes: number;
    driftAlerts: number;
    draftPlans: number;
  };
}

interface NavItemDef {
  id: ActiveView;
  label: string;
  shortcut: string;
  icon: typeof Layers;
}

const INSPECTOR_ITEMS: NavItemDef[] = [
  { id: 'matrix', label: 'Plan & Concurrency', shortcut: '1', icon: Layers },
  { id: 'provenance', label: 'Provenance & Quotes', shortcut: '2', icon: FileSearch },
  { id: 'graph', label: 'Blast-Radius Graph', shortcut: '3', icon: GitFork },
  { id: 'audit', label: 'Guardrail Audit', shortcut: '4', icon: ShieldAlert },
];

const COCKPIT_ITEMS: NavItemDef[] = [
  { id: 'ask', label: 'Interactive Ask', shortcut: '5', icon: Terminal },
  { id: 'drift', label: 'Plan & Drift Monitor', shortcut: '6', icon: Compass },
  { id: 'drafts', label: 'Draft State Manager', shortcut: '7', icon: FilePlus2 },
];

export function NavRail({
  activeView,
  onSelectView,
  collapsed,
  onToggleCollapse,
  onlyStaleAndConflicts,
  onToggleOnlyStale,
  counts,
}: NavRailProps) {
  const badgeFor = (
    id: ActiveView,
  ): { value: number; tone: 'amber' | 'rose' | 'emerald' | 'zinc' } | null => {
    if (id === 'matrix' && counts.staleTasks > 0) return { value: counts.staleTasks, tone: 'amber' };
    if (id === 'provenance' && counts.staleClaims > 0)
      return { value: counts.staleClaims, tone: 'amber' };
    if (id === 'audit' && counts.rejectedAudit > 0)
      return { value: counts.rejectedAudit, tone: 'rose' };
    if (id === 'graph' && counts.graphNodes > 0) return { value: counts.graphNodes, tone: 'zinc' };
    if (id === 'drift' && counts.driftAlerts > 0)
      return { value: counts.driftAlerts, tone: 'amber' };
    if (id === 'drafts' && counts.draftPlans > 0) return { value: counts.draftPlans, tone: 'emerald' };
    return null;
  };

  const renderItem = (item: NavItemDef) => {
    const Icon = item.icon;
    const isActive = activeView === item.id;
    const badge = badgeFor(item.id);
    return (
      <button
        key={item.id}
        type="button"
        onClick={() => onSelectView(item.id)}
        aria-current={isActive ? 'page' : undefined}
        title={collapsed ? `${item.label} (${item.shortcut})` : undefined}
        className={cn(
          'group relative flex h-8 items-center gap-2 rounded-[5px] px-2.5 text-[13px] transition-colors duration-150',
          collapsed ? 'justify-center px-0' : 'justify-between',
          isActive
            ? 'bg-white/[0.07] text-[#fafafa] font-medium forced-colors:outline forced-colors:outline-2 forced-colors:-outline-offset-2 forced-colors:outline-[Highlight]'
            : 'text-[#a1a1aa] hover:bg-white/[0.04] hover:text-[#fafafa]',
        )}
      >
        {isActive && !collapsed && (
          <span
            aria-hidden="true"
            className="absolute left-0 top-1.5 bottom-1.5 w-[2px] rounded-full bg-[#34d399]"
          />
        )}
        <span className="flex min-w-0 items-center gap-2">
          <Icon
            className={cn(
              'h-4 w-4 shrink-0 transition-colors',
              isActive ? 'text-[#34d399]' : 'text-[#8e8e98] group-hover:text-[#e4e4e7]',
            )}
            strokeWidth={1.6}
          />
          <span className={cn('truncate', collapsed && 'sr-only')}>{item.label}</span>
        </span>
        {!collapsed && badge && (
          <span
            className={cn(
              'shrink-0 text-[11px] font-mono-tabular',
              badge.tone === 'amber' && 'text-[#fbbf24] font-medium',
              badge.tone === 'rose' && 'text-[#f87171] font-medium',
              badge.tone === 'emerald' && 'text-[#34d399] font-medium',
              badge.tone === 'zinc' && 'text-[#8e8e98]',
            )}
          >
            {badge.value}
          </span>
        )}
      </button>
    );
  };

  return (
    <aside
      aria-label="Workbench navigation"
      className={cn(
        'flex h-full shrink-0 flex-col justify-between border-r border-white/[0.08] bg-[#0c0c0f] transition-[width] duration-150 motion-reduce:transition-none overflow-hidden',
        collapsed ? 'w-14' : 'w-[252px]',
      )}
    >
      <div className="flex min-h-0 flex-1 flex-col">
        {/* Top Workspace Brand Header matching 44px TopStatusBar */}
        <div
          className={cn(
            'flex h-11 shrink-0 items-center border-b border-white/[0.08] px-3',
            collapsed ? 'justify-center px-0' : 'justify-between',
          )}
        >
          {!collapsed && (
            <div className="flex items-center gap-2 text-[#fafafa]">
              <CairnMark size={18} className="shrink-0" />
              <span className="text-[13px] font-semibold tracking-tight">cairnmind</span>
              <span className="rounded-[3px] border border-white/[0.1] bg-white/[0.04] px-1 py-0.25 text-[10px] text-[#a1a1aa] font-mono-tabular">
                rc2
              </span>
            </div>
          )}
          <button
            type="button"
            onClick={onToggleCollapse}
            aria-label={collapsed ? 'Expand navigation' : 'Collapse navigation'}
            aria-expanded={!collapsed}
            title={collapsed ? 'Expand navigation ([)' : 'Collapse navigation ([)'}
            className="flex h-7 w-7 items-center justify-center rounded-[5px] text-[#8e8e98] transition-colors hover:bg-white/[0.06] hover:text-[#fafafa]"
          >
            {collapsed ? (
              <PanelLeftOpen className="h-3.5 w-3.5" strokeWidth={1.6} />
            ) : (
              <PanelLeftClose className="h-3.5 w-3.5" strokeWidth={1.6} />
            )}
          </button>
        </div>

        {/* Grouped Vertical Lists */}
        <div className="flex flex-1 flex-col gap-5 overflow-y-auto px-2.5 py-3">
          <div className="flex flex-col gap-1">
            {!collapsed && (
              <span className="px-2.5 pb-1 text-[10px] font-medium uppercase tracking-[0.06em] text-[#8e8e98] font-mono-tabular">
                Verification
              </span>
            )}
            <nav className="flex flex-col gap-0.5" aria-label="Inspector Views">
              {INSPECTOR_ITEMS.map(renderItem)}
            </nav>
          </div>

          <div className="flex flex-col gap-1">
            {!collapsed && (
              <span className="px-2.5 pb-1 text-[10px] font-medium uppercase tracking-[0.06em] text-[#8e8e98] font-mono-tabular">
                Operations
              </span>
            )}
            <nav className="flex flex-col gap-0.5" aria-label="Cockpit Views">
              {COCKPIT_ITEMS.map(renderItem)}
            </nav>
          </div>
        </div>
      </div>

      {/* Bottom Filter & Key Hints */}
      <div className="shrink-0 border-t border-white/[0.08] p-2.5">
        <button
          type="button"
          onClick={onToggleOnlyStale}
          aria-pressed={onlyStaleAndConflicts}
          title="Filter workspace to stale items and conflicts only"
          className={cn(
            'flex w-full items-center gap-2 rounded-[5px] border px-2.5 py-1.5 text-left text-[11px] font-medium transition-colors duration-150',
            collapsed && 'justify-center px-0',
            onlyStaleAndConflicts
              ? 'border-[rgba(251,191,36,0.34)] bg-[rgba(251,191,36,0.12)] text-[#fbbf24]'
              : 'border-white/[0.08] bg-[#111114] text-[#a1a1aa] hover:border-white/[0.15] hover:text-[#fafafa]',
          )}
        >
          <AlertTriangle
            className={cn(
              'h-3.5 w-3.5 shrink-0',
              onlyStaleAndConflicts ? 'text-[#fbbf24]' : 'text-[#8e8e98]',
            )}
            strokeWidth={1.6}
          />
          <span className={cn('truncate', collapsed && 'sr-only')}>Only Stale &amp; Conflicts</span>
        </button>

        {!collapsed && (
          <div className="mt-2.5 flex items-center justify-between px-1 text-[10px] text-[#8e8e98] font-mono-tabular">
            <span>j/k nav</span>
            <span>1-7 views</span>
            <span>Esc close</span>
          </div>
        )}
      </div>
    </aside>
  );
}
