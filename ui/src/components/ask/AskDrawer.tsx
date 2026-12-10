import { Maximize2, X } from 'lucide-react';
import { AskPanel } from '@/components/ask/AskPanel';
import { ModalDialog } from '@/components/glass/ModalDialog';
import type { AskCitation, AskResponse, UiSnapshot } from '@/types/contracts';

interface AskDrawerProps {
  open: boolean;
  onClose: () => void;
  onExpandToTab: () => void;
  snapshot: UiSnapshot | undefined;
  initialQuery?: string | null;
  onConsumeInitialQuery?: () => void;
  changedFingerprints: Readonly<Record<string, string>>;
  liveStaleClaimIds: ReadonlySet<string>;
  onSelectCitation: (citation: AskCitation) => void;
  onPinAsFact: (answer: AskResponse) => void;
}

/**
 * Slide-over Matte Swiss Industrial Ask Drawer accessible from any Inspector view.
 */
export function AskDrawer({
  open,
  onClose,
  onExpandToTab,
  snapshot,
  initialQuery,
  onConsumeInitialQuery,
  changedFingerprints,
  liveStaleClaimIds,
  onSelectCitation,
  onPinAsFact,
}: AskDrawerProps) {
  return (
    <ModalDialog
      open={open}
      onClose={onClose}
      labelledBy="ask-drawer-title"
      className="my-1.5 mr-1.5 ml-auto h-[calc(100dvh-12px)] max-h-[calc(100dvh-12px)] w-[calc(100dvw-12px)] max-w-[600px]"
      innerClassName="h-full max-h-full"
    >
      <div className="flex h-9 shrink-0 items-center justify-between border-b border-[rgba(255,255,255,0.08)] px-3">
        <h2
          id="ask-drawer-title"
          className="text-[11px] font-medium text-[#a1a1aa] font-mono-tabular"
        >
          Quick Ask Drawer · Esc to close
        </h2>
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => {
              onClose();
              onExpandToTab();
            }}
            title="Open full Interactive Ask tab"
            className="flex h-6 items-center gap-1 rounded-[4px] px-2 text-[11px] text-[#a1a1aa] hover:bg-[rgba(255,255,255,0.08)] hover:text-[#fafafa]"
          >
            <Maximize2 className="h-3 w-3" strokeWidth={1.5} />
            <span>Full View</span>
          </button>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close Ask drawer"
            title="Close Ask drawer"
            className="flex h-6 w-6 items-center justify-center rounded-[4px] text-[#a1a1aa] hover:bg-[rgba(255,255,255,0.08)] hover:text-[#fafafa]"
          >
            <X className="h-3.5 w-3.5" strokeWidth={1.5} />
          </button>
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-hidden">
        <AskPanel
          snapshot={snapshot}
          initialQuery={initialQuery}
          onConsumeInitialQuery={onConsumeInitialQuery}
          changedFingerprints={changedFingerprints}
          liveStaleClaimIds={liveStaleClaimIds}
          onSelectCitation={(cit) => {
            onClose();
            onSelectCitation(cit);
          }}
          onPinAsFact={(ans) => {
            onClose();
            onPinAsFact(ans);
          }}
          compact
        />
      </div>
    </ModalDialog>
  );
}
