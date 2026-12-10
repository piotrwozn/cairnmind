import { useEffect, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  ArrowRight,
  Bot,
  CopyPlus,
  ExternalLink,
  History,
  Loader2,
  ShieldAlert,
  User,
  X,
} from 'lucide-react';
import { cloneVersionAsDraft, fetchVersionHistory } from '@/api/client';
import { GlassBadge } from '@/components/glass/GlassBadge';
import { ModalDialog } from '@/components/glass/ModalDialog';
import { OriginBadge } from '@/components/glass/OriginBadge';
import { cn, formatShortTime } from '@/lib/utils';
import { WORKSPACE_PLAN_NOTE } from '@/lib/workspaceNote';
import type { VersionEntityKind } from '@/types/contracts';

export interface VersionModalTarget {
  kind: VersionEntityKind;
  id: string;
  label?: string;
}

interface VersionHistoryModalProps {
  target: VersionModalTarget | null;
  writable: boolean;
  readOnlyReason?: string | null;
  onClose: () => void;
  onJumpToAudit: (auditId: string) => void;
  onClonedDraft: (message: string) => void;
}

function renderVal(val: unknown): string {
  if (val === null || val === undefined) return '—';
  if (typeof val === 'string') return val;
  try {
    return JSON.stringify(val, null, 2);
  } catch {
    return String(val);
  }
}

