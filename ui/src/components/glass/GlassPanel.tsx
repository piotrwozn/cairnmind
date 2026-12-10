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
        'rounded-[6px] border',
        variant === 'surface'
          ? 'border-[rgba(241,245,249,0.08)] bg-[#101318]'
          : 'border-[rgba(241,245,249,0.13)] bg-[#141820]',
        className,
      )}
      {...rest}
    >
      {children}
    </div>
  );
}
