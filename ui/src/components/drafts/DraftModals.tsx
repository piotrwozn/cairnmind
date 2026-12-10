import { useEffect, useState } from 'react';
import { BookmarkPlus, FileCode2, ListPlus, Loader2, X } from 'lucide-react';
import { createFact, createTask, fetchFileContext } from '@/api/client';
import { ModalDialog } from '@/components/glass/ModalDialog';
import { WORKSPACE_PLAN_NOTE, WORKSPACE_RECORD_NOTE } from '@/lib/workspaceNote';
import type { UiSnapshot } from '@/types/contracts';

export type DraftModalState =
  | { kind: 'task' }
  | {
      kind: 'fact';
      prefill?: {
        kind?: 'fact' | 'decision' | 'constraint';
        key?: string;
        title?: string;
        content?: string;
        source_path?: string;
        line_start?: number;
        line_end?: number;
        verbatim_quote?: string;
      };
    }
  | null;

interface DraftModalsProps {
  modal: DraftModalState;
  snapshot: UiSnapshot | undefined;
  onClose: () => void;
  onSuccess: (message: string) => void;
}

const INPUT_CLASS =
  'h-8 rounded-[5px] border border-[rgba(241,245,249,0.1)] bg-[#0b0e13] px-2.5 text-xs text-[#f1f5f9] placeholder:text-[#7b889a] focus:border-[rgba(135,175,215,0.5)]';

function parseLineNumber(value: string, fallback: number): number {
  const parsed = Number.parseInt(value, 10);
  return Number.isFinite(parsed) && parsed >= 1 ? parsed : fallback;
}

