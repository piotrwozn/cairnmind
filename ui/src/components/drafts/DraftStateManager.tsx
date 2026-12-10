import { useState } from 'react';
import {
  BookmarkPlus,
  Check,
  ClipboardCopy,
  FileCode2,
  FilePlus2,
  GitFork,
  History,
  ListPlus,
  Lock,
} from 'lucide-react';
import type { DraftModalState } from '@/components/drafts/DraftModals';
import { GlassBadge } from '@/components/glass/GlassBadge';
import { OriginBadge } from '@/components/glass/OriginBadge';
import { formatShortTime } from '@/lib/utils';
import { WORKSPACE_PLAN_NOTE } from '@/lib/workspaceNote';
import type { PlanSummary, UiSnapshot } from '@/types/contracts';

interface DraftStateManagerProps {
  snapshot: UiSnapshot | undefined;
  onOpenModal: (modal: DraftModalState) => void;
  onPreviewBlastRadius: (plan: PlanSummary) => void;
  onOpenPlanVersions: (planId: string) => void;
  onNotify: (msg: string) => void;
}

function buildHandoffBlock(plan: PlanSummary, projectName: string): string {
  const lines = [
    `# Cairnmind Agent Handoff`,
    `- Project: ${projectName}`,
    `- Plan ID: ${plan.id}`,
    `- Version: v${plan.version} (status: ${plan.status})`,
    ...(plan.external_ref ? [`- External Ref: ${plan.external_ref}`] : []),
    `- Title: ${plan.title}`,
    `- Goal: ${plan.goal || 'none'}`,
    `- Linked Files: ${plan.linked_files.length ? plan.linked_files.join(', ') : 'none'}`,
    `- Steps (${plan.steps.length}):`,
    ...plan.steps.map((s, i) => `  ${i + 1}. [${s.key}] ${s.title}`),
    '',
    `Before writing memory or task progress, call Cairnmind MCP \`resume_context\` + \`ack_resume\` and supply \`expected_version: ${plan.version}\`.`,
  ];
  return lines.join('\n');
}

