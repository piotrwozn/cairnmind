import { useState } from 'react';
import { Command } from 'cmdk';
import {
  Activity,
  BookmarkPlus,
  Compass,
  Download,
  FileCode2,
  FilePlus2,
  FileSearch,
  GitFork,
  Layers,
  ListPlus,
  RefreshCw,
  Search,
  ShieldAlert,
  Terminal,
  X,
} from 'lucide-react';
import type { DraftModalState } from '@/components/drafts/DraftModals';
import { GlassBadge, statusToTone } from '@/components/glass/GlassBadge';
import { ModalDialog } from '@/components/glass/ModalDialog';
import { OriginBadge } from '@/components/glass/OriginBadge';
import { shortHash } from '@/lib/utils';
import type { ActiveView, InspectorSelection, UiSnapshot } from '@/types/contracts';

interface CommandPaletteProps {
  open: boolean;
  onClose: () => void;
  snapshot: UiSnapshot | undefined;
  onSelectView: (view: ActiveView) => void;
  onSelectEntity: (view: ActiveView, selection: InspectorSelection) => void;
  onReverify: () => void;
  onReindex: () => void;
  onOpenDoctor: () => void;
  onOpenExport: () => void;
  onAskQuestion: (query: string) => void;
  onOpenAskDrawer: () => void;
  onOpenDraftModal: (modal: DraftModalState) => void;
}

const GROUP_HEADING_CLASS =
  '[&_[cmdk-group-heading]]:px-2 [&_[cmdk-group-heading]]:py-1.5 [&_[cmdk-group-heading]]:text-[10px] [&_[cmdk-group-heading]]:font-medium [&_[cmdk-group-heading]]:uppercase [&_[cmdk-group-heading]]:tracking-wider [&_[cmdk-group-heading]]:text-[#7b889a]';

const ITEM_CLASS =
  'flex cursor-pointer items-center justify-between rounded-[5px] border border-transparent px-2.5 py-1.5 text-xs text-[#d8dee6] aria-selected:border-[rgba(135,175,215,0.35)] aria-selected:bg-[rgba(241,245,249,0.08)] aria-selected:text-[#f1f5f9] forced-colors:aria-selected:outline forced-colors:aria-selected:outline-2 forced-colors:aria-selected:outline-[Highlight]';

