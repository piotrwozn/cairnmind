import { motion } from 'framer-motion';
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
import { GlassPanel } from '@/components/glass/GlassPanel';
import { cn, SPRING_PHYSICS } from '@/lib/utils';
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
  ): { value: number; tone: 'amber' | 'rose' | 'sky' | 'zinc' } | null => {
    if (id === 'matrix' && counts.staleTasks > 0) return { value: counts.staleTasks, tone: 'amber' };
    if (id === 'provenance' && counts.staleClaims > 0)
      return { value: counts.staleClaims, tone: 'amber' };
    if (id === 'audit' && counts.rejectedAudit > 0)
      return { value: counts.rejectedAudit, tone: 'rose' };
    if (id === 'graph' && counts.graphNodes > 0) return { value: counts.graphNodes, tone: 'zinc' };
    if (id === 'drift' && counts.driftAlerts > 0)
      return { value: counts.driftAlerts, tone: 'amber' };
    if (id === 'drafts' && counts.draftPlans > 0) return { value: counts.draftPlans, tone: 'sky' };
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
          'relative flex h-8 items-center gap-2.5 rounded-[5px] px-2 text-xs transition-colors duration-150',
          collapsed ? 'justify-center px-0' : 'justify-between',
          isActive
            ? 'text-[#f1f5f9]'
            : 'text-[#8b98a9] hover:bg-[rgba(241,245,249,0.04)] hover:text-[#f1f5f9]',
        )}
      >
        {isActive && (
          <motion.span
            layoutId="active-nav-pill"
            transition={SPRING_PHYSICS}
            className="pointer-events-none absolute inset-0 rounded-[5px] border border-[rgba(135,175,215,0.28)] bg-[rgba(30,74,120,0.24)]"
          />
        )}
        <span className="relative z-10 flex min-w-0 items-center gap-2">
          <Icon
            className={cn('h-4 w-4 shrink-0', isActive ? 'text-[#87afd7]' : 'text-[#8b98a9]')}
            strokeWidth={1.5}
          />
          <span className={cn('truncate font-medium', collapsed && 'sr-only')}>{item.label}</span>
        </span>
        {!collapsed && badge && (
          <span
            className={cn(
              'relative z-10 rounded-[3px] px-1.5 py-0.25 text-[10px] font-mono-tabular',
              badge.tone === 'amber' && 'bg-[rgba(240,207,135,0.14)] text-[#f0cf87]',
              badge.tone === 'rose' && 'bg-[rgba(244,112,103,0.14)] text-[#f47067]',
              badge.tone === 'sky' && 'bg-[rgba(30,74,120,0.3)] text-[#87afd7]',
              badge.tone === 'zinc' && 'bg-[rgba(241,245,249,0.06)] text-[#8b98a9]',
            )}
          >
            {badge.value}
          </span>
        )}
      </button>
    );
  };

  return (
    <GlassPanel
      className={cn(
        'flex shrink-0 flex-col justify-between transition-[width] duration-150 motion-reduce:transition-none overflow-hidden',
        collapsed ? 'w-14' : 'w-52',
      )}
    >
      <div className="flex flex-col gap-2 overflow-y-auto p-1.5">
        <div className="flex flex-col gap-1">
          <div className="flex items-center justify-between px-1.5 py-1">
            {!collapsed && (
              <span className="text-[11px] font-medium text-[#7b889a] font-mono-tabular">
                inspector
              </span>
            )}
            <button
              type="button"
              onClick={onToggleCollapse}
              aria-label={collapsed ? 'Expand navigation' : 'Collapse navigation'}
              aria-expanded={!collapsed}
              title={collapsed ? 'Expand navigation ([)' : 'Collapse navigation ([)'}
              className={cn(
                'flex h-6 w-6 items-center justify-center rounded-[4px] text-[#7b889a] transition-colors duration-150 hover:bg-[rgba(241,245,249,0.06)] hover:text-[#f1f5f9]',
                collapsed && 'mx-auto',
              )}
            >
              {collapsed ? (
                <PanelLeftOpen className="h-3.5 w-3.5" strokeWidth={1.5} />
              ) : (
                <PanelLeftClose className="h-3.5 w-3.5" strokeWidth={1.5} />
              )}
            </button>
          </div>

          <nav className="flex flex-col gap-0.5" aria-label="Inspector Views">
            {INSPECTOR_ITEMS.map(renderItem)}
          </nav>
        </div>

        <div className="border-t border-[rgba(241,245,249,0.07)] pt-2 flex flex-col gap-1">
          {!collapsed && (
            <span className="px-1.5 py-0.5 text-[11px] font-medium text-[#7b889a] font-mono-tabular">
              engineer cockpit
            </span>
          )}
          <nav className="flex flex-col gap-0.5" aria-label="Cockpit Views">
            {COCKPIT_ITEMS.map(renderItem)}
          </nav>
        </div>
      </div>

      {/* Bottom quick-toggle: [ ! Only Stale & Conflicts ] */}
      <div className="border-t border-[rgba(241,245,249,0.07)] p-1.5">
        <button
          type="button"
          onClick={onToggleOnlyStale}
          aria-pressed={onlyStaleAndConflicts}
          title="Filter workspace to stale items and conflicts only"
          className={cn(
            'flex w-full items-center gap-2 rounded-[5px] border px-2 py-1.5 text-left text-[11px] font-medium transition-colors duration-150',
            collapsed && 'justify-center px-0',
            onlyStaleAndConflicts
              ? 'border-[rgba(240,207,135,0.32)] bg-[rgba(240,207,135,0.11)] text-[#f0cf87]'
              : 'border-[rgba(241,245,249,0.08)] bg-[#0b0e13] text-[#8b98a9] hover:border-[rgba(241,245,249,0.15)] hover:text-[#f1f5f9]',
          )}
        >
          <AlertTriangle
            className={cn(
              'h-3.5 w-3.5 shrink-0',
              onlyStaleAndConflicts ? 'text-[#f0cf87]' : 'text-[#7b889a]',
            )}
            strokeWidth={1.5}
          />
          <span className={cn('truncate', collapsed && 'sr-only')}>Only Stale &amp; Conflicts</span>
        </button>

        {!collapsed && (
          <div className="mt-1.5 flex items-center justify-between px-1 text-[10px] text-[#7b889a] font-mono-tabular">
            <span>j/k nav</span>
            <span>1-7 views</span>
            <span>Esc close</span>
          </div>
        )}
      </div>
    </GlassPanel>
  );
}
