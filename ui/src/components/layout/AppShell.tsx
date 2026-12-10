import type { ReactNode } from 'react';
import { MotionConfig } from 'framer-motion';
import { Panel, PanelGroup, PanelResizeHandle } from 'react-resizable-panels';
import { AmbientCanvas } from '@/components/glass/AmbientCanvas';
import { GlassPanel } from '@/components/glass/GlassPanel';

interface AppShellProps {
  topBar: ReactNode;
  navRail: ReactNode;
  mainStage: ReactNode;
  inspectorDrawer: ReactNode;
  showInspector: boolean;
  bottomDock: ReactNode;
  overlay?: ReactNode;
}

export function AppShell({
  topBar,
  navRail,
  mainStage,
  inspectorDrawer,
  showInspector,
  bottomDock,
  overlay,
}: AppShellProps) {
  return (
    <MotionConfig reducedMotion="user">
      <AmbientCanvas>
        {topBar}

        {/* Middle Resizable Workspace */}
        <div className="flex min-h-0 flex-1 gap-1 overflow-hidden">
          {navRail}

          <PanelGroup direction="horizontal" className="min-w-0 flex-1">
            <Panel defaultSize={showInspector ? 66 : 100} minSize={40}>
              <GlassPanel className="flex h-full w-full flex-col overflow-hidden">
                <main className="flex min-h-0 flex-1 flex-col overflow-hidden">{mainStage}</main>
              </GlassPanel>
            </Panel>

            {showInspector && (
              <>
                <PanelResizeHandle
                  aria-label="Resize inspector drawer"
                  className="mx-1 w-1 rounded-[2px] bg-[rgba(241,245,249,0.08)] transition-colors hover:bg-[#87afd7]/60 active:bg-[#87afd7]/80 forced-colors:bg-[CanvasText]"
                />
                <Panel defaultSize={34} minSize={24} maxSize={52}>
                  {inspectorDrawer}
                </Panel>
              </>
            )}
          </PanelGroup>
        </div>

        {bottomDock}
        {overlay}
      </AmbientCanvas>
    </MotionConfig>
  );
}
