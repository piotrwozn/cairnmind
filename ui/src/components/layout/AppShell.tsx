import { useEffect, useState, type ReactNode } from 'react';
import { MotionConfig } from 'framer-motion';
import { Panel, PanelGroup, PanelResizeHandle } from 'react-resizable-panels';
import { AmbientCanvas } from '@/components/glass/AmbientCanvas';

interface AppShellProps {
  topBar: ReactNode;
  navRail: ReactNode;
  mainStage: ReactNode;
  inspectorDrawer: ReactNode;
  showInspector: boolean;
  bottomDock: ReactNode;
  overlay?: ReactNode;
}

/**
 * Full-bleed Linear/Vercel workbench shell:
 * Left full-height sidebar + right workspace column (flush top bar, resizable main/inspector seam, bottom telemetry bar).
 */
export function AppShell({
  topBar,
  navRail,
  mainStage,
  inspectorDrawer,
  showInspector,
  bottomDock,
  overlay,
}: AppShellProps) {
  const [isMobile, setIsMobile] = useState(() =>
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia('(max-width: 767px)').matches
      : false,
  );

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const mql = window.matchMedia('(max-width: 767px)');
    const onChange = (event: MediaQueryListEvent) => setIsMobile(event.matches);
    setIsMobile(mql.matches);
    mql.addEventListener('change', onChange);
    return () => mql.removeEventListener('change', onChange);
  }, []);

  return (
    <MotionConfig reducedMotion="user">
      <AmbientCanvas>
        {navRail}

        <div className="flex min-w-0 flex-1 flex-col overflow-hidden bg-[#09090b]">
          {topBar}

          {isMobile ? (
            <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
              {showInspector ? (
                <div className="flex min-h-0 flex-1 flex-col overflow-hidden bg-[#0c0c0f]">
                  {inspectorDrawer}
                </div>
              ) : (
                <main className="flex h-full min-h-0 flex-col overflow-hidden bg-[#09090b]">
                  {mainStage}
                </main>
              )}
            </div>
          ) : (
            <PanelGroup direction="horizontal" className="min-h-0 min-w-0 flex-1">
              <Panel defaultSize={showInspector ? 65 : 100} minSize={42}>
                <main className="flex h-full min-h-0 flex-col overflow-hidden bg-[#09090b]">
                  {mainStage}
                </main>
              </Panel>

              {showInspector && (
                <>
                  <PanelResizeHandle
                    aria-label="Resize inspector drawer"
                    className="w-px bg-white/[0.08] transition-colors hover:w-1 hover:bg-[#34d399]/60 active:bg-[#34d399]/80 forced-colors:bg-[CanvasText]"
                  />
                  <Panel defaultSize={35} minSize={24} maxSize={50}>
                    {inspectorDrawer}
                  </Panel>
                </>
              )}
            </PanelGroup>
          )}

          {bottomDock}
        </div>

        {overlay}
      </AmbientCanvas>
    </MotionConfig>
  );
}