export function DraftModals({ modal, snapshot, onClose, onSuccess }: DraftModalsProps) {
  const writable = snapshot?.capabilities?.writable ?? true;

  // Task state
  const [taskTitle, setTaskTitle] = useState('');
  const [taskStepKey, setTaskStepKey] = useState('');
  const [taskExternalRef, setTaskExternalRef] = useState('');
  const [taskScope, setTaskScope] = useState('');
  const [taskCriteria, setTaskCriteria] = useState('');

  // Fact state
  const [factKind, setFactKind] = useState<'fact' | 'decision' | 'constraint'>('fact');
  const [factKey, setFactKey] = useState('');
  const [factTitle, setFactTitle] = useState('');
  const [factContent, setFactContent] = useState('');
  const [factSourcePath, setFactSourcePath] = useState('');
  const [factLineStart, setFactLineStart] = useState('1');
  const [factLineEnd, setFactLineEnd] = useState('20');
  const [factQuote, setFactQuote] = useState('');
  const [loadingSnippet, setLoadingSnippet] = useState(false);

  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [invalidFields, setInvalidFields] = useState<{
    taskTitle?: boolean;
    factKey?: boolean;
    factTitle?: boolean;
    factContent?: boolean;
  }>({});

  const knownFiles = Array.from(
    new Set([
      ...(snapshot?.graph.nodes
        .filter((n) => n.category === 'source_file')
        .map((n) => n.ref_id) ?? []),
      ...(snapshot?.claims.map((c) => c.source_path).filter(Boolean) ?? []),
    ]),
  ).sort();

  useEffect(() => {
    setErrorMsg(null);
    setInvalidFields({});
    if (!modal) return;

    if (modal.kind === 'task') {
      setTaskTitle('');
      setTaskStepKey('');
      setTaskExternalRef('');
      setTaskScope('');
      setTaskCriteria('');
    } else if (modal.kind === 'fact') {
      setFactKind(modal.prefill?.kind ?? 'fact');
      setFactKey(modal.prefill?.key ?? '');
      setFactTitle(modal.prefill?.title ?? '');
      setFactContent(modal.prefill?.content ?? '');
      setFactSourcePath(modal.prefill?.source_path ?? '');
      setFactLineStart(String(modal.prefill?.line_start ?? 1));
      setFactLineEnd(String(modal.prefill?.line_end ?? 20));
      setFactQuote(modal.prefill?.verbatim_quote ?? '');
    }
  }, [modal]);

  const handleLoadQuoteFromFile = async () => {
    if (!factSourcePath.trim()) return;
    setLoadingSnippet(true);
    setErrorMsg(null);
    try {
      const start = parseLineNumber(factLineStart, 1);
      const end = Math.max(start, parseLineNumber(factLineEnd, 20));
      const ctx = await fetchFileContext(factSourcePath.trim(), start, end);
      setFactQuote(ctx.lines.map((l) => l.text).join('\n').trim().slice(0, 1200));
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : 'Unable to read snippet');
    } finally {
      setLoadingSnippet(false);
    }
  };

  const handleSubmitTask = async () => {
    if (!taskTitle.trim()) {
      setInvalidFields({ taskTitle: true });
      setErrorMsg('Task title is required.');
      return;
    }
    setInvalidFields({});
    setSubmitting(true);
    setErrorMsg(null);
    try {
      const res = await createTask({
        title: taskTitle.trim(),
        step_key: taskStepKey.trim() || undefined,
        external_ref: taskExternalRef.trim() || null,
        scope: taskScope
          .split(',')
          .map((s) => s.trim())
          .filter(Boolean),
        acceptance_criteria: taskCriteria
          .split('\n')
          .map((s) => s.trim())
          .filter(Boolean),
        status: 'draft',
        expected_version: snapshot?.state_rev ?? 0,
      });
      onSuccess(`Saved proposed task ${res.task.id}.`);
      onClose();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : 'Failed to create task');
    } finally {
      setSubmitting(false);
    }
  };

  const handleSubmitFact = async () => {
    const nextInvalid = {
      factKey: !factKey.trim(),
      factTitle: !factTitle.trim(),
      factContent: !factContent.trim(),
    };
    if (nextInvalid.factKey || nextInvalid.factTitle || nextInvalid.factContent) {
      setInvalidFields(nextInvalid);
      setErrorMsg('Key, title, and content are required.');
      return;
    }
    setInvalidFields({});
    setSubmitting(true);
    setErrorMsg(null);
    try {
      const start = parseLineNumber(factLineStart, 1);
      const end = Math.max(start, parseLineNumber(factLineEnd, 20));
      const res = await createFact({
        kind: factKind,
        key: factKey.trim(),
        title: factTitle.trim(),
        content: factContent.trim(),
        source_path: factSourcePath.trim() || null,
        line_start: start,
        line_end: end,
        verbatim_quote: factQuote.trim(),
        expected_version: snapshot?.state_rev ?? 0,
      });
      onSuccess(`Recorded ${res.claim.kind} '${res.claim.key}' as a proposal.`);
      onClose();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : 'Failed to save fact');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <ModalDialog
      open={Boolean(modal)}
      onClose={onClose}
      labelledBy="draft-modal-title"
      className="max-w-[680px]"
      innerClassName="max-h-[88vh]"
    >
      {modal && (
        <>
          {/* Modal Header */}
          <div className="flex h-11 shrink-0 items-center justify-between border-b border-[rgba(241,245,249,0.08)] px-4">
            <div className="flex items-center gap-2">
              {modal.kind === 'task' && <ListPlus className="h-4 w-4 text-[#87afd7]" strokeWidth={1.5} />}
              {modal.kind === 'fact' && <BookmarkPlus className="h-4 w-4 text-[#87afd7]" strokeWidth={1.5} />}
              <h2 id="draft-modal-title" className="text-xs font-semibold text-[#f1f5f9]">
                {modal.kind === 'task'
                  ? 'Quick Single Task (Proposal)'
                  : 'Add Decision / Fact (Proposal)'}
              </h2>
            </div>
            <button
              type="button"
              onClick={onClose}
              aria-label="Close modal"
              title="Close (Esc)"
              className="flex h-6 w-6 items-center justify-center rounded-[4px] text-[#8b98a9] transition-colors hover:bg-[rgba(241,245,249,0.08)] hover:text-[#f1f5f9]"
            >
              <X className="h-4 w-4" strokeWidth={1.5} />
            </button>
          </div>

          {/* Modal Body & Footer inside Form */}
          <form
            onSubmit={(e) => {
              e.preventDefault();
              if (modal.kind === 'task') void handleSubmitTask();
              else void handleSubmitFact();
            }}
            className="flex min-h-0 flex-1 flex-col overflow-hidden"
          >
          <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-4">
            {errorMsg && (
              <div
                id="draft-modal-error"
                role="alert"
                className="rounded-[5px] border border-[rgba(244,112,103,0.3)] bg-[rgba(244,112,103,0.1)] px-3 py-1.5 text-xs text-[#f47067]"
              >
                {errorMsg}
              </div>
            )}

            {/* QUICK TASK FORM */}
            {modal.kind === 'task' && (
              <div className="space-y-3">
                <label className="flex flex-col gap-1">
                  <span className="text-[11px] font-medium text-[#8b98a9]">Task Title *</span>
                  <input
                    type="text"
                    autoFocus
                    required
                    aria-invalid={Boolean(invalidFields.taskTitle)}
                    aria-describedby={invalidFields.taskTitle && errorMsg ? 'draft-modal-error' : undefined}
                    value={taskTitle}
                    onChange={(e) => {
                      setTaskTitle(e.target.value);
                      if (invalidFields.taskTitle && e.target.value.trim()) {
                        setInvalidFields((prev) => ({ ...prev, taskTitle: false }));
                      }
                    }}
                    placeholder="e.g. Add retry backoff test for renamed-back directories"
                    className={INPUT_CLASS}
                  />
                </label>

                <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                  <label className="flex flex-col gap-1">
                    <span className="text-[11px] font-medium text-[#8b98a9]">Step Key</span>
                    <input
                      type="text"
                      value={taskStepKey}
                      onChange={(e) => setTaskStepKey(e.target.value)}
                      placeholder="auto-generated"
                      className={`${INPUT_CLASS} font-mono-tabular`}
                    />
                  </label>
                  <label className="flex flex-col gap-1">
                    <span className="text-[11px] font-medium text-[#8b98a9]">External ID</span>
                    <input
                      type="text"
                      value={taskExternalRef}
                      onChange={(e) => setTaskExternalRef(e.target.value)}
                      placeholder="JIRA-1235"
                      className={`${INPUT_CLASS} font-mono-tabular`}
                    />
                  </label>
                </div>
                <p className="text-[11px] text-[#7b889a]">{WORKSPACE_PLAN_NOTE}</p>

                <label className="flex flex-col gap-1">
                  <span className="text-[11px] font-medium text-[#8b98a9]">
                    Scope Files (comma separated)
                  </span>
                  <input
                    type="text"
                    value={taskScope}
                    onChange={(e) => setTaskScope(e.target.value)}
                    placeholder="src/cairnmind/sessions.py, src/cairnmind/plans.py"
                    className={`${INPUT_CLASS} font-mono-tabular`}
                  />
                </label>

                <label className="flex flex-col gap-1">
                  <span className="text-[11px] font-medium text-[#8b98a9]">
                    Acceptance Criteria (one per line)
                  </span>
                  <textarea
                    rows={3}
                    value={taskCriteria}
                    onChange={(e) => setTaskCriteria(e.target.value)}
                    placeholder="Unit tests pass on current worktree fingerprint"
                    className="rounded-[5px] border border-[rgba(241,245,249,0.1)] bg-[#0b0e13] p-2 text-xs text-[#f1f5f9] placeholder:text-[#7b889a] focus:border-[rgba(135,175,215,0.5)]"
                  />
                </label>
              </div>
            )}

            {/* ADD FACT / DECISION FORM */}
            {modal.kind === 'fact' && (
              <div className="space-y-3">
                <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
                  <label className="flex flex-col gap-1">
                    <span className="text-[11px] font-medium text-[#8b98a9]">Kind</span>
                    <select
                      autoFocus
                      value={factKind}
                      onChange={(e) =>
                        setFactKind(e.target.value as 'fact' | 'decision' | 'constraint')
                      }
                      className="h-8 rounded-[5px] border border-[rgba(241,245,249,0.1)] bg-[#0b0e13] px-2 text-xs text-[#f1f5f9] focus:border-[rgba(135,175,215,0.5)]"
                    >
                      <option value="fact">fact</option>
                      <option value="decision">decision</option>
                      <option value="constraint">constraint</option>
                    </select>
                  </label>
                  <label className="flex flex-col gap-1 sm:col-span-2">
                    <span className="text-[11px] font-medium text-[#8b98a9]">Memory Key *</span>
                    <input
                      type="text"
                      required
                      aria-invalid={Boolean(invalidFields.factKey)}
                      aria-describedby={invalidFields.factKey && errorMsg ? 'draft-modal-error' : undefined}
                      value={factKey}
                      onChange={(e) => {
                        setFactKey(e.target.value);
                        if (invalidFields.factKey && e.target.value.trim()) {
                          setInvalidFields((prev) => ({ ...prev, factKey: false }));
                        }
                      }}
                      placeholder="e.g. api.rust_adapter.project_prefix"
                      className={`${INPUT_CLASS} font-mono-tabular`}
                    />
                  </label>
                </div>

                <label className="flex flex-col gap-1">
                  <span className="text-[11px] font-medium text-[#8b98a9]">Title *</span>
                  <input
                    type="text"
                    required
                    aria-invalid={Boolean(invalidFields.factTitle)}
                    aria-describedby={invalidFields.factTitle && errorMsg ? 'draft-modal-error' : undefined}
                    value={factTitle}
                    onChange={(e) => {
                      setFactTitle(e.target.value);
                      if (invalidFields.factTitle && e.target.value.trim()) {
                        setInvalidFields((prev) => ({ ...prev, factTitle: false }));
                      }
                    }}
                    placeholder="Concise summary of the project decision or fact"
                    className={INPUT_CLASS}
                  />
                </label>

                <label className="flex flex-col gap-1">
                  <span className="text-[11px] font-medium text-[#8b98a9]">Detail / Rationale *</span>
                  <textarea
                    rows={3}
                    required
                    aria-invalid={Boolean(invalidFields.factContent)}
                    aria-describedby={invalidFields.factContent && errorMsg ? 'draft-modal-error' : undefined}
                    value={factContent}
                    onChange={(e) => {
                      setFactContent(e.target.value);
                      if (invalidFields.factContent && e.target.value.trim()) {
                        setInvalidFields((prev) => ({ ...prev, factContent: false }));
                      }
                    }}
                    placeholder="Document why this invariant holds or what engineers must know."
                    className="rounded-[5px] border border-[rgba(241,245,249,0.1)] bg-[#0b0e13] p-2 text-xs text-[#f1f5f9] placeholder:text-[#7b889a] focus:border-[rgba(135,175,215,0.5)]"
                  />
                </label>

                <div className="space-y-2 rounded-[5px] border border-[rgba(241,245,249,0.08)] bg-[#101318] p-2.5">
                  <div className="flex items-center justify-between">
                    <span className="flex items-center gap-1.5 text-[11px] font-medium text-[#8b98a9]">
                      <FileCode2 className="h-3.5 w-3.5 text-[#87afd7]" strokeWidth={1.5} />
                      <span>Optional Code Evidence Anchor</span>
                    </span>
                    <button
                      type="button"
                      disabled={!factSourcePath.trim() || loadingSnippet}
                      onClick={() => void handleLoadQuoteFromFile()}
                      className="flex h-6 items-center gap-1 rounded-[4px] border border-[rgba(135,175,215,0.28)] bg-[rgba(30,74,120,0.24)] px-2 text-[10px] font-mono-tabular text-[#87afd7] hover:bg-[rgba(30,74,120,0.4)] hover:text-[#f1f5f9] disabled:opacity-40"
                    >
                      {loadingSnippet && <Loader2 className="h-3 w-3 animate-spin" />}
                      <span>Load quote from file</span>
                    </button>
                  </div>

                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-4">
                    <label className="flex flex-col gap-1 sm:col-span-2">
                      <span className="text-[11px] font-medium text-[#8b98a9]">
                        Source File Path
                      </span>
                      <input
                        type="text"
                        list="cairnmind-known-files"
                        value={factSourcePath}
                        onChange={(e) => setFactSourcePath(e.target.value)}
                        placeholder="src/cairnmind/plans.py"
                        className="h-7 rounded-[4px] border border-[rgba(241,245,249,0.1)] bg-[#0b0e13] px-2 text-[11px] text-[#d8dee6] font-mono-tabular placeholder:text-[#7b889a] focus:border-[rgba(135,175,215,0.5)]"
                      />
                    </label>
                    <datalist id="cairnmind-known-files">
                      {knownFiles.map((f) => (
                        <option key={f} value={f} />
                      ))}
                    </datalist>
                    <label className="flex flex-col gap-1">
                      <span className="text-[11px] font-medium text-[#8b98a9]">Start Line</span>
                      <input
                        type="number"
                        min={1}
                        value={factLineStart}
                        onChange={(e) => setFactLineStart(e.target.value)}
                        onBlur={() =>
                          setFactLineStart((cur) => String(parseLineNumber(cur, 1)))
                        }
                        placeholder="1"
                        className="h-7 rounded-[4px] border border-[rgba(241,245,249,0.1)] bg-[#0b0e13] px-2 text-[11px] text-[#d8dee6] font-mono-tabular placeholder:text-[#7b889a] focus:border-[rgba(135,175,215,0.5)]"
                      />
                    </label>
                    <label className="flex flex-col gap-1">
                      <span className="text-[11px] font-medium text-[#8b98a9]">End Line</span>
                      <input
                        type="number"
                        min={1}
                        value={factLineEnd}
                        onChange={(e) => setFactLineEnd(e.target.value)}
                        onBlur={() =>
                          setFactLineEnd((cur) => String(parseLineNumber(cur, 20)))
                        }
                        placeholder="20"
                        className="h-7 rounded-[4px] border border-[rgba(241,245,249,0.1)] bg-[#0b0e13] px-2 text-[11px] text-[#d8dee6] font-mono-tabular placeholder:text-[#7b889a] focus:border-[rgba(135,175,215,0.5)]"
                      />
                    </label>
                  </div>

                  <label className="flex flex-col gap-1">
                    <span className="text-[11px] font-medium text-[#8b98a9]">
                      Verbatim Code Quote
                    </span>
                    <textarea
                      rows={2}
                      value={factQuote}
                      onChange={(e) => setFactQuote(e.target.value)}
                      placeholder="Verbatim code quote (optional · verified against disk SHA-256)"
                      className="w-full rounded-[4px] border border-[rgba(241,245,249,0.1)] bg-[#0b0e13] p-2 text-[11px] text-[#d8dee6] font-mono-tabular placeholder:text-[#7b889a] focus:border-[rgba(135,175,215,0.5)]"
                    />
                  </label>
                </div>
              </div>
            )}
          </div>

          {/* Footer */}
          <div className="flex min-h-12 shrink-0 flex-wrap items-center justify-between gap-2 border-t border-[rgba(241,245,249,0.08)] bg-[#0b0e13] px-4 py-2">
            <span className="min-w-0 flex-1 text-[11px] text-[#7b889a] font-mono-tabular">
              Saved as a proposal · {WORKSPACE_RECORD_NOTE}
            </span>
            <div className="flex shrink-0 items-center gap-2">
              <button
                type="button"
                onClick={onClose}
                className="h-7 whitespace-nowrap rounded-[5px] border border-[rgba(241,245,249,0.12)] bg-[#141820] px-3 text-xs text-[#d8dee6] transition-colors hover:border-[rgba(241,245,249,0.2)] hover:text-[#f1f5f9]"
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={submitting || !writable}
                className="flex h-7 items-center gap-1.5 whitespace-nowrap rounded-[5px] border border-[rgba(135,175,215,0.35)] bg-[rgba(30,74,120,0.28)] px-3 text-xs font-medium text-[#f1f5f9] transition-colors hover:bg-[rgba(30,74,120,0.45)] disabled:opacity-45"
              >
                {submitting && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                <span>
                  {modal.kind === 'task' ? 'Save Task Proposal' : 'Save Proposal'}
                </span>
              </button>
            </div>
          </div>
          </form>
        </>
      )}
    </ModalDialog>
  );
}
