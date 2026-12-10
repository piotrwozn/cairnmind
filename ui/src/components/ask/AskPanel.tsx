import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  BookmarkPlus,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  ExternalLink,
  FileCode2,
  HelpCircle,
  History,
  Loader2,
  Send,
  Square,
  Terminal,
  Trash2,
  WifiOff,
} from 'lucide-react';
import { askCockpit, getCockpitAdapter } from '@/api/client';
import { GlassBadge } from '@/components/glass/GlassBadge';
import { OriginBadge } from '@/components/glass/OriginBadge';
import { cn, formatShortTime, shortHash } from '@/lib/utils';
import type {
  AskCitation,
  AskResponse,
  AskVerifierMode,
  UiSnapshot,
} from '@/types/contracts';

const ONBOARDING_PROMPTS: Array<{
  title: string;
  query: string;
  tag: string;
}> = [
  {
    title: 'Architecture & Data Flow',
    query: 'What are the core components and data flow?',
    tag: 'Onboarding',
  },
  {
    title: 'Recent Architecture Decisions',
    query: 'What architecture decisions were recently detected in this project?',
    tag: 'Decisions',
  },
  {
    title: 'Stale Tasks & Evidence',
    query: 'Which tasks or evidence claims are currently stale?',
    tag: 'Staleness',
  },
  {
    title: 'Hard UNKNOWN Test (Refuse Unverified)',
    query: 'How does the Stripe billing and Kubernetes cluster integration work?',
    tag: 'Refusal Gate',
  },
];

interface AskPanelProps {
  snapshot: UiSnapshot | undefined;
  initialQuery?: string | null;
  onConsumeInitialQuery?: () => void;
  changedFingerprints: Readonly<Record<string, string>>;
  liveStaleClaimIds: ReadonlySet<string>;
  onSelectCitation: (citation: AskCitation) => void;
  onPinAsFact: (answer: AskResponse) => void;
  compact?: boolean;
}

function storageKeyFor(projectId: string | undefined): string | null {
  return projectId ? `cairnmind:ask-history:${projectId}` : null;
}

function readAskHistory(key: string | null): AskResponse[] {
  if (!key) return [];
  try {
    const raw = window.sessionStorage.getItem(key);
    const parsed = raw ? (JSON.parse(raw) as unknown) : [];
    return Array.isArray(parsed) ? (parsed as AskResponse[]) : [];
  } catch {
    return [];
  }
}

