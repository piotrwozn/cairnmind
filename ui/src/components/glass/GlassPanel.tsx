import type { HTMLAttributes, ReactNode } from 'react';
import { cn } from '@/lib/utils';

interface GlassPanelProps extends HTMLAttributes<HTMLDivElement> {
  variant?: 'surface' | 'elevated';
  children: ReactNode;
}

export function GlassPanel({
  variant = 'surface',
  className,
  children,
  ...rest
}: GlassPanelProps) {
  return (
    <div
      className={cn(
        variant === 'surface'
          ? 'bg-[#09090b]'
          : 'rounded-[6px] border border-white/[0.1] bg-[#131317]',
        className,
      )}
      {...rest}
    >
      {children}
    </div>
  );
}
