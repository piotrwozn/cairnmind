import type { ReactNode } from 'react';

interface AmbientCanvasProps {
  children: ReactNode;
}

/**
 * Full-bleed Carbon-Zinc workbench root (#09090b canvas, 0px outer gutters).
 */
export function AmbientCanvas({ children }: AmbientCanvasProps) {
  return (
    <div className="flex h-dvh w-full overflow-hidden bg-[#09090b] text-[#e4e4e7]">
      {children}
    </div>
  );
}