export function DraftStateManager({
  snapshot,
  onOpenModal,
  onPreviewBlastRadius,
  onOpenPlanVersions,
  onNotify,
}: DraftStateManagerProps) {
  const plans = snapshot?.plans ?? [];
  const draftPlans = plans.filter((p) => p.status === 'draft');
  const activePlans = plans.filter((p) => p.status === 'active');
  const archivedPlans = plans.filter((p) => p.status === 'archived');

  const writable = snapshot?.capabilities?.writable ?? true;
  const readOnlyReason = snapshot?.capabilities?.read_only_reason;

  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [handoffPreviewId, setHandoffPreviewId] = useState<string | null>(null);

  const handleCopyHandoff = async (plan: PlanSummary) => {
    const block = buildHandoffBlock(plan, snapshot?.project.name ?? 'cairnmind');
    try {
      await navigator.clipboard.writeText(block);
    } catch {
      // Fallback: still open preview box so engineer can copy manually
    }
    setCopiedId(plan.id);
    setHandoffPreviewId(plan.id);
    onNotify(`Copied agent handoff block for ${plan.id} v${plan.version}.`);
    window.setTimeout(() => setCopiedId((cur) => (cur === plan.id ? null : cur)), 2000);
  };

  const renderPlanCard = (plan: PlanSummary) => {
    const isDraft = plan.status === 'draft';
    const showHandoff = handoffPreviewId === plan.id;
    const isCopied = copiedId === plan.id;

    return (
      <div
        key={plan.id}
        className="flex flex-col gap-2.5 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#09090b] p-3"
      >
        {/* Top Row */}
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div className="min-w-0 flex-1 space-y-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <GlassBadge tone={isDraft ? 'sky' : plan.status === 'active' ? 'emerald' : 'zinc'}>
                {plan.status.toUpperCase()}
              </GlassBadge>
              <OriginBadge origin={plan.origin} compact />
              {plan.external_ref && <GlassBadge tone="zinc">{plan.external_ref}</GlassBadge>}
              <button
                type="button"
                aria-label={`v${plan.version} version history for ${plan.title}`}
                onClick={() => onOpenPlanVersions(plan.id)}
                title="View version history & time-travel diff"
                className="flex min-h-6 items-center gap-1 rounded-[4px] border border-[rgba(255,255,255,0.1)] bg-[#131317] px-1.5 py-0.5 text-[10px] font-mono-tabular text-[#34d399] hover:border-[rgba(52,211,153,0.35)]"
              >
                <History className="h-3 w-3" strokeWidth={1.5} />
                <span>v{plan.version}</span>
              </button>
              <span className="text-[10px] text-[#8e8e98] font-mono-tabular">{plan.id}</span>
            </div>
            <h4 className="text-sm font-semibold text-[#fafafa]">{plan.title}</h4>
            {plan.goal && <p className="text-xs text-[#a1a1aa]">{plan.goal}</p>}
          </div>

          <span className="text-[10px] text-[#8e8e98] font-mono-tabular">
            updated {formatShortTime(plan.updated_at)}
          </span>
        </div>

        {/* Linked Files + Steps Preview */}
        <div className="grid grid-cols-1 gap-2 lg:grid-cols-2">
          <div className="rounded-[4px] border border-[rgba(255,255,255,0.07)] bg-[#0c0c0f] p-2">
            <div className="mb-1 text-[10px] font-medium text-[#8e8e98] font-mono-tabular">
              Steps ({plan.steps.length})
            </div>
            {plan.steps.length === 0 ? (
              <div className="text-[11px] text-[#8e8e98] font-mono-tabular">No steps defined yet.</div>
            ) : (
              <ol className="space-y-1.5 text-[11px] leading-snug text-[#d4d4d8]">
                {plan.steps.map((s, idx) => (
                  <li key={`${plan.id}-${s.key}-${idx}`} className="flex items-start gap-1.5">
                    <span className="shrink-0 text-[#34d399] font-mono-tabular">{idx + 1}.</span>
                    <span className="min-w-0 break-words">
                      <span className="text-[#8e8e98] font-mono-tabular">[{s.key}]</span> {s.title}
                    </span>
                  </li>
                ))}
              </ol>
            )}
          </div>

          <div className="rounded-[4px] border border-[rgba(255,255,255,0.07)] bg-[#0c0c0f] p-2">
            <div className="mb-1 text-[10px] font-medium text-[#8e8e98] font-mono-tabular">
              Linked Files ({plan.linked_files.length})
            </div>
            {plan.linked_files.length === 0 ? (
              <div className="text-[11px] text-[#8e8e98] font-mono-tabular">No linked repository paths.</div>
            ) : (
              <div className="flex flex-wrap gap-1">
                {plan.linked_files.map((fp) => (
                  <span
                    key={fp}
                    className="inline-flex items-center gap-1 rounded-[4px] border border-[rgba(255,255,255,0.08)] bg-[#09090b] px-1.5 py-0.5 text-[10px] text-[#d4d4d8] font-mono-tabular"
                  >
                    <FileCode2 className="h-3 w-3 text-[#34d399]" strokeWidth={1.5} />
                    <span>{fp}</span>
                  </span>
                ))}
              </div>
            )}
          </div>
        </div>

        {/* Copy Handoff Expandable Preview */}
        {showHandoff && (
          <div className="rounded-[4px] border border-[rgba(52,211,153,0.28)] bg-[#0c0c0f] p-2">
            <div className="mb-1 flex items-center justify-between text-[10px] font-mono-tabular text-[#34d399]">
              <span>Ready for Claude Code / Codex / Cursor</span>
              <button
                type="button"
                aria-label={`Hide handoff preview for ${plan.id}`}
                onClick={() => setHandoffPreviewId(null)}
                className="inline-flex min-h-6 items-center rounded-[4px] px-2 text-[#8e8e98] hover:bg-[rgba(255,255,255,0.08)] hover:text-[#fafafa]"
              >
                Hide
              </button>
            </div>
            <pre
              tabIndex={0}
              role="region"
              aria-label={`Agent handoff preview for ${plan.id}`}
              className="max-h-36 overflow-auto whitespace-pre-wrap text-[10px] leading-relaxed text-[#d4d4d8] font-mono-tabular"
            >
              {buildHandoffBlock(plan, snapshot?.project.name ?? 'cairnmind')}
            </pre>
          </div>
        )}

        {/* Action Toolbar */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[rgba(255,255,255,0.07)] pt-2">
          <div className="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              aria-label={`Preview Blast Radius for ${plan.title}`}
              onClick={() => onPreviewBlastRadius(plan)}
              className="flex h-7 items-center gap-1.5 rounded-[5px] border border-[rgba(52,211,153,0.28)] bg-[rgba(52,211,153,0.10)] px-2.5 text-[11px] font-medium text-[#34d399] transition-colors hover:bg-[rgba(52,211,153,0.18)] hover:text-[#fafafa]"
            >
              <GitFork className="h-3.5 w-3.5" strokeWidth={1.5} />
              <span>Preview Blast Radius</span>
            </button>

            <button
              type="button"
              aria-label={`${isCopied ? 'Copied Handoff' : 'Copy Handoff'} for ${plan.title}`}
              onClick={() => void handleCopyHandoff(plan)}
              className="flex h-7 items-center gap-1.5 rounded-[5px] border border-[rgba(255,255,255,0.1)] bg-[#131317] px-2.5 text-[11px] font-medium text-[#d4d4d8] transition-colors hover:border-[rgba(255,255,255,0.18)]"
            >
              {isCopied ? (
                <Check className="h-3.5 w-3.5 text-[#34d399]" strokeWidth={1.5} />
              ) : (
                <ClipboardCopy className="h-3.5 w-3.5 text-[#a1a1aa]" strokeWidth={1.5} />
              )}
              <span>{isCopied ? 'Copied Handoff' : 'Copy Handoff'}</span>
            </button>

            <button
              type="button"
              aria-label={`Versions (v${plan.version}) for ${plan.title}`}
              onClick={() => onOpenPlanVersions(plan.id)}
              className="flex h-7 items-center gap-1.5 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#0c0c0f] px-2.5 text-[11px] font-medium text-[#d4d4d8] transition-colors hover:bg-[#131317]"
            >
              <History className="h-3.5 w-3.5 text-[#a1a1aa]" strokeWidth={1.5} />
              <span>Versions (v{plan.version})</span>
            </button>
          </div>

          <span className="text-[10px] font-mono-tabular text-[#8e8e98]">
            {plan.steps.length} {plan.steps.length === 1 ? 'step' : 'steps'}
          </span>
        </div>
      </div>
    );
  };

  return (
    <div className="flex h-full min-h-0 flex-col overflow-hidden">
      {/* Header Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-white/[0.08] px-4 py-3">
        <div className="flex items-center gap-2.5">
          <FilePlus2 className="h-4 w-4 text-[#34d399]" strokeWidth={1.6} />
          <h2 className="text-[14px] font-semibold tracking-tight text-[#fafafa]">Draft State Manager</h2>
          <span className="hidden text-[11px] text-[#8e8e98] font-mono-tabular md:inline">
            Proposals &amp; Agent Handoff Blocks
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {!writable && (
            <GlassBadge tone="amber">
              <Lock className="h-3 w-3" strokeWidth={1.5} />
              <span>READ-ONLY</span>
            </GlassBadge>
          )}
          <button
            type="button"
            disabled={!writable}
            title={writable ? 'Propose a single independent task' : readOnlyReason || 'Read-only mode'}
            onClick={() => onOpenModal({ kind: 'task' })}
            className="flex h-7 items-center gap-1.5 rounded-[5px] border border-[rgba(255,255,255,0.1)] bg-[#131317] px-2.5 text-xs font-medium text-[#d4d4d8] transition-colors hover:border-[rgba(255,255,255,0.18)] disabled:cursor-not-allowed disabled:opacity-40"
          >
            <ListPlus className="h-3.5 w-3.5 text-[#34d399]" strokeWidth={1.5} />
            <span>Quick Task</span>
          </button>
          <button
            type="button"
            disabled={!writable}
            title={writable ? 'Propose a decision or fact with optional file/line evidence' : readOnlyReason || 'Read-only mode'}
            onClick={() => onOpenModal({ kind: 'fact' })}
            className="flex h-7 items-center gap-1.5 rounded-[5px] border border-[rgba(255,255,255,0.1)] bg-[#131317] px-2.5 text-xs font-medium text-[#d4d4d8] transition-colors hover:border-[rgba(255,255,255,0.18)] disabled:cursor-not-allowed disabled:opacity-40"
          >
            <BookmarkPlus className="h-3.5 w-3.5 text-[#34d399]" strokeWidth={1.5} />
            <span>Add Fact</span>
          </button>
        </div>
      </div>

      {/* Main Content */}
      <div className="min-h-0 flex-1 overflow-y-auto p-3 space-y-4">
        {/* Single clean human-workspace rule notice */}
        <div className="flex items-center gap-2 rounded-[5px] border border-[rgba(52,211,153,0.22)] bg-[#09090b] px-3 py-2 text-[11px] text-[#a1a1aa]">
          <Lock className="h-3.5 w-3.5 shrink-0 text-[#34d399]" strokeWidth={1.5} />
          <span>{WORKSPACE_PLAN_NOTE}</span>
        </div>

        {/* Draft Plans */}
        <section className="space-y-2">
          <div className="flex items-center justify-between">
            <h3 className="text-[11px] font-semibold text-[#34d399] font-mono-tabular">
              Draft Plans ({draftPlans.length}) · Isolated / Non-Blocking
            </h3>
          </div>
          {draftPlans.length === 0 ? (
            <div className="rounded-[5px] border border-dashed border-[rgba(255,255,255,0.08)] p-6 text-center text-xs text-[#8e8e98] font-mono-tabular">
              No draft plans recorded for this project yet.
            </div>
          ) : (
            <div className="flex flex-col gap-2.5">{draftPlans.map(renderPlanCard)}</div>
          )}
        </section>

        {/* Active Plan */}
        {activePlans.length > 0 && (
          <section className="space-y-2">
            <h3 className="text-[11px] font-semibold text-[#34d399] font-mono-tabular">
              Active Plan ({activePlans.length})
            </h3>
            <div className="flex flex-col gap-2.5">{activePlans.map(renderPlanCard)}</div>
          </section>
        )}

        {/* Archived Plans */}
        {archivedPlans.length > 0 && (
          <section className="space-y-2">
            <h3 className="text-[11px] font-semibold text-[#8e8e98] font-mono-tabular">
              Archived Plans ({archivedPlans.length})
            </h3>
            <div className="flex flex-col gap-2.5">{archivedPlans.map(renderPlanCard)}</div>
          </section>
        )}
      </div>
    </div>
  );
}
