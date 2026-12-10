import { AnimatePresence, motion } from 'framer-motion';
import {
  CheckCircle2,
  Cpu,
  ExternalLink,
  FileSearch,
  FlaskConical,
  GitFork,
  History,
  Layers,
  ShieldAlert,
  Terminal,
  Trash2,
  X,
} from 'lucide-react';
import { McpPayloadInspector } from '@/components/audit/McpPayloadInspector';
import { GlassBadge, statusToTone } from '@/components/glass/GlassBadge';
import { OriginBadge } from '@/components/glass/OriginBadge';
import { computeBlastRadius } from '@/components/graph/BlastRadiusGraph';
import { VerbatimCodeViewer } from '@/components/provenance/VerbatimCodeViewer';
import { formatShortTime } from '@/lib/utils';
import type {
  ActiveView,
  EvidenceClaim,
  InspectorSelection,
  UiSnapshot,
  VersionEntityKind,
} from '@/types/contracts';

interface InspectorDrawerProps {
  selection: InspectorSelection;
  snapshot: UiSnapshot | undefined;
  onClose: () => void;
  onJumpTo: (view: ActiveView, selection: InspectorSelection) => void;
  onDropSession: (sessionId: string) => void;
  droppingSessionId: string | null;
  onOpenVersions: (kind: VersionEntityKind, id: string, label?: string) => void;
}

/**
 * Flush docked right-hand Supabase/Linear inspector sheet (#0c0c0f, flat horizontal property rows).
 */
