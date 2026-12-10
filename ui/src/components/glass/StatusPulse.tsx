import { motion } from 'framer-motion';
import type { ReactNode } from 'react';
import { cn } from '@/lib/utils';

interface StatusDotProps {
  tone: 'emerald' | 'amber' | 'rose' | 'sky';
  pulse?: boolean;
  className?: string;
}

const DOT_BG: Record<StatusDotProps['tone'], string> = {
  emerald: 'bg-[#8fd08a]',
  amber: 'bg-[#f0cf87]',
  rose: 'bg-[#f47067]',
  sky: 'bg-[#87afd7]',
};

export function StatusDot({ tone, pulse = false, className }: StatusDotProps) {
  return (
    <span
      aria-hidden="true"
      className={cn(
        'inline-flex h-2 w-2 shrink-0 rounded-[2px] border border-transparent forced-colors:border-[CanvasText]',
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

/**
 * Triggers a deterministic 600ms semantic border highlight on live SSE state flips.
 */
export function StatusPulseHighlight({
  active,
  tone,
  children,
  className,
}: StatusPulseHighlightProps) {
  const glow =
    tone === 'amber'
      ? '0 0 0 1px rgba(240, 207, 135, 0.6)'
      : '0 0 0 1px rgba(244, 112, 103, 0.6)';

  return (
    <motion.div
      animate={
        active
          ? { boxShadow: ['0 0 0 0 rgba(0,0,0,0)', glow, '0 0 0 0 rgba(0,0,0,0)'] }
          : { boxShadow: '0 0 0 0 rgba(0,0,0,0)' }
      }
      transition={{ duration: 0.6, ease: 'easeOut' }}
      className={className}
    >
      {children}
    </motion.div>
  );
}
