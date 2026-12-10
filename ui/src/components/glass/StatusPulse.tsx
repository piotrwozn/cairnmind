import { motion, useReducedMotion } from 'framer-motion';
import type { ReactNode } from 'react';
import { cn } from '@/lib/utils';

interface StatusDotProps {
  tone: 'emerald' | 'amber' | 'rose' | 'sky';
  pulse?: boolean;
  className?: string;
}

const DOT_BG: Record<StatusDotProps['tone'], string> = {
  emerald: 'bg-[#34d399]',
  amber: 'bg-[#fbbf24]',
  rose: 'bg-[#f87171]',
  sky: 'bg-[#60a5fa]',
};

export function StatusDot({ tone, pulse = false, className }: StatusDotProps) {
  return (
    <span
      aria-hidden="true"
      className={cn(
        'inline-flex h-2 w-2 shrink-0 rounded-full border border-transparent forced-colors:border-[CanvasText]',
        DOT_BG[tone],
        pulse ? 'opacity-100' : 'opacity-85',
        className,
      )}
    />
  );
}

interface StatusPulseHighlightProps {
  active: boolean;
  tone: 'amber' | 'rose';
  children: ReactNode;
  className?: string;
}

export function StatusPulseHighlight({
  active,
  tone,
  children,
  className,
}: StatusPulseHighlightProps) {
  const prefersReducedMotion = useReducedMotion();
  const glow =
    tone === 'amber'
      ? '0 0 0 1px rgba(251, 191, 36, 0.55)'
      : '0 0 0 1px rgba(248, 113, 113, 0.55)';

  return (
    <motion.div
      animate={
        active && !prefersReducedMotion
          ? { boxShadow: ['0 0 0 0 rgba(0,0,0,0)', glow, '0 0 0 0 rgba(0,0,0,0)'] }
          : { boxShadow: '0 0 0 0 rgba(0,0,0,0)' }
      }
      transition={prefersReducedMotion ? { duration: 0 } : { duration: 0.6, ease: 'easeOut' }}
      className={className}
    >
      {children}
    </motion.div>
  );
}
