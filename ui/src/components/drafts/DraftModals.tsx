import { useEffect, useState } from 'react';
import { AnimatePresence, motion } from 'framer-motion';
import { BookmarkPlus, FileCode2, ListPlus, Loader2, X } from 'lucide-react';
import { createFact, createTask, fetchFileContext } from '@/api/client';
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
  const [factLineStart, setFactLineStart] = useState(1);
  const [factLineEnd, setFactLineEnd] = useState(20);
  const [factQuote, setFactQuote] = useState('');
  const [loadingSnippet, setLoadingSnippet] = useState(false);

  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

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
      setFactLineStart(modal.prefill?.line_start ?? 1);
      setFactLineEnd(modal.prefill?.line_end ?? 20);
      setFactQuote(modal.prefill?.verbatim_quote ?? '');
    }
  }, [modal]);

  const handleLoadQuoteFromFile = async () => {
    if (!factSourcePath.trim()) return;
    setLoadingSnippet(true);
    setErrorMsg(null);
    try {
      const ctx = await fetchFileContext(
        factSourcePath.trim(),
        Math.max(1, factLineStart),
        Math.max(factLineStart, factLineEnd),
      );
      setFactQuote(ctx.lines.map((l) => l.text).join('\n').trim().slice(0, 1200));
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : 'Unable to read snippet');
    } finally {
      setLoadingSnippet(false);
    }
  };

  const handleSubmitTask = async () => {
    if (!taskTitle.trim()) {
      setErrorMsg('Task title is required.');
      return;
    }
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
    if (!factKey.trim() || !factTitle.trim() || !factContent.trim()) {
      setErrorMsg('Key, title, and content are required.');
      return;
    }
    setSubmitting(true);
    setErrorMsg(null);
    try {
      const res = await createFact({
        kind: factKind,
        key: factKey.trim(),
        title: factTitle.trim(),
        content: factContent.trim(),
        source_path: factSourcePath.trim() || null,
        line_start: factLineStart,
        line_end: Math.max(factLineStart, factLineEnd),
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
    <AnimatePresence>
      {modal && (
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.14 }}
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 p-4 backdrop-blur-sm"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) onClose();
          }}
        >
          <motion.div
            initial={{ opacity: 0, scale: 0.98, y: -6 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.98, y: -6 }}
            transition={{ duration: 0.15, ease: 'easeOut' }}
            className="flex max-h-[88vh] w-full max-w-[680px] flex-col overflow-hidden rounded-lg border border-white/[0.12] bg-zinc-900/90 shadow-[0_20px_60px_rgba(0,0,0,0.75),inset_0_1px_0_0_rgba(255,255,255,0.1)] backdrop-blur-2xl"
          >
            {/* Modal Header */}
            <div className="flex h-11 shrink-0 items-center justify-between border-b border-white/[0.08] px-4">
              <div className="flex items-center gap-2">
                {modal.kind === 'task' && <ListPlus className="h-4 w-4 text-sky-400" strokeWidth={1.5} />}
                {modal.kind === 'fact' && <BookmarkPlus className="h-4 w-4 text-sky-400" strokeWidth={1.5} />}
                <span className="text-xs font-semibold text-zinc-100">
                  {modal.kind === 'task'
                    ? 'Quick Single Task (Proposal)'
                    : 'Add Decision / Fact (Proposal)'}
                </span>
              </div>
              <button
                type="button"
                onClick={onClose}
                className="flex h-6 w-6 items-center justify-center rounded text-zinc-400 hover:bg-white/[0.08] hover:text-zinc-100"
              >
                <X className="h-4 w-4" strokeWidth={1.5} />
              </button>
            </div>

            {/* Modal Body */}
            <div className="min-h-0 flex-1 overflow-y-auto p-4 space-y-3">
              {errorMsg && (
                <div className="rounded border border-rose-500/30 bg-rose-500/10 px-3 py-1.5 text-xs text-rose-200">
                  {errorMsg}
                </div>
              )}

              {/* QUICK TASK FORM */}
              {modal.kind === 'task' && (
                <div className="space-y-3">
                  <label className="flex flex-col gap-1">
                    <span className="text-[11px] font-medium text-zinc-400">Task Title *</span>
                    <input
                      type="text"
                      value={taskTitle}
                      onChange={(e) => setTaskTitle(e.target.value)}
                      placeholder="e.g. Add retry backoff test for renamed-back directories"
                      className="h-8 rounded-md border border-white/[0.1] bg-zinc-950/80 px-2.5 text-xs text-zinc-100 focus:border-sky-500/50 focus:outline-none"
                    />
                  </label>

                  <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
                    <label className="flex flex-col gap-1">
                      <span className="text-[11px] font-medium text-zinc-400">Step Key</span>
                      <input
                        type="text"
                        value={taskStepKey}
                        onChange={(e) => setTaskStepKey(e.target.value)}
                        placeholder="auto-generated"
                        className="h-8 rounded-md border border-white/[0.1] bg-zinc-950/80 px-2.5 text-xs text-zinc-100 font-mono-tabular focus:outline-none"
                      />
                    </label>
                    <label className="flex flex-col gap-1">
                      <span className="text-[11px] font-medium text-zinc-400">External ID</span>
                      <input
                        type="text"
                        value={taskExternalRef}
                        onChange={(e) => setTaskExternalRef(e.target.value)}
                        placeholder="JIRA-1235"
                        className="h-8 rounded-md border border-white/[0.1] bg-zinc-950/80 px-2.5 text-xs text-zinc-100 font-mono-tabular focus:outline-none"
                      />
                    </label>
                  </div>
                  <p className="text-[11px] text-zinc-500">{WORKSPACE_PLAN_NOTE}</p>

                  <label className="flex flex-col gap-1">
                    <span className="text-[11px] font-medium text-zinc-400">
                      Scope Files (comma separated)
                    </span>
                    <input
                      type="text"
                      value={taskScope}
                      onChange={(e) => setTaskScope(e.target.value)}
                      placeholder="src/cairnmind/sessions.py, src/cairnmind/plans.py"
                      className="h-8 rounded-md border border-white/[0.1] bg-zinc-950/80 px-2.5 text-xs text-zinc-100 font-mono-tabular focus:outline-none"
                    />
                  </label>

                  <label className="flex flex-col gap-1">
                    <span className="text-[11px] font-medium text-zinc-400">
                      Acceptance Criteria (one per line)
                    </span>
                    <textarea
                      rows={3}
                      value={taskCriteria}
                      onChange={(e) => setTaskCriteria(e.target.value)}
                      placeholder="Unit tests pass on current worktree fingerprint"
                      className="rounded-md border border-white/[0.1] bg-zinc-950/80 p-2 text-xs text-zinc-100 focus:outline-none"
                    />
                  </label>
                </div>
              )}

              {/* ADD FACT / DECISION FORM */}
              {modal.kind === 'fact' && (
                <div className="space-y-3">
                  <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
                    <label className="flex flex-col gap-1">
                      <span className="text-[11px] font-medium text-zinc-400">Kind</span>
                      <select
                        value={factKind}
                        onChange={(e) =>
                          setFactKind(e.target.value as 'fact' | 'decision' | 'constraint')
                        }
                        className="h-8 rounded-md border border-white/[0.1] bg-zinc-950/80 px-2 text-xs text-zinc-100 focus:outline-none"
                      >
                        <option value="fact">fact</option>
                        <option value="decision">decision</option>
                        <option value="constraint">constraint</option>
                      </select>
                    </label>
                    <label className="sm:col-span-2 flex flex-col gap-1">
                      <span className="text-[11px] font-medium text-zinc-400">Memory Key *</span>
                      <input
                        type="text"
                        value={factKey}
                        onChange={(e) => setFactKey(e.target.value)}
                        placeholder="e.g. api.rust_adapter.project_prefix"
                        className="h-8 rounded-md border border-white/[0.1] bg-zinc-950/80 px-2.5 text-xs text-zinc-100 font-mono-tabular focus:outline-none"
                      />
                    </label>
                  </div>

                  <label className="flex flex-col gap-1">
                    <span className="text-[11px] font-medium text-zinc-400">Title *</span>
                    <input
                      type="text"
                      value={factTitle}
                      onChange={(e) => setFactTitle(e.target.value)}
                      placeholder="Concise summary of the project decision or fact"
                      className="h-8 rounded-md border border-white/[0.1] bg-zinc-950/80 px-2.5 text-xs text-zinc-100 focus:outline-none"
                    />
                  </label>

                  <label className="flex flex-col gap-1">
                    <span className="text-[11px] font-medium text-zinc-400">Detail / Rationale *</span>
                    <textarea
                      rows={3}
                      value={factContent}
                      onChange={(e) => setFactContent(e.target.value)}
                      placeholder="Document why this invariant holds or what engineers must know."
                      className="rounded-md border border-white/[0.1] bg-zinc-950/80 p-2 text-xs text-zinc-100 focus:outline-none"
                    />
                  </label>

                  <div className="rounded-md border border-white/[0.08] bg-zinc-950/55 p-2.5 space-y-2">
                    <div className="flex items-center justify-between">
                      <span className="flex items-center gap-1.5 text-[11px] font-medium text-zinc-400">
                        <FileCode2 className="h-3.5 w-3.5 text-sky-400" strokeWidth={1.5} />
                        <span>Optional Code Evidence Anchor</span>
                      </span>
                      <button
                        type="button"
                        disabled={!factSourcePath.trim() || loadingSnippet}
                        onClick={() => void handleLoadQuoteFromFile()}
                        className="flex h-6 items-center gap-1 rounded border border-sky-500/30 bg-sky-500/10 px-2 text-[10px] font-mono-tabular text-sky-300 hover:bg-sky-500/20 disabled:opacity-40"
                      >
                        {loadingSnippet && <Loader2 className="h-3 w-3 animate-spin" />}
                        <span>Load quote from file</span>
                      </button>
                    </div>

                    <div className="grid grid-cols-4 gap-2">
                      <input
                        type="text"
                        list="cairnmind-known-files"
                        value={factSourcePath}
                        onChange={(e) => setFactSourcePath(e.target.value)}
                        placeholder="src/cairnmind/plans.py"
                        className="col-span-2 h-7 rounded border border-white/[0.08] bg-zinc-950 px-2 text-[11px] text-zinc-200 font-mono-tabular focus:outline-none"
                      />
                      <datalist id="cairnmind-known-files">
                        {knownFiles.map((f) => (
                          <option key={f} value={f} />
                        ))}
                      </datalist>
                      <input
                        type="number"
                        min={1}
                        value={factLineStart}
                        onChange={(e) => setFactLineStart(Number(e.target.value) || 1)}
                        placeholder="L start"
                        className="h-7 rounded border border-white/[0.08] bg-zinc-950 px-2 text-[11px] text-zinc-200 font-mono-tabular focus:outline-none"
                      />
                      <input
                        type="number"
                        min={1}
                        value={factLineEnd}
                        onChange={(e) => setFactLineEnd(Number(e.target.value) || 20)}
                        placeholder="L end"
                        className="h-7 rounded border border-white/[0.08] bg-zinc-950 px-2 text-[11px] text-zinc-200 font-mono-tabular focus:outline-none"
                      />
                    </div>

                    <textarea
                      rows={2}
                      value={factQuote}
                      onChange={(e) => setFactQuote(e.target.value)}
                      placeholder="Verbatim code quote (optional — verified against disk SHA-256)"
                      className="w-full rounded border border-white/[0.08] bg-zinc-950 p-2 text-[11px] text-zinc-200 font-mono-tabular focus:outline-none"
                    />
                  </div>
                </div>
              )}
            </div>

            {/* Footer */}
            <div className="flex h-12 shrink-0 items-center justify-between border-t border-white/[0.08] bg-zinc-950/60 px-4">
              <span className="text-[11px] text-zinc-500 font-mono-tabular">
                Saved as a proposal · {WORKSPACE_RECORD_NOTE}
              </span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={onClose}
                  className="h-7 rounded-md border border-white/[0.1] bg-white/[0.03] px-3 text-xs text-zinc-300 hover:bg-white/[0.08]"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  disabled={submitting || !writable}
                  onClick={() => {
                    if (modal.kind === 'task') void handleSubmitTask();
                    else void handleSubmitFact();
                  }}
                  className="flex h-7 items-center gap-1.5 rounded-md border border-sky-500/35 bg-sky-500/15 px-3 text-xs font-medium text-sky-200 transition-colors hover:bg-sky-500/25 disabled:opacity-45"
                >
                  {submitting && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                  <span>
                    {modal.kind === 'task' ? 'Save Task Proposal' : 'Save Proposal'}
                  </span>
                </button>
              </div>
            </div>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}
