interface CairnMarkProps {
  size?: number;
  className?: string;
  mono?: boolean;
}

/**
 * Cairnmind 3-stone Cairn brand mark (Crisp White + Verification Emerald + Zinc).
 */
export function CairnMark({ size = 18, className, mono = false }: CairnMarkProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 28 28"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      aria-hidden="true"
      className={className}
    >
      <rect
        x="4"
        y="19"
        width="20"
        height="5"
        rx="1.5"
        fill={mono ? 'currentColor' : '#fafafa'}
        fillOpacity={0.96}
      />
      <rect
        x="7"
        y="12.5"
        width="14"
        height="4.8"
        rx="1.5"
        fill={mono ? 'currentColor' : '#34d399'}
        fillOpacity={mono ? 0.85 : 1}
      />
      <rect
        x="10.2"
        y="6"
        width="7.6"
        height="4.6"
        rx="1.5"
        fill={mono ? 'currentColor' : '#a1a1aa'}
        fillOpacity={mono ? 0.7 : 1}
      />
    </svg>
  );
}