export function AskPanel({
  snapshot,
  initialQuery,
  onConsumeInitialQuery,
  changedFingerprints,
  liveStaleClaimIds,
  onSelectCitation,
  onPinAsFact,
  compact = false,
}: AskPanelProps) {
  const storageKey = storageKeyFor(snapshot?.project.id);
  const projectId = snapshot?.project.id;
  const [query, setQuery] = useState('');
  const [scope, setScope] = useState('');
  const [verifierMode, setVerifierMode] = useState<AskVerifierMode>('auto');
  const [rawHistory, setHistory] = useState<AskResponse[]>(() => readAskHistory(storageKey));
  const [hydratedKey, setHydratedKey] = useState<string | null>(() => storageKey);
  const [rawActiveAnswerId, setActiveAnswerId] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [rawErrorMsg, setErrorMsg] = useState<string | null>(null);
  const [expandedCitations, setExpandedCitations] = useState<Record<string, boolean>>({});
  const citationsListId = useId();
  const abortRef = useRef<AbortController | null>(null);
  const currentProjectIdRef = useRef<string | undefined>(projectId);
  const prevStorageKeyRef = useRef<string | null>(storageKey);
  currentProjectIdRef.current = projectId;

  const isSynced = hydratedKey === storageKey;
  const history = useMemo(
    () => (isSynced ? rawHistory : readAskHistory(storageKey)),
    [isSynced, rawHistory, storageKey],
  );
  const activeAnswerId = isSynced ? rawActiveAnswerId : null;
  const errorMsg = isSynced ? rawErrorMsg : null;

  const writable = snapshot?.capabilities?.writable ?? true;
  const readOnlyReason = snapshot?.capabilities?.read_only_reason;
  const llmConfigured = snapshot?.capabilities?.llm_configured ?? true;
  const adapter = getCockpitAdapter();
  const isMock = adapter.mode === 'mock';

  useEffect(() => {
    const prevKey = prevStorageKeyRef.current;
    prevStorageKeyRef.current = storageKey;
    if (prevKey !== null && prevKey !== storageKey && abortRef.current) {
      abortRef.current.abort();
      abortRef.current = null;
      setLoading(false);
    }
  }, [storageKey]);

  useEffect(() => {
    if (!storageKey) {
      return;
    }
    if (hydratedKey === storageKey) {
      return;
    }
    const loaded = readAskHistory(storageKey);
    const wasUnbound = hydratedKey === null;
    setHistory((prev) => {
      if (wasUnbound && prev.length > 0) {
        const seen = new Set(prev.map((item) => item.id));
        return [...prev, ...loaded.filter((item) => !seen.has(item.id))].slice(0, 20);
      }
      return loaded;
    });
    if (!wasUnbound) {
      setActiveAnswerId(loaded[0]?.id ?? null);
      setErrorMsg(null);
    }
    setHydratedKey(storageKey);
  }, [hydratedKey, storageKey]);

  useEffect(() => {
    if (!storageKey || !isSynced) {
      return;
    }
    try {
      window.sessionStorage.setItem(storageKey, JSON.stringify(rawHistory.slice(0, 20)));
    } catch {
      // ignore storage quota errors
    }
  }, [isSynced, rawHistory, storageKey]);

  const activeAnswer = useMemo(() => {
    if (activeAnswerId) {
      return history.find((item) => item.id === activeAnswerId) ?? history[0] ?? null;
    }
    return history[0] ?? null;
  }, [activeAnswerId, history]);

  const runAsk = useCallback(
    async (rawQuestion: string, overrideMode?: AskVerifierMode) => {
      const trimmed = rawQuestion.trim();
      if (!trimmed) return;
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      const requestProjectId = currentProjectIdRef.current;
      setLoading(true);
      setErrorMsg(null);

      try {
        const res = await askCockpit(
          {
            query: trimmed,
            scope: scope.trim() || null,
            verifier_mode: overrideMode ?? verifierMode,
          },
          controller.signal,
        );
        if (
          controller.signal.aborted ||
          (requestProjectId !== undefined && currentProjectIdRef.current !== requestProjectId)
        ) {
          return;
        }
        setHistory((prev) => [res, ...prev].slice(0, 20));
        setActiveAnswerId(res.id);
        setExpandedCitations((prev) => ({ ...prev, [res.id]: true }));
        setQuery('');
      } catch (err) {
        if (requestProjectId !== undefined && currentProjectIdRef.current !== requestProjectId) {
          return;
        }
        if (err instanceof DOMException && err.name === 'AbortError') {
          setErrorMsg('Request canceled.');
        } else {
          // Graceful offline / Tier 0 FTS fallback hint instead of raw 500
          setErrorMsg(
            err instanceof Error
              ? `Unable to reach model (${err.message}). Switch to Tier 0 FTS mode.`
              : 'LLM unavailable · switch to Tier 0 FTS mode.',
          );
        }
      } finally {
        if (abortRef.current === controller) {
          abortRef.current = null;
          setLoading(false);
        }
      }
    },
    [scope, verifierMode],
  );

  useEffect(() => {
    if (initialQuery && initialQuery.trim()) {
      setQuery(initialQuery);
      void runAsk(initialQuery);
      onConsumeInitialQuery?.();
    }
  }, [initialQuery, onConsumeInitialQuery, runAsk]);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, []);

  const handleCancel = () => {
    abortRef.current?.abort();
  };

  const isCitationStaleNow = (citation: AskCitation): boolean => {
    if (citation.stale_now) return true;
    const latestFp = changedFingerprints[citation.file_path];
    if (latestFp && citation.fingerprint && latestFp !== citation.fingerprint) {
      return true;
    }
    if (citation.claim_id && liveStaleClaimIds.has(citation.claim_id)) {
      return true;
    }
    return false;
  };

  const statusTone = (status: AskResponse['status']) => {
    if (status === 'VERIFIED') return 'emerald';
    if (status === 'PARTIAL') return 'amber';
    return 'rose';
  };

  const HeaderTag = compact ? 'h3' : 'h2';
  const AnswerHeadingTag = compact ? 'h4' : 'h3';

  return (
    <div className="flex h-full min-h-0 flex-col overflow-hidden">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-white/[0.08] px-4 py-3">
        <div className="flex items-center gap-2.5">
          <Terminal className="h-4 w-4 text-[#34d399]" strokeWidth={1.6} />
          <HeaderTag className="text-[14px] font-semibold tracking-tight text-[#fafafa]">
            Interactive Ask &amp; Onboarding
          </HeaderTag>
          <GlassBadge tone={llmConfigured ? 'emerald' : 'amber'}>
            {llmConfigured ? 'VERIFIED EVIDENCE' : 'TIER 0 · FTS ONLY'}
          </GlassBadge>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {isMock && adapter.mockControls && (
            <>
              <button
                type="button"
                aria-pressed={!llmConfigured}
                onClick={() => {
                  const flags = adapter.mockControls!.getMockFlags();
                  adapter.mockControls!.setLlmOffline(!flags.llmOffline);
                }}
                title="Toggle simulated offline / no-LLM Tier 0 FTS fallback mode"
                className={cn(
                  'flex h-6 items-center gap-1 rounded-[4px] border px-2 text-[10px] font-medium font-mono-tabular transition-colors',
                  !llmConfigured
                    ? 'border-[rgba(251,191,36,0.35)] bg-[rgba(251,191,36,0.12)] text-[#fbbf24]'
                    : 'border-[rgba(255,255,255,0.08)] bg-[#09090b] text-[#a1a1aa] hover:text-[#fafafa]',
                )}
              >
                <WifiOff className="h-3 w-3" strokeWidth={1.5} />
                <span>{llmConfigured ? 'Sim Offline LLM' : 'LLM Offline (ON)'}</span>
              </button>
              <button
                type="button"
                onClick={() => {
                  const firstPath = activeAnswer?.citations[0]?.file_path || 'src/cairnmind/sessions.py';
                  void adapter.mockControls!.simulateFileEdit(firstPath);
                }}
                title="Simulate a live IDE edit on the cited file to trigger STALE NOW via SSE"
                className="flex h-6 items-center gap-1 rounded-[4px] border border-[rgba(251,191,36,0.28)] bg-[rgba(251,191,36,0.1)] px-2 text-[10px] font-medium text-[#fbbf24] font-mono-tabular transition-colors hover:bg-[rgba(251,191,36,0.18)]"
              >
                <AlertTriangle className="h-3 w-3" strokeWidth={1.5} />
                <span>Sim File Edit (STALE NOW)</span>
              </button>
            </>
          )}

          <select
            aria-label="Ask verifier mode"
            value={verifierMode}
            onChange={(e) => setVerifierMode(e.target.value as AskVerifierMode)}
            className="h-6 rounded-[4px] border border-[rgba(255,255,255,0.08)] bg-[#09090b] px-1.5 text-[11px] text-[#d4d4d8] font-mono-tabular focus:border-[rgba(52,211,153,0.45)]"
          >
            <option value="auto">mode: auto</option>
            <option value="strict">mode: strict</option>
            <option value="fts_fallback">mode: tier-0 FTS</option>
          </select>
        </div>
      </div>

      {/* Offline / No-LLM Notice */}
      {(!llmConfigured || verifierMode === 'fts_fallback') && (
        <div className="flex items-center justify-between gap-2 border-b border-[rgba(251,191,36,0.22)] bg-[rgba(251,191,36,0.08)] px-3 py-1.5 text-[11px] text-[#fbbf24]">
          <div className="flex items-center gap-2">
            <WifiOff className="h-3.5 w-3.5 shrink-0 text-[#fbbf24]" strokeWidth={1.5} />
            <span>
              No LLM configured or offline mode active · answers run in evidence-and-quote mode (Tier 0 FTS).
            </span>
          </div>
        </div>
      )}

      {/* Main Content Area */}
      <div className={cn('flex min-h-0 flex-1 overflow-hidden', !compact && 'divide-x divide-[rgba(255,255,255,0.07)]')}>
        {/* Left/Main Q&A Column */}
        <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
          {/* Query Input Form */}
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void runAsk(query);
            }}
            className="flex flex-col gap-2 border-b border-[rgba(255,255,255,0.07)] bg-[#0c0c0f] p-3"
          >
            <div className="flex items-center gap-2">
              <input
                type="text"
                autoFocus={compact}
                aria-label="Ask question"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Ask about architecture, decisions, blockers, or code..."
                className="h-8 min-w-0 flex-1 rounded-[5px] border border-[rgba(255,255,255,0.1)] bg-[#09090b] px-2.5 text-xs text-[#fafafa] placeholder:text-[#8e8e98] focus:border-[rgba(52,211,153,0.5)]"
              />
              {!compact && (
                <input
                  type="text"
                  aria-label="Optional file scope filter"
                  value={scope}
                  onChange={(e) => setScope(e.target.value)}
                  placeholder="scope (e.g. src/)"
                  className="hidden h-8 w-40 shrink-0 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#09090b] px-2.5 text-xs text-[#d4d4d8] font-mono-tabular placeholder:text-[#8e8e98] focus:border-[rgba(52,211,153,0.45)] lg:block"
                />
              )}
              {loading ? (
                <button
                  type="button"
                  onClick={handleCancel}
                  className="flex h-8 shrink-0 items-center gap-1.5 rounded-[5px] border border-[rgba(248,113,113,0.35)] bg-[rgba(248,113,113,0.14)] px-3 text-xs font-medium text-[#f87171] transition-colors hover:bg-[rgba(248,113,113,0.24)]"
                >
                  <Square className="h-3 w-3 fill-current" strokeWidth={1.5} />
                  <span>Cancel</span>
                </button>
              ) : (
                <button
                  type="submit"
                  disabled={!query.trim()}
                  className="flex h-8 shrink-0 items-center gap-1.5 rounded-[5px] border border-[rgba(52,211,153,0.32)] bg-[rgba(52,211,153,0.12)] px-3 text-xs font-medium text-[#fafafa] transition-colors hover:bg-[rgba(52,211,153,0.22)] disabled:opacity-40"
                >
                  <Send className="h-3.5 w-3.5 text-[#34d399]" strokeWidth={1.5} />
                  <span>Ask</span>
                </button>
              )}
            </div>

            {errorMsg && (
              <div
                role="alert"
                className="flex items-center justify-between gap-2 rounded-[4px] border border-[rgba(251,191,36,0.28)] bg-[rgba(251,191,36,0.09)] px-2.5 py-1.5 text-[11px] text-[#fbbf24]"
              >
                <span>{errorMsg}</span>
                {verifierMode !== 'fts_fallback' && (
                  <button
                    type="button"
                    onClick={() => {
                      setVerifierMode('fts_fallback');
                      if (query.trim()) void runAsk(query, 'fts_fallback');
                    }}
                    className="inline-flex min-h-6 shrink-0 items-center rounded-[4px] border border-[rgba(251,191,36,0.35)] bg-[rgba(251,191,36,0.15)] px-2 py-0.5 text-[10px] font-mono-tabular text-[#fbbf24] hover:bg-[rgba(251,191,36,0.25)]"
                  >
                    Switch to Tier 0 FTS
                  </button>
                )}
              </div>
            )}
          </form>

          {/* Answer / Onboarding Body */}
          <div className="min-h-0 flex-1 overflow-y-auto p-3">
            {loading && (
              <div className="mb-3 flex items-center justify-between rounded-[5px] border border-[rgba(52,211,153,0.28)] bg-[rgba(52,211,153,0.08)] px-3 py-2.5 text-xs text-[#d4d4d8]">
                <span className="flex items-center gap-2 font-mono-tabular">
                  <Loader2 className="h-3.5 w-3.5 animate-spin text-[#34d399]" strokeWidth={1.5} />
                  <span>Querying verified Cairnmind evidence &amp; checking file fingerprints…</span>
                </span>
                <button
                  type="button"
                  onClick={handleCancel}
                  className="inline-flex min-h-6 items-center rounded-[4px] border border-[rgba(248,113,113,0.32)] bg-[rgba(248,113,113,0.12)] px-2 py-0.5 text-[11px] text-[#f87171] hover:bg-[rgba(248,113,113,0.22)]"
                >
                  Cancel
                </button>
              </div>
            )}

            {/* Onboarding Quick-Prompts */}
            {!activeAnswer ? (
              <div className="flex flex-col gap-3">
                <div className="flex flex-col gap-1">
                  <span className="text-[11px] font-semibold text-[#d4d4d8]">
                    Onboarding Quick-Prompts
                  </span>
                  <p className="text-xs text-[#a1a1aa]">
                    Ask a first-day repository question · answers rely exclusively on verified code quotes or a hard{' '}
                    <code className="font-mono-tabular text-[#f87171]">UNKNOWN</code>.
                  </p>
                </div>

                <div className={cn('grid gap-2', compact ? 'grid-cols-1' : 'grid-cols-1 md:grid-cols-2')}>
                  {ONBOARDING_PROMPTS.map((item) => (
                    <button
                      key={item.query}
                      type="button"
                      disabled={loading}
                      onClick={() => void runAsk(item.query)}
                      className="group flex flex-col gap-1.5 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#09090b] p-3 text-left transition-colors hover:border-[rgba(52,211,153,0.35)] hover:bg-[#131317] disabled:opacity-50"
                    >
                      <span className="flex items-center justify-between gap-2">
                        <span className="min-w-0 truncate text-xs font-semibold text-[#fafafa] group-hover:text-[#34d399]">
                          {item.title}
                        </span>
                        <GlassBadge
                          tone={item.tag === 'Refusal Gate' ? 'rose' : 'sky'}
                          className="shrink-0 whitespace-nowrap"
                        >
                          {item.tag}
                        </GlassBadge>
                      </span>
                      <span className="text-xs text-[#a1a1aa]">&ldquo;{item.query}&rdquo;</span>
                    </button>
                  ))}
                </div>

                {!compact && (
                  <div className="mt-1 rounded-[5px] border border-[rgba(255,255,255,0.08)] bg-[#09090b] p-3">
                    <div className="mb-2 flex items-center justify-between gap-2 text-[11px] font-mono-tabular text-[#a1a1aa]">
                      <span className="font-medium text-[#d4d4d8]">Verification Pipeline Stages</span>
                      <span className="text-[#8e8e98]">Deterministic Fail-Closed Contract</span>
                    </div>
                    <div className="spec-ledger grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 text-[11px]">
                      <div className="spec-cell">
                        <div className="font-mono-tabular text-[10px] text-[#34d399]">01. HYBRID RETRIEVAL</div>
                        <p className="mt-0.5 text-[#a1a1aa]">BM25 full-text + LSM_VECTOR + Tree-sitter graph hops.</p>
                      </div>
                      <div className="spec-cell">
                        <div className="font-mono-tabular text-[10px] text-[#34d399]">02. VERBATIM SPAN CHECK</div>
                        <p className="mt-0.5 text-[#a1a1aa]">Every quote must match live disk lines verbatim.</p>
                      </div>
                      <div className="spec-cell">
                        <div className="font-mono-tabular text-[10px] text-[#fbbf24]">03. CPU ONNX NLI v3</div>
                        <p className="mt-0.5 text-[#a1a1aa]">Refuse-only DeBERTa contradiction check on CPU.</p>
                      </div>
                      <div className="spec-cell">
                        <div className="font-mono-tabular text-[10px] text-[#f87171]">04. SUBJECT &amp; SUPPORT</div>
                        <p className="mt-0.5 text-[#a1a1aa]">Absent technologies withheld as partial or UNKNOWN.</p>
                      </div>
                    </div>
                  </div>
                )}
              </div>
            ) : (
              <div className="flex flex-col gap-3">
                {/* Compact quick-prompt chips for follow-up onboarding questions */}
                <div className="flex flex-wrap items-center gap-1.5">
                  {ONBOARDING_PROMPTS.map((item) => (
                    <button
                      key={item.query}
                      type="button"
                      disabled={loading}
                      onClick={() => void runAsk(item.query)}
                      className="rounded-[4px] border border-[rgba(255,255,255,0.08)] bg-[#09090b] px-2.5 py-1 text-[11px] text-[#a1a1aa] transition-colors hover:border-[rgba(52,211,153,0.35)] hover:bg-[#131317] hover:text-[#fafafa]"
                    >
                      {item.title}
                    </button>
                  ))}
                </div>

                {/* Active Answer Card */}
                <div className="flex flex-col gap-3 rounded-[6px] border border-[rgba(255,255,255,0.1)] bg-[#09090b] p-3.5">
                  <div className="flex flex-wrap items-start justify-between gap-2 border-b border-[rgba(255,255,255,0.07)] pb-2.5">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <GlassBadge tone={statusTone(activeAnswer.status)}>
                          {activeAnswer.status === 'VERIFIED' ? (
                            <CheckCircle2 className="h-3 w-3" strokeWidth={1.5} />
                          ) : activeAnswer.status === 'PARTIAL' ? (
                            <AlertTriangle className="h-3 w-3" strokeWidth={1.5} />
                          ) : (
                            <HelpCircle className="h-3 w-3" strokeWidth={1.5} />
                          )}
                          <span>
                            {activeAnswer.status}
                            {activeAnswer.citations.length > 0
                              ? ` · ${activeAnswer.citations.length} ${activeAnswer.citations.length === 1 ? 'citation' : 'citations'}`
                              : ''}
                          </span>
                        </GlassBadge>
                        <GlassBadge tone="zinc">{activeAnswer.tier_used}</GlassBadge>
                        <GlassBadge tone="zinc">
                          <Clock className="h-3 w-3 text-[#8e8e98]" strokeWidth={1.5} />
                          <span>{activeAnswer.latency_ms}ms</span>
                        </GlassBadge>
                        {activeAnswer.cached && <GlassBadge tone="sky">CACHED</GlassBadge>}
                      </div>
                      <AnswerHeadingTag className="mt-1.5 text-sm font-semibold text-[#fafafa]">
                        {activeAnswer.query}
                      </AnswerHeadingTag>
                    </div>

                    {activeAnswer.status !== 'UNKNOWN' && (
                      <button
                        type="button"
                        disabled={!writable}
                        title={
                          writable
                            ? 'Pin this verified answer as a project fact'
                            : readOnlyReason || 'Read-only mode: pinning facts is disabled'
                        }
                        onClick={() => onPinAsFact(activeAnswer)}
                        className="flex h-7 shrink-0 items-center gap-1.5 rounded-[5px] border border-[rgba(52,211,153,0.28)] bg-[rgba(52,211,153,0.10)] px-2.5 text-[11px] font-medium text-[#34d399] transition-colors hover:bg-[rgba(52,211,153,0.18)] hover:text-[#fafafa] disabled:cursor-not-allowed disabled:opacity-40"
                      >
                        <BookmarkPlus className="h-3.5 w-3.5" strokeWidth={1.5} />
                        <span>Pin as Fact</span>
                      </button>
                    )}
                  </div>

                  {activeAnswer.fallback_reason && (
                    <div className="flex items-center gap-2 rounded-[4px] border border-[rgba(251,191,36,0.28)] bg-[rgba(251,191,36,0.08)] px-2.5 py-1.5 text-[11px] text-[#fbbf24]">
                      <WifiOff className="h-3.5 w-3.5 shrink-0 text-[#fbbf24]" strokeWidth={1.5} />
                      <span>{activeAnswer.fallback_reason}</span>
                    </div>
                  )}

                  <p className="text-xs leading-relaxed text-[#d4d4d8] whitespace-pre-wrap">
                    {activeAnswer.answer}
                  </p>

                  {activeAnswer.unknowns && activeAnswer.unknowns.length > 0 && (
                    <div className="rounded-[5px] border border-[rgba(248,113,113,0.28)] bg-[rgba(248,113,113,0.07)] p-2.5 text-[11px] text-[#d4d4d8]">
                      <div className="font-semibold text-[#f87171]">Unknowns / Gaps</div>
                      <ul className="mt-1 list-disc pl-4 space-y-0.5">
                        {activeAnswer.unknowns.map((u) => (
                          <li key={u}>{u}</li>
                        ))}
                      </ul>
                    </div>
                  )}

                  {/* Expandable Verbatim Citations */}
                  <div className="flex flex-col gap-1.5 border-t border-[rgba(255,255,255,0.07)] pt-2.5">
                    <button
                      type="button"
                      aria-expanded={expandedCitations[activeAnswer.id] ?? true}
                      aria-controls={citationsListId}
                      onClick={() =>
                        setExpandedCitations((prev) => ({
                          ...prev,
                          [activeAnswer.id]: !(prev[activeAnswer.id] ?? true),
                        }))
                      }
                      className="flex min-h-6 items-center justify-between text-left text-[11px] font-medium text-[#a1a1aa] hover:text-[#fafafa]"
                    >
                      <span className="flex items-center gap-1.5">
                        {(expandedCitations[activeAnswer.id] ?? true) ? (
                          <ChevronDown className="h-3.5 w-3.5" strokeWidth={1.5} />
                        ) : (
                          <ChevronRight className="h-3.5 w-3.5" strokeWidth={1.5} />
                        )}
                        <span>Verbatim Evidence Citations ({activeAnswer.citations.length})</span>
                      </span>
                      <span className="font-mono-tabular text-[10px] text-[#8e8e98]">
                        Click citation to open Quote &amp; Fingerprint Inspector
                      </span>
                    </button>

                    {(expandedCitations[activeAnswer.id] ?? true) && (
                      <div id={citationsListId} className="flex flex-col gap-2 pt-1">
                        {activeAnswer.citations.length === 0 ? (
                          <div className="rounded-[4px] border border-[rgba(255,255,255,0.07)] bg-[#0c0c0f] p-2.5 text-xs text-[#8e8e98] font-mono-tabular">
                            0 verbatim citations · no fabricated references.
                          </div>
                        ) : (
                          activeAnswer.citations.map((cit) => {
                            const staleNow = isCitationStaleNow(cit);
                            return (
                              <button
                                key={cit.id}
                                type="button"
                                onClick={() => onSelectCitation(cit)}
                                className={cn(
                                  'group flex flex-col gap-1.5 rounded-[5px] border p-2.5 text-left transition-colors',
                                  staleNow
                                    ? 'border-[rgba(251,191,36,0.4)] bg-[rgba(251,191,36,0.08)] hover:bg-[rgba(251,191,36,0.12)]'
                                    : 'border-[rgba(255,255,255,0.08)] bg-[#0c0c0f] hover:border-[rgba(52,211,153,0.35)] hover:bg-[#131317]',
                                )}
                              >
                                <span className="flex flex-wrap items-center justify-between gap-2">
                                  <span className="flex min-w-0 items-center gap-1.5 font-mono-tabular text-[11px] text-[#34d399]">
                                    <FileCode2 className="h-3.5 w-3.5 shrink-0 text-[#34d399]" strokeWidth={1.5} />
                                    <span className="truncate">
                                      {cit.file_path}:{cit.line_start}-{cit.line_end}
                                    </span>
                                    <ExternalLink className="h-3 w-3 shrink-0 opacity-60 group-hover:opacity-100" strokeWidth={1.5} />
                                  </span>

                                  <span className="flex flex-wrap items-center gap-1.5">
                                    {staleNow && (
                                      <GlassBadge tone="amber" className="border-[rgba(251,191,36,0.45)]">
                                        <AlertTriangle className="h-3 w-3" strokeWidth={1.75} />
                                        <span>STALE NOW</span>
                                      </GlassBadge>
                                    )}
                                    <OriginBadge origin={cit.origin} compact />
                                    <span className="text-[10px] text-[#8e8e98] font-mono-tabular">
                                      fp:{shortHash(cit.fingerprint, 8)}
                                    </span>
                                  </span>
                                </span>

                                <code className="block overflow-x-hidden rounded-[4px] border border-[rgba(255,255,255,0.08)] bg-[#09090b] px-2.5 py-1.5 text-[11px] leading-relaxed text-[#d4d4d8] font-mono-tabular whitespace-pre-wrap break-words">
                                  {cit.verbatim_quote}
                                </code>
                              </button>
                            );
                          })
                        )}
                      </div>
                    )}
                  </div>
                </div>
              </div>
            )}
          </div>
        </div>

        {/* Session History Rail (full view only) */}
        {!compact && (
          <div className="hidden w-64 shrink-0 flex-col overflow-hidden bg-[#0c0c0f] lg:flex">
            <div className="flex h-9 shrink-0 items-center justify-between border-b border-[rgba(255,255,255,0.07)] px-2.5">
              <span className="flex items-center gap-1.5 text-[11px] font-medium text-[#a1a1aa] font-mono-tabular">
                <History className="h-3.5 w-3.5 text-[#8e8e98]" strokeWidth={1.5} />
                <span>Session History ({history.length})</span>
              </span>
              {history.length > 0 && (
                <button
                  type="button"
                  onClick={() => {
                    setHistory([]);
                    setActiveAnswerId(null);
                  }}
                  aria-label="Clear session Ask history"
                  title="Clear session Ask history"
                  className="flex h-6 w-6 items-center justify-center rounded-[4px] text-[#8e8e98] hover:bg-[rgba(255,255,255,0.06)] hover:text-[#d4d4d8]"
                >
                  <Trash2 className="h-3 w-3" strokeWidth={1.5} />
                </button>
              )}
            </div>

            <div className="min-h-0 flex-1 overflow-y-auto p-2">
              {history.length === 0 ? (
                <div className="py-6 text-center text-[11px] text-[#8e8e98] font-mono-tabular">
                  No questions asked in this session yet.
                </div>
              ) : (
                <div className="flex flex-col gap-1">
                  {history.map((item) => {
                    const selected = activeAnswer?.id === item.id;
                    return (
                      <button
                        key={item.id}
                        type="button"
                        aria-pressed={selected}
                        onClick={() => setActiveAnswerId(item.id)}
                        className={cn(
                          'flex flex-col gap-1 rounded-[5px] border p-2 text-left transition-colors',
                          selected
                            ? 'border-[rgba(52,211,153,0.4)] bg-[rgba(52,211,153,0.09)] forced-colors:outline forced-colors:outline-2 forced-colors:-outline-offset-2 forced-colors:outline-[Highlight]'
                            : 'border-[rgba(255,255,255,0.07)] bg-[#09090b] hover:bg-[#131317]',
                        )}
                      >
                        <span className="flex items-center justify-between gap-1.5">
                          <GlassBadge tone={statusTone(item.status)} className="text-[10px]">
                            {item.status}
                          </GlassBadge>
                          <span className="text-[10px] text-[#8e8e98] font-mono-tabular">
                            {formatShortTime(item.timestamp)}
                          </span>
                        </span>
                        <span className="line-clamp-2 text-[11px] text-[#d4d4d8]">{item.query}</span>
                      </button>
                    );
                  })}
                </div>
              )}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