export function CommandPalette({
  open,
  onClose,
  snapshot,
  onSelectView,
  onSelectEntity,
  onReverify,
  onReindex,
  onOpenDoctor,
  onOpenExport,
  onAskQuestion,
  onOpenAskDrawer,
  onOpenDraftModal,
}: CommandPaletteProps) {
  const [searchText, setSearchText] = useState('');
  const writable = snapshot?.capabilities?.writable ?? true;

  const closeAndReset = () => {
    setSearchText('');
    onClose();
  };

  return (
    <ModalDialog
      open={open}
      onClose={closeAndReset}
      labelledBy="command-palette-title"
      className="mt-[10vh] mb-auto max-w-[660px]"
    >
      <h2 id="command-palette-title" className="sr-only">
        Cairnmind Command Palette
      </h2>
      <Command label="Cairnmind Command Palette" className="flex flex-col">
        <div className="flex items-center gap-2 border-b border-[rgba(241,245,249,0.08)] px-3 py-2.5 transition-colors focus-within:border-[rgba(135,175,215,0.45)]">
          <Search className="h-4 w-4 text-[#7b889a]" strokeWidth={1.5} />
          <Command.Input
            autoFocus
            value={searchText}
            onValueChange={setSearchText}
            placeholder="Ask Cairnmind, create draft/task/fact, or search quotes, hashes, tasks..."
            className="w-full bg-transparent text-sm text-[#f1f5f9] placeholder:text-[#7b889a] focus-visible:outline-2 focus-visible:outline-[#87afd7] focus-visible:outline-offset-[-2px]"
          />
          <kbd className="rounded-[4px] border border-[rgba(241,245,249,0.12)] bg-[#141820] px-1.5 py-0.5 text-[10px] text-[#8b98a9] font-mono-tabular">
            Esc
          </kbd>
          <button
            type="button"
            onClick={closeAndReset}
            aria-label="Close command palette"
            title="Close command palette (Esc)"
            className="flex h-6 w-6 shrink-0 items-center justify-center rounded-[4px] text-[#8b98a9] transition-colors hover:bg-[rgba(241,245,249,0.08)] hover:text-[#f1f5f9]"
          >
            <X className="h-4 w-4" strokeWidth={1.5} />
          </button>
        </div>

              <Command.List className="max-h-[420px] overflow-y-auto p-1.5">
                <Command.Empty className="py-6 text-center text-xs text-[#7b889a] font-mono-tabular">
                  {searchText.trim() ? (
                    <button
                      type="button"
                      onClick={() => {
                        const q = searchText.trim();
                        closeAndReset();
                        onAskQuestion(q);
                      }}
                      className="inline-flex items-center gap-2 rounded-[5px] border border-[rgba(135,175,215,0.35)] bg-[rgba(30,74,120,0.24)] px-3 py-1.5 text-xs text-[#f1f5f9] hover:bg-[rgba(30,74,120,0.38)]"
                    >
                      <Terminal className="h-3.5 w-3.5 text-[#87afd7]" strokeWidth={1.5} />
                      <span>Ask Cairnmind: &ldquo;{searchText.trim()}&rdquo;</span>
                    </button>
                  ) : (
                    'No matching tasks, quotes, SHA-256 hashes, or audit events.'
                  )}
                </Command.Empty>

                {/* Interactive Ask & Draft Creation */}
                <Command.Group
                  heading="Interactive Ask & Draft Cockpit Actions"
                  className={GROUP_HEADING_CLASS}
                >
                  {searchText.trim().length > 2 && (
                    <Command.Item
                      value={`ask question query ${searchText}`}
                      onSelect={() => {
                        const q = searchText.trim();
                        closeAndReset();
                        onAskQuestion(q);
                      }}
                      className="flex cursor-pointer items-center justify-between rounded-[5px] border border-transparent px-2.5 py-1.5 text-xs text-[#f1f5f9] aria-selected:border-[rgba(135,175,215,0.35)] aria-selected:bg-[rgba(30,74,120,0.24)] forced-colors:aria-selected:outline forced-colors:aria-selected:outline-2 forced-colors:aria-selected:outline-[Highlight]"
                    >
                      <span className="flex min-w-0 items-center gap-2">
                        <Terminal className="h-3.5 w-3.5 shrink-0 text-[#87afd7]" strokeWidth={1.5} />
                        <span className="truncate">Ask Cairnmind: &ldquo;{searchText.trim()}&rdquo;</span>
                      </span>
                      <span className="shrink-0 text-[10px] text-[#87afd7] font-mono-tabular">POST /api/ask</span>
                    </Command.Item>
                  )}

                  <Command.Item
                    value="open ask drawer onboarding question"
                    onSelect={() => {
                      closeAndReset();
                      onOpenAskDrawer();
                    }}
                    className={ITEM_CLASS}
                  >
                    <span className="flex items-center gap-2">
                      <Terminal className="h-3.5 w-3.5 text-[#87afd7]" strokeWidth={1.5} />
                      <span>Open Quick Ask Drawer</span>
                    </span>
                    <span className="text-[10px] text-[#7b889a] font-mono-tabular">Ask</span>
                  </Command.Item>

                  {writable && (
                    <>
                      <Command.Item
                        value="quick task single standalone draft"
                        onSelect={() => {
                          closeAndReset();
                          onOpenDraftModal({ kind: 'task' });
                        }}
                        className={ITEM_CLASS}
                      >
                        <span className="flex items-center gap-2">
                          <ListPlus className="h-3.5 w-3.5 text-[#87afd7]" strokeWidth={1.5} />
                          <span>Quick Single Task</span>
                        </span>
                        <span className="text-[10px] text-[#7b889a] font-mono-tabular">POST /api/tasks</span>
                      </Command.Item>

                      <Command.Item
                        value="add fact decision constraint memory"
                        onSelect={() => {
                          closeAndReset();
                          onOpenDraftModal({ kind: 'fact' });
                        }}
                        className={ITEM_CLASS}
                      >
                        <span className="flex items-center gap-2">
                          <BookmarkPlus className="h-3.5 w-3.5 text-[#8fd08a]" strokeWidth={1.5} />
                          <span>Add Decision / Fact</span>
                        </span>
                        <span className="text-[10px] text-[#7b889a] font-mono-tabular">POST /api/facts</span>
                      </Command.Item>
                    </>
                  )}
                </Command.Group>

                {/* Operational Quick Actions */}
                <Command.Group
                  heading="Operations & Views"
                  className={GROUP_HEADING_CLASS}
                >
                  {writable && (
                    <>
                      <Command.Item
                        value="action reindex repository scan sse progress"
                        onSelect={() => {
                          closeAndReset();
                          onReindex();
                        }}
                        className={ITEM_CLASS}
                      >
                        <span className="flex items-center gap-2">
                          <RefreshCw className="h-3.5 w-3.5 text-[#87afd7]" strokeWidth={1.5} />
                          <span>Re-index Repository (SSE progress)</span>
                        </span>
                        <span className="text-[10px] text-[#7b889a] font-mono-tabular">POST /api/actions/reindex</span>
                      </Command.Item>

                      <Command.Item
                        value="action reverify fingerprints scan hashes"
                        onSelect={() => {
                          closeAndReset();
                          onReverify();
                        }}
                        className={ITEM_CLASS}
                      >
                        <span className="flex items-center gap-2">
                          <RefreshCw className="h-3.5 w-3.5 text-[#8b98a9]" strokeWidth={1.5} />
                          <span>Re-verify Fingerprints</span>
                        </span>
                        <span className="text-[10px] text-[#7b889a] font-mono-tabular">POST /actions/reverify</span>
                      </Command.Item>
                    </>
                  )}

                  <Command.Item
                    value="action doctor healthcheck storage thresholds"
                    onSelect={() => {
                      closeAndReset();
                      onOpenDoctor();
                    }}
                    className={ITEM_CLASS}
                  >
                    <span className="flex items-center gap-2">
                      <Activity className="h-3.5 w-3.5 text-[#8fd08a]" strokeWidth={1.5} />
                      <span>Run Doctor / Healthcheck</span>
                    </span>
                    <span className="text-[10px] text-[#7b889a] font-mono-tabular">GET /api/doctor</span>
                  </Command.Item>

                  <Command.Item
                    value="action export safe snapshot team redaction gate"
                    onSelect={() => {
                      closeAndReset();
                      onOpenExport();
                    }}
                    className={ITEM_CLASS}
                  >
                    <span className="flex items-center gap-2">
                      <Download className="h-3.5 w-3.5 text-[#87afd7]" strokeWidth={1.5} />
                      <span>Export Safe Snapshot (team)</span>
                    </span>
                    <span className="text-[10px] text-[#7b889a] font-mono-tabular">Redaction Gate</span>
                  </Command.Item>

                  {[
                    { id: 'matrix' as const, label: 'Plan & Concurrency Matrix', key: '1', icon: Layers },
                    { id: 'provenance' as const, label: 'Provenance & Staleness Inspector', key: '2', icon: FileSearch },
                    { id: 'graph' as const, label: 'Dependency & Blast-Radius Graph', key: '3', icon: GitFork },
                    { id: 'audit' as const, label: 'Guardrail & Rejection Audit Log', key: '4', icon: ShieldAlert },
                    { id: 'ask' as const, label: 'Interactive Ask & Onboarding', key: '5', icon: Terminal },
                    { id: 'drift' as const, label: 'Plan & Drift Monitor', key: '6', icon: Compass },
                    { id: 'drafts' as const, label: 'Draft State Manager', key: '7', icon: FilePlus2 },
                  ].map((v) => {
                    const Icon = v.icon;
                    return (
                      <Command.Item
                        key={v.id}
                        value={`view switch ${v.label} ${v.id}`}
                        onSelect={() => {
                          onSelectView(v.id);
                          closeAndReset();
                        }}
                        className={ITEM_CLASS}
                      >
                        <span className="flex items-center gap-2">
                          <Icon className="h-3.5 w-3.5 text-[#8b98a9]" strokeWidth={1.5} />
                          <span>Switch to {v.label}</span>
                        </span>
                        <kbd className="text-[10px] text-[#7b889a] font-mono-tabular">{v.key}</kbd>
                      </Command.Item>
                    );
                  })}
                </Command.Group>

                {snapshot && snapshot.tasks.length > 0 && (
                  <Command.Group
                    heading="Plan Tasks"
                    className={GROUP_HEADING_CLASS}
                  >
                    {snapshot.tasks.map((task) => (
                      <Command.Item
                        key={task.id}
                        value={`task ${task.id} ${task.title} ${task.test_gate.profile_name} ${task.test_gate.sha256_short ?? ''}`}
                        onSelect={() => {
                          onSelectEntity('matrix', { kind: 'task', id: task.id });
                          closeAndReset();
                        }}
                        className={`${ITEM_CLASS} gap-2`}
                      >
                        <span className="flex min-w-0 items-center gap-2">
                          <span className="shrink-0 text-[#87afd7] font-mono-tabular">{task.id}</span>
                          <span className="truncate">{task.title}</span>
                        </span>
                        <div className="flex shrink-0 items-center gap-1.5">
                          <OriginBadge origin={task.origin} compact />
                          <GlassBadge tone={statusToTone(task.test_gate.status)}>
                            {task.test_gate.status}
                          </GlassBadge>
                        </div>
                      </Command.Item>
                    ))}
                  </Command.Group>
                )}

                {snapshot && snapshot.claims.length > 0 && (
                  <Command.Group
                    heading="Claims, Verbatim Quotes & SHA-256 Hashes"
                    className={GROUP_HEADING_CLASS}
                  >
                    {snapshot.claims.map((claim) => (
                      <Command.Item
                        key={claim.id}
                        value={`claim ${claim.id} ${claim.key} ${claim.title} ${claim.source_path} ${claim.verbatim_quote} ${claim.recorded_sha256} ${claim.current_disk_sha256}`}
                        onSelect={() => {
                          onSelectEntity('provenance', { kind: 'claim', id: claim.id });
                          closeAndReset();
                        }}
                        className={`${ITEM_CLASS} gap-2`}
                      >
                        <span className="flex min-w-0 items-center gap-2">
                          <FileCode2 className="h-3.5 w-3.5 shrink-0 text-[#8b98a9]" strokeWidth={1.5} />
                          <span className="truncate font-mono-tabular text-[#d8dee6]">{claim.key}</span>
                          <span className="truncate text-[11px] text-[#7b889a] font-mono-tabular">
                            {shortHash(claim.current_disk_sha256, 8)}
                          </span>
                        </span>
                        <div className="flex shrink-0 items-center gap-1.5">
                          <OriginBadge origin={claim.origin} compact />
                          <GlassBadge tone={statusToTone(claim.provenance_status)}>
                            {claim.provenance_status}
                          </GlassBadge>
                        </div>
                      </Command.Item>
                    ))}
                  </Command.Group>
                )}

                {snapshot && snapshot.audit_log.length > 0 && (
                  <Command.Group
                    heading="Guardrail Audit Entries"
                    className={GROUP_HEADING_CLASS}
                  >
                    {snapshot.audit_log.map((entry) => (
                      <Command.Item
                        key={entry.id}
                        value={`audit ${entry.id} ${entry.session_id} ${entry.mcp_tool} ${entry.reason_code} ${entry.message}`}
                        onSelect={() => {
                          onSelectEntity('audit', { kind: 'audit', id: entry.id });
                          closeAndReset();
                        }}
                        className={`${ITEM_CLASS} gap-2`}
                      >
                        <span className="flex min-w-0 items-center gap-2">
                          <span className="shrink-0 font-mono-tabular text-[#8b98a9]">{entry.mcp_tool}</span>
                          <span className="truncate text-[#d8dee6]">{entry.reason_code}</span>
                        </span>
                        <GlassBadge tone={statusToTone(entry.verdict)}>{entry.verdict}</GlassBadge>
                      </Command.Item>
                    ))}
                  </Command.Group>
                )}
              </Command.List>
      </Command>
    </ModalDialog>
  );
}