export function VersionHistoryModal({
  target,
  writable,
  readOnlyReason,
  onClose,
  onJumpToAudit,
  onClonedDraft,
}: VersionHistoryModalProps) {
  const queryClient = useQueryClient();
  const [fromVersion, setFromVersion] = useState<number | undefined>(undefined);
  const [toVersion, setToVersion] = useState<number | undefined>(undefined);
  const [cloning, setCloning] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  useEffect(() => {
    setFromVersion(undefined);
    setToVersion(undefined);
    setErrorMsg(null);
  }, [target?.kind, target?.id]);

  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ['ui-versions', target?.kind, target?.id, fromVersion, toVersion],
    queryFn: () =>
      fetchVersionHistory(target!.kind, target!.id, fromVersion, toVersion),
    enabled: Boolean(target),
    refetchOnWindowFocus: false,
  });

  const handleCloneAsDraft = async (sourceVersion: number) => {
    if (!target) return;
    setCloning(true);
    setErrorMsg(null);
    try {
      await cloneVersionAsDraft(target.kind, target.id, sourceVersion);
      void queryClient.invalidateQueries({ queryKey: ['ui-snapshot'] });
      void queryClient.invalidateQueries({ queryKey: ['ui-versions'] });
      onClonedDraft(
        `Cloned ${target.kind} ${target.id} v${sourceVersion} as a new Draft (audit history preserved).`,
      );
      onClose();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : 'Failed to clone version as draft');
    } finally {
      setCloning(false);
    }
  };

  return (
    <ModalDialog
      open={Boolean(target)}
      onClose={onClose}
      labelledBy="version-modal-title"
      className="max-w-[780px]"
      innerClassName="max-h-[86vh]"
    >
      {target && (
        <>
          {/* Header */}
          <div className="flex h-11 shrink-0 items-center justify-between border-b border-[rgba(241,245,249,0.08)] px-4">
            <div className="flex min-w-0 items-center gap-2">
              <History className="h-4 w-4 shrink-0 text-[#87afd7]" strokeWidth={1.5} />
              <h2 id="version-modal-title" className="truncate text-xs font-semibold text-[#f1f5f9]">
                Time-Travel Version Switcher &amp; Diff
              </h2>
              <GlassBadge tone="sky">
                {target.kind.toUpperCase()} · {target.id}
              </GlassBadge>
            </div>
            <button
              type="button"
              onClick={onClose}
              aria-label="Close version history modal"
              title="Close (Esc)"
              className="flex h-6 w-6 items-center justify-center rounded-[4px] text-[#8b98a9] transition-colors hover:bg-[rgba(241,245,249,0.08)] hover:text-[#f1f5f9]"
            >
              <X className="h-4 w-4" strokeWidth={1.5} />
            </button>
          </div>

          {isLoading ? (
            <div className="flex h-56 items-center justify-center gap-2 text-xs text-[#8b98a9] font-mono-tabular">
              <Loader2 className="h-4 w-4 animate-spin text-[#87afd7]" strokeWidth={1.5} />
              <span>Loading version snapshots…</span>
            </div>
          ) : isError || !data ? (
            <div
              role="alert"
              className="m-4 flex flex-col items-start gap-2 rounded-[5px] border border-[rgba(244,112,103,0.3)] bg-[rgba(244,112,103,0.1)] p-3 text-xs text-[#f47067]"
            >
              <span>
                {error instanceof Error ? error.message : 'Unable to load version history.'}
              </span>
              <button
                type="button"
                onClick={() => void refetch()}
                className="flex h-7 items-center gap-1.5 rounded-[4px] border border-[rgba(244,112,103,0.35)] bg-[#141820] px-2.5 text-xs text-[#f1f5f9] hover:border-[rgba(244,112,103,0.55)]"
              >
                Retry
              </button>
            </div>
          ) : (
            <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
              {/* Version Selector Bar */}
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[rgba(241,245,249,0.07)] bg-[#0b0e13] px-4 py-2.5">
                <div className="flex flex-wrap items-center gap-2 text-xs font-mono-tabular">
                  <span className="text-[#7b889a]">Compare:</span>
                  <select
                    aria-label="Compare from version"
                    value={data.from_version}
                    onChange={(e) => setFromVersion(Number(e.target.value))}
                    className="h-7 rounded-[4px] border border-[rgba(241,245,249,0.12)] bg-[#101318] px-2 text-xs text-[#f1f5f9] focus:border-[rgba(135,175,215,0.45)]"
                  >
                    {data.versions.map((v) => (
                      <option key={v.version} value={v.version}>
                        v{v.version} ({v.reason})
                      </option>
                    ))}
                  </select>
                  <ArrowRight className="h-3.5 w-3.5 text-[#7b889a]" strokeWidth={1.5} />
                  <select
                    aria-label="Compare to version"
                    value={data.to_version}
                    onChange={(e) => setToVersion(Number(e.target.value))}
                    className="h-7 rounded-[4px] border border-[rgba(241,245,249,0.12)] bg-[#101318] px-2 text-xs text-[#f1f5f9] focus:border-[rgba(135,175,215,0.45)]"
                  >
                    {data.versions.map((v) => (
                      <option key={v.version} value={v.version}>
                        v{v.version} ({v.reason})
                      </option>
                    ))}
                  </select>
                </div>

                {target.kind === 'plan' ? (
                  <span className="text-[11px] text-[#7b889a]">{WORKSPACE_PLAN_NOTE}</span>
                ) : (
                  <button
                    type="button"
                    disabled={!writable || cloning}
                    title={
                      writable
                        ? `Clone v${data.from_version} into a brand-new Draft without mutating audit history`
                        : readOnlyReason || 'Read-only mode enabled'
                    }
                    onClick={() => void handleCloneAsDraft(data.from_version)}
                    className="flex h-7 items-center gap-1.5 rounded-[5px] border border-[rgba(135,175,215,0.35)] bg-[rgba(30,74,120,0.24)] px-2.5 text-xs font-medium text-[#f1f5f9] transition-colors hover:bg-[rgba(30,74,120,0.4)] disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    <CopyPlus className="h-3.5 w-3.5 text-[#87afd7]" strokeWidth={1.5} />
                    <span>
                      {cloning ? 'Cloning…' : `Clone v${data.from_version} as Draft`}
                    </span>
                  </button>
                )}
              </div>

              {errorMsg && (
                <div
                  role="alert"
                  className="mx-4 mt-3 rounded-[5px] border border-[rgba(244,112,103,0.3)] bg-[rgba(244,112,103,0.1)] px-3 py-1.5 text-xs text-[#f47067]"
                >
                  {errorMsg}
                </div>
              )}

              <div className="grid min-h-0 flex-1 grid-cols-1 divide-y divide-[rgba(241,245,249,0.07)] overflow-hidden md:grid-cols-5 md:divide-x md:divide-y-0">
                {/* Left: Version Timeline */}
                <div className="space-y-2 overflow-y-auto p-3 md:col-span-2">
                  <h3 className="text-[10px] font-semibold uppercase tracking-wider text-[#7b889a]">
                    Version History ({data.versions.length})
                  </h3>
                  {[...data.versions].reverse().map((entry) => {
                    const isFrom = entry.version === data.from_version;
                    const isTo = entry.version === data.to_version;
                    return (
                      <div
                        key={entry.version}
                        className={cn(
                          'flex flex-col gap-1.5 rounded-[5px] border p-2.5 text-xs transition-colors',
                          isFrom || isTo
                            ? 'border-[rgba(135,175,215,0.38)] bg-[rgba(30,74,120,0.2)]'
                            : 'border-[rgba(241,245,249,0.08)] bg-[#101318]',
                        )}
                      >
                        <div className="flex flex-wrap items-center justify-between gap-1.5">
                          <div className="flex items-center gap-1.5">
                            <span className="font-semibold text-[#87afd7] font-mono-tabular">
                              v{entry.version}
                            </span>
                            {isFrom && <GlassBadge tone="amber">FROM</GlassBadge>}
                            {isTo && <GlassBadge tone="emerald">TO</GlassBadge>}
                          </div>
                          <span className="text-[10px] text-[#7b889a] font-mono-tabular">
                            {formatShortTime(entry.timestamp)}
                          </span>
                        </div>

                        <div className="flex flex-wrap items-center gap-1.5">
                          <GlassBadge tone={entry.actor_type === 'human' ? 'sky' : 'zinc'}>
                            {entry.actor_type === 'human' ? (
                              <User className="h-2.5 w-2.5" strokeWidth={1.5} />
                            ) : (
                              <Bot className="h-2.5 w-2.5" strokeWidth={1.5} />
                            )}
                            <span>
                              {entry.actor_type === 'human' ? 'Human' : 'Agent'} ·{' '}
                              {entry.actor_label}
                            </span>
                          </GlassBadge>
                          <OriginBadge origin={entry.origin} compact />
                        </div>

                        <p className="text-[11px] text-[#d8dee6]">{entry.summary}</p>

                        <div className="flex flex-wrap items-center justify-between gap-1.5 pt-0.5">
                          <div className="flex items-center gap-1">
                            <button
                              type="button"
                              aria-label={`Set From (v${entry.version})`}
                              onClick={() => setFromVersion(entry.version)}
                              className="inline-flex min-h-6 items-center rounded-[4px] border border-[rgba(241,245,249,0.1)] bg-[#141820] px-2 py-0.5 text-[10px] text-[#d8dee6] font-mono-tabular hover:border-[rgba(241,245,249,0.2)] hover:text-[#f1f5f9]"
                            >
                              Set From
                            </button>
                            <button
                              type="button"
                              aria-label={`Set To (v${entry.version})`}
                              onClick={() => setToVersion(entry.version)}
                              className="inline-flex min-h-6 items-center rounded-[4px] border border-[rgba(241,245,249,0.1)] bg-[#141820] px-2 py-0.5 text-[10px] text-[#d8dee6] font-mono-tabular hover:border-[rgba(241,245,249,0.2)] hover:text-[#f1f5f9]"
                            >
                              Set To
                            </button>
                          </div>

                          {entry.audit_entry_id && (
                            <button
                              type="button"
                              aria-label={`Inspect audit entry ${entry.audit_entry_id}`}
                              title={`Inspect audit entry ${entry.audit_entry_id} in Guardrail Audit`}
                              onClick={() => {
                                onClose();
                                onJumpToAudit(entry.audit_entry_id!);
                              }}
                              className="inline-flex min-h-6 items-center gap-1 rounded-[4px] border border-[rgba(244,112,103,0.28)] bg-[rgba(244,112,103,0.1)] px-1.5 py-0.5 text-[10px] text-[#f47067] font-mono-tabular hover:bg-[rgba(244,112,103,0.2)]"
                            >
                              <ShieldAlert className="h-2.5 w-2.5" strokeWidth={1.5} />
                              <span>{entry.audit_entry_id}</span>
                              <ExternalLink className="h-2.5 w-2.5" strokeWidth={1.5} />
                            </button>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>

                {/* Right: Diff Output */}
                <div className="space-y-2.5 overflow-y-auto p-3 md:col-span-3">
                  <div className="flex items-center justify-between">
                    <h3 className="text-[10px] font-semibold uppercase tracking-wider text-[#7b889a]">
                      Diff: v{data.from_version} -&gt; v{data.to_version} ({data.diff.length} fields changed)
                    </h3>
                  </div>

                  {data.diff.length === 0 ? (
                    <div className="rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#101318] p-4 text-center text-xs text-[#7b889a] font-mono-tabular">
                      No structural field differences between v{data.from_version} and v{data.to_version}.
                    </div>
                  ) : (
                    <div className="space-y-2">
                      {data.diff.map((row) => (
                        <div
                          key={row.field}
                          className="rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#0b0e13] p-2.5 text-[11px] font-mono-tabular"
                        >
                          <div className="mb-1.5 flex items-center justify-between">
                            <span className="font-semibold text-[#87afd7]">{row.field}</span>
                            <GlassBadge
                              tone={
                                row.change_type === 'added'
                                  ? 'emerald'
                                  : row.change_type === 'removed'
                                    ? 'rose'
                                    : 'amber'
                              }
                            >
                              {row.change_type.toUpperCase()}
                            </GlassBadge>
                          </div>
                          <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                            <div className="rounded-[4px] border border-[rgba(244,112,103,0.22)] bg-[rgba(244,112,103,0.06)] p-2">
                              <div className="text-[10px] text-[#f47067]">v{data.from_version}</div>
                              <pre
                                tabIndex={0}
                                role="region"
                                aria-label={`${row.field} v${data.from_version} value`}
                                className="mt-1 max-h-36 overflow-auto whitespace-pre-wrap break-words text-[10px] text-[#d8dee6]"
                              >
                                {renderVal(row.before)}
                              </pre>
                            </div>
                            <div className="rounded-[4px] border border-[rgba(143,208,138,0.22)] bg-[rgba(143,208,138,0.06)] p-2">
                              <div className="text-[10px] text-[#8fd08a]">v{data.to_version}</div>
                              <pre
                                tabIndex={0}
                                role="region"
                                aria-label={`${row.field} v${data.to_version} value`}
                                className="mt-1 max-h-36 overflow-auto whitespace-pre-wrap break-words text-[10px] text-[#f1f5f9]"
                              >
                                {renderVal(row.after)}
                              </pre>
                            </div>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            </div>
          )}
        </>
      )}
    </ModalDialog>
  );
}