export function InspectorDrawer({
  selection,
  snapshot,
  onClose,
  onJumpTo,
  onDropSession,
  droppingSessionId,
  onOpenVersions,
}: InspectorDrawerProps) {
  const writable = snapshot?.capabilities?.writable ?? true;
  const readOnlyReason = snapshot?.capabilities?.read_only_reason;

  const renderBody = () => {
    if (!selection || !snapshot) return null;

    if (selection.kind === 'citation') {
      const cit = selection.citation;
      const syntheticClaim: EvidenceClaim = {
        id: cit.claim_id || cit.id,
        kind: 'citation',
        key: `${cit.file_path}:${cit.line_start}-${cit.line_end}`,
        title: `Ask Citation · ${cit.file_path}`,
        content: cit.verbatim_quote,
        status: 'confirmed',
        provenance_status: cit.stale_now ? 'STALE' : 'VERIFIED',
        source_path: cit.file_path,
        line_start: cit.line_start,
        line_end: cit.line_end,
        verbatim_quote: cit.verbatim_quote,
        recorded_sha256: cit.fingerprint,
        current_disk_sha256: cit.fingerprint,
        quote_survives: true,
        drift_kind: cit.stale_now ? 'FILE_DRIFT_QUOTE_INTACT' : 'MATCH',
        updated_at: snapshot.updated_at,
        task_ids: [],
        version: 1,
        origin: cit.origin,
      };
      return (
        <div className="flex flex-col gap-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <GlassBadge tone="sky">ASK CITATION</GlassBadge>
            <OriginBadge origin={cit.origin} />
          </div>
          <VerbatimCodeViewer claim={syntheticClaim} />
        </div>
      );
    }

    if (selection.kind === 'claim') {
      const claim = snapshot.claims.find((c) => c.id === selection.id);
      if (!claim) return null;
      return (
        <div className="flex flex-col gap-4">
          <div className="space-y-2 border-b border-white/[0.06] pb-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <GlassBadge tone="zinc">{claim.kind.toUpperCase()}</GlassBadge>
                <OriginBadge origin={claim.origin} compact />
              </div>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => onOpenVersions('claim', claim.id, claim.key)}
                  className="flex items-center gap-1 rounded-[4px] border border-white/[0.1] bg-[#131317] px-1.5 py-0.5 text-[10px] text-[#a1a1aa] font-mono-tabular hover:border-white/[0.2] hover:text-[#fafafa]"
                >
                  <History className="h-3 w-3" strokeWidth={1.5} />
                  <span>v{claim.version}</span>
                </button>
                <GlassBadge tone={statusToTone(claim.provenance_status)}>
                  {claim.provenance_status}
                </GlassBadge>
              </div>
            </div>
            <h3 className="text-[14px] font-semibold text-[#fafafa] font-mono-tabular">{claim.key}</h3>
            <p className="text-xs leading-relaxed text-[#d4d4d8]">{claim.content}</p>
          </div>

          <VerbatimCodeViewer claim={claim} />

          {claim.task_ids.length > 0 && (
            <div className="border-t border-white/[0.06] pt-3">
              <span className="mb-2 block text-[11px] font-medium text-[#a1a1aa] font-mono-tabular">
                Linked Plan Tasks ({claim.task_ids.length})
              </span>
              <div className="flex flex-wrap gap-1.5">
                {claim.task_ids.map((tid) => (
                  <button
                    key={tid}
                    type="button"
                    onClick={() => onJumpTo('matrix', { kind: 'task', id: tid })}
                    className="flex items-center gap-1.5 rounded-[5px] border border-white/[0.08] bg-[#131317] px-2.5 py-1 text-[11px] text-[#34d399] font-mono-tabular hover:border-white/[0.16] hover:text-[#fafafa]"
                  >
                    <span>{tid}</span>
                    <ExternalLink className="h-3 w-3" strokeWidth={1.5} />
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>
      );
    }

    if (selection.kind === 'task') {
      const task = snapshot.tasks.find((t) => t.id === selection.id);
      if (!task) return null;
      const linkedClaims = snapshot.claims.filter((c) => task.claim_ids.includes(c.id));
      return (
        <div className="flex flex-col gap-4">
          <div className="space-y-2 border-b border-white/[0.06] pb-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <span className="text-xs font-semibold text-[#34d399] font-mono-tabular">
                  {task.id}
                </span>
                <OriginBadge origin={task.origin} compact />
              </div>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => onOpenVersions('task', task.id, task.title)}
                  className="flex items-center gap-1 rounded-[4px] border border-white/[0.1] bg-[#131317] px-1.5 py-0.5 text-[10px] text-[#a1a1aa] font-mono-tabular hover:border-white/[0.2] hover:text-[#fafafa]"
                >
                  <History className="h-3 w-3" strokeWidth={1.5} />
                  <span>v{task.version}</span>
                </button>
                <GlassBadge tone={statusToTone(task.state)}>{task.state.toUpperCase()}</GlassBadge>
              </div>
            </div>
            <h3 className="text-[15px] font-semibold leading-snug text-[#fafafa]">{task.title}</h3>
            <span className="block text-[11px] text-[#8e8e98] font-mono-tabular">
              {task.plan_title}
              {task.external_ref ? ` · ${task.external_ref}` : ''}
            </span>
          </div>

          {/* Linear-style Flat Key-Value Properties for Test Gate */}
          <div className="space-y-1.5 border-b border-white/[0.06] pb-3.5">
            <div className="flex items-center justify-between">
              <span className="flex items-center gap-1.5 text-[11px] font-medium text-[#a1a1aa]">
                <FlaskConical className="h-3.5 w-3.5 text-[#8e8e98]" strokeWidth={1.5} />
                <span>Test Gate</span>
              </span>
              <GlassBadge tone={statusToTone(task.test_gate.status)}>
                {task.test_gate.status}
              </GlassBadge>
            </div>
            <div className="prop-list font-mono-tabular">
              <div className="prop-row">
                <span className="text-[11px] text-[#8e8e98]">profile</span>
                <span className="truncate text-[11px] text-[#fafafa]">{task.test_gate.profile_name}</span>
              </div>
              <div className="prop-row">
                <span className="text-[11px] text-[#8e8e98]">sha256</span>
                <span className="text-[11px] text-[#fafafa]">{task.test_gate.sha256_short ?? '-'}</span>
              </div>
              <div className="prop-row">
                <span className="text-[11px] text-[#8e8e98]">run_id</span>
                <span className="text-[11px] text-[#d4d4d8]">{task.test_gate.run_id ?? '-'}</span>
              </div>
              <div className="prop-row">
                <span className="text-[11px] text-[#8e8e98]">ran_at</span>
                <span className="text-[11px] text-[#d4d4d8]">{formatShortTime(task.test_gate.ran_at)}</span>
              </div>
            </div>
          </div>

          {task.acceptance_criteria.length > 0 && (
            <div className="space-y-2 border-b border-white/[0.06] pb-3.5">
              <span className="block text-[11px] font-medium text-[#a1a1aa] font-mono-tabular">
                Acceptance Criteria
              </span>
              <ul className="flex flex-col gap-1.5 text-xs text-[#d4d4d8]">
                {task.acceptance_criteria.map((item) => (
                  <li key={item} className="flex items-start gap-2">
                    <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[#34d399]" strokeWidth={1.5} />
                    <span>{item}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {/* Backing Claims */}
          <div className="flex flex-col gap-2">
            <span className="text-[11px] font-medium text-[#a1a1aa] font-mono-tabular">
              Evidence Claims ({task.evidence_verified}/{task.evidence_total} Verified)
            </span>
            {linkedClaims.length === 0 ? (
              <p className="text-xs text-[#8e8e98] font-mono-tabular">
                No linked claims.
              </p>
            ) : (
              <div className="divide-y divide-white/[0.06] rounded-[6px] border border-white/[0.08] bg-[#111114]">
                {linkedClaims.map((claim) => (
                  <button
                    key={claim.id}
                    type="button"
                    onClick={() => onJumpTo('provenance', { kind: 'claim', id: claim.id })}
                    className="flex w-full items-center justify-between gap-2 px-3 py-2 text-left transition-colors hover:bg-[#18181d]"
                  >
                    <span className="block min-w-0">
                      <span className="block truncate text-xs font-medium text-[#fafafa] font-mono-tabular">
                        {claim.key}
                      </span>
                      <span className="block truncate text-[11px] text-[#8e8e98] font-mono-tabular">
                        {claim.source_path}:L{claim.line_start}
                      </span>
                    </span>
                    <span className="flex shrink-0 items-center gap-1.5">
                      <OriginBadge origin={claim.origin} compact />
                      <GlassBadge tone={statusToTone(claim.provenance_status)}>
                        {claim.provenance_status}
                      </GlassBadge>
                    </span>
                  </button>
                ))}
              </div>
            )}
          </div>
        </div>
      );
    }

    if (selection.kind === 'audit') {
      const entry = snapshot.audit_log.find((e) => e.id === selection.id);
      if (!entry) return null;
      return <McpPayloadInspector entry={entry} />;
    }

    if (selection.kind === 'session') {
      const session = snapshot.sessions.find((s) => s.id === selection.id);
      if (!session) return null;
      const isSynced = session.sync_status === 'SYNCED';
      return (
        <div className="flex flex-col gap-4">
          <div className="flex items-center justify-between border-b border-white/[0.06] pb-3">
            <span className="text-[15px] font-semibold text-[#fafafa] font-mono-tabular">
              {session.client}
            </span>
            <GlassBadge tone={isSynced ? 'emerald' : 'amber'}>{session.sync_status}</GlassBadge>
          </div>
          <div className="prop-list font-mono-tabular">
            <div className="prop-row">
              <span className="text-[11px] text-[#8e8e98]">session_id</span>
              <span className="truncate text-[11px] text-[#fafafa]">{session.id}</span>
            </div>
            <div className="prop-row">
              <span className="text-[11px] text-[#8e8e98]">acknowledged_rev</span>
              <span className="text-[11px]">
                <span className={isSynced ? 'text-[#34d399]' : 'text-[#fbbf24]'}>
                  #{session.acknowledged_rev}
                </span>
                <span className="text-[#8e8e98]"> / #{session.current_state_rev}</span>
              </span>
            </div>
            <div className="prop-row">
              <span className="text-[11px] text-[#8e8e98]">packet_id</span>
              <span className="truncate text-[11px] text-[#d4d4d8]">{session.packet_id || '-'}</span>
            </div>
            <div className="prop-row">
              <span className="text-[11px] text-[#8e8e98]">packet_hash</span>
              <span className="truncate text-[11px] text-[#d4d4d8]">{session.packet_hash || '-'}</span>
            </div>
            <div className="prop-row">
              <span className="text-[11px] text-[#8e8e98]">worktree</span>
              <span className="truncate text-[11px] text-[#d4d4d8]">{session.worktree}</span>
            </div>
            <div className="prop-row">
              <span className="text-[11px] text-[#8e8e98]">last_seen</span>
              <span className="text-[11px] text-[#d4d4d8]">{formatShortTime(session.last_seen_at)}</span>
            </div>
          </div>

          <button
            type="button"
            disabled={droppingSessionId === session.id || !writable}
            title={!writable ? readOnlyReason || 'Read-only mode enabled' : 'Drop stale session lock'}
            onClick={() => onDropSession(session.id)}
            className="flex h-8 items-center justify-center gap-1.5 rounded-[6px] border border-[rgba(248,113,113,0.32)] bg-[rgba(248,113,113,0.10)] text-xs font-medium text-[#f87171] transition-colors hover:bg-[rgba(248,113,113,0.18)] disabled:cursor-not-allowed disabled:opacity-45"
          >
            <Trash2 className="h-3.5 w-3.5" strokeWidth={1.5} />
            <span>
              {droppingSessionId === session.id ? 'Dropping session lock…' : 'Drop Session Lock'}
            </span>
          </button>
        </div>
      );
    }

    if (selection.kind === 'node') {
      const node = snapshot.graph.nodes.find((n) => n.id === selection.id);
      if (!node) return null;
      const blast = computeBlastRadius(snapshot.graph, node.id);
      const downstreamNodes = snapshot.graph.nodes.filter(
        (n) => n.id !== node.id && blast.nodes.has(n.id),
      );
      const linkedClaim =
        node.category === 'claim' || node.category === 'evidence'
          ? snapshot.claims.find((c) => c.id === node.ref_id)
          : undefined;
      const originCat =
        node.meta.origin_category === 'ENGINE_VERIFIED' ||
        node.meta.origin_category === 'HUMAN_REPO' ||
        node.meta.origin_category === 'MCP_DEGRADED'
          ? node.meta.origin_category
          : undefined;

      return (
        <div className="flex flex-col gap-4">
          <div className="space-y-1.5 border-b border-white/[0.06] pb-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <GlassBadge tone="zinc">{node.category.toUpperCase()}</GlassBadge>
                {originCat && <OriginBadge category={originCat} compact />}
              </div>
              <GlassBadge tone={statusToTone(node.status)}>{node.status}</GlassBadge>
            </div>
            <h3 className="text-[14px] font-semibold text-[#fafafa] font-mono-tabular">{node.label}</h3>
            <p className="text-xs text-[#a1a1aa] font-mono-tabular">{node.subtitle}</p>
          </div>

          <div className="space-y-2">
            <span className="block text-[11px] font-medium text-[#a1a1aa] font-mono-tabular">
              Downstream Blast Radius ({downstreamNodes.length} impacted)
            </span>
            {downstreamNodes.length === 0 ? (
              <p className="text-xs text-[#8e8e98] font-mono-tabular">
                Terminal node · no downstream dependents.
              </p>
            ) : (
              <div className="divide-y divide-white/[0.06] rounded-[6px] border border-white/[0.08] bg-[#111114]">
                {downstreamNodes.map((dn) => (
                  <div
                    key={dn.id}
                    className="flex items-center justify-between gap-2 px-3 py-1.5 text-[11px] font-mono-tabular"
                  >
                    <span className="truncate text-[#e4e4e7]">{dn.label}</span>
                    <GlassBadge tone={statusToTone(dn.status)}>{dn.status}</GlassBadge>
                  </div>
                ))}
              </div>
            )}
          </div>

          {linkedClaim && <VerbatimCodeViewer claim={linkedClaim} />}
        </div>
      );
    }

    if (selection.kind === 'plan') {
      const plan = (snapshot.plans ?? []).find((p) => p.id === selection.id);
      if (!plan) return null;
      return (
        <div className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-white/[0.06] pb-3">
            <OriginBadge origin={plan.origin} />
            <button
              type="button"
              onClick={() => onOpenVersions('plan', plan.id, plan.title)}
              className="flex items-center gap-1 rounded-[4px] border border-white/[0.1] bg-[#131317] px-2 py-0.5 text-[11px] text-[#34d399] font-mono-tabular hover:border-white/[0.2]"
            >
              <History className="h-3 w-3" strokeWidth={1.5} />
              <span>Versions (v{plan.version})</span>
            </button>
          </div>
          <h3 className="text-[15px] font-semibold text-[#fafafa]">{plan.title}</h3>
          <p className="text-xs leading-relaxed text-[#d4d4d8]">{plan.goal}</p>
        </div>
      );
    }

    return null;
  };

  const headerTitle = () => {
    if (!selection) return { label: 'Inspector', icon: FileSearch };
    switch (selection.kind) {
      case 'task':
        return { label: 'Task & Gate Detail', icon: Layers };
      case 'claim':
        return { label: 'Provenance & Quote Viewer', icon: FileSearch };
      case 'citation':
        return { label: 'Ask Quote & Fingerprint Viewer', icon: Terminal };
      case 'audit':
        return { label: 'MCP Payload Diff Inspector', icon: ShieldAlert };
      case 'session':
        return { label: 'OCC Session Lock', icon: Cpu };
      case 'node':
        return { label: 'Graph Blast-Radius Node', icon: GitFork };
      case 'plan':
        return { label: 'Plan Detail', icon: Layers };
    }
  };

  const { label, icon: HeaderIcon } = headerTitle();

  return (
    <AnimatePresence initial={false}>
      {selection && (
        <motion.aside
          key="inspector-drawer"
          aria-label={label}
          initial={{ opacity: 0, x: 16 }}
          animate={{ opacity: 1, x: 0 }}
          exit={{ opacity: 0, x: 16 }}
          transition={{ duration: 0.16, ease: 'easeOut' }}
          className="flex h-full w-full flex-col overflow-hidden bg-[#0c0c0f]"
        >
          <div className="flex h-11 shrink-0 items-center justify-between border-b border-white/[0.08] px-4">
            <div className="flex items-center gap-2">
              <HeaderIcon className="h-3.5 w-3.5 text-[#34d399]" strokeWidth={1.6} />
              <h2 className="text-xs font-semibold text-[#fafafa]">{label}</h2>
            </div>
            <button
              type="button"
              onClick={onClose}
              aria-label="Close inspector"
              title="Close inspector (Esc)"
              className="flex h-7 w-7 items-center justify-center rounded-[5px] text-[#a1a1aa] transition-colors hover:bg-white/[0.06] hover:text-[#fafafa]"
            >
              <X className="h-3.5 w-3.5" strokeWidth={1.6} />
            </button>
          </div>

          <div className="min-h-0 flex-1 overflow-y-auto p-4">{renderBody()}</div>
        </motion.aside>
      )}
    </AnimatePresence>
  );
}
