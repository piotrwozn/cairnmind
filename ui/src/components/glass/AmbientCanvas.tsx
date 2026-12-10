import type { ReactNode } from 'react';

interface AmbientCanvasProps {
  children: ReactNode;
}

/**
 * Matte Swiss Industrial root canvas:
 * #060709 void gutters, subtle 24px orthographic dot matrix, 4px Swiss seams.
 */
export function AmbientCanvas({ children }: AmbientCanvasProps) {
  return (
    <div className="relative h-screen w-screen overflow-hidden bg-[#060709] text-[#f1f5f9]">
      {/* Faint 24px orthographic dot matrix */}
      <div
        aria-hidden="true"
        className="pointer-events-none fixed inset-0 z-0 opacity-[0.04]"
        style={{
          backgroundImage: 'radial-gradient(rgba(241, 245, 249, 0.85) 1px, transparent 1px)',
          backgroundSize: '24px 24px',
        }}
      />
      <div className="relative z-10 flex h-full w-full flex-col gap-1 overflow-hidden p-1">
        {children}
      </div>
    </div>
  );
}
