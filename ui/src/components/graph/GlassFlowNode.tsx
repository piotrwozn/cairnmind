import { Handle, Position, type Node, type NodeProps } from '@xyflow/react';
import { BookOpen, FileCode2, FlaskConical, Layers, Quote } from 'lucide-react';
import { GlassBadge, statusToTone } from '@/components/glass/GlassBadge';
import { OriginBadge } from '@/components/glass/OriginBadge';
import { cn } from '@/lib/utils';
import type { GraphNodeData, OriginCategory } from '@/types/contracts';

export interface FlowNodePayload extends Record<string, unknown> {
  node: GraphNodeData;
  dimmed: boolean;
  highlighted: boolean;
  selectedFocus: boolean;
  draftPreview?: boolean;
}

export type CairnmindFlowNode = Node<FlowNodePayload, 'glassNode'>;

function nodeIcon(node: GraphNodeData) {
  if (node.category === 'source_file') return FileCode2;
  if (node.category === 'evidence') {
    return node.meta.evidence_type === 'test_run' ? FlaskConical : Quote;
  }
  if (node.category === 'claim') return BookOpen;
  return Layers;
}

function accentBorder(
  status: string,
  selectedFocus: boolean,
  highlighted: boolean,
  draftPreview?: boolean,
): string {
  if (draftPreview) return 'border-dashed border-[#34d399] bg-[rgba(52,211,153,0.12)]';
  if (selectedFocus) return 'border-[#34d399] bg-[rgba(52,211,153,0.12)]';
  switch (status.toUpperCase()) {
    case 'REJECTED':
    case 'CONFLICT':
    case 'FAIL':
      return highlighted
        ? 'border-[#f87171] bg-[rgba(248,113,113,0.12)]'
        : 'border-[rgba(248,113,113,0.35)] bg-[#131317]';
    case 'STALE':
    case 'STALE_CODE':
      return highlighted
        ? 'border-[#fbbf24] bg-[rgba(251,191,36,0.12)]'
        : 'border-[rgba(251,191,36,0.35)] bg-[#131317]';
    case 'VERIFIED':
    case 'PASS':
      return highlighted
        ? 'border-[#34d399] bg-[rgba(52,211,153,0.12)]'
        : 'border-[rgba(52,211,153,0.28)] bg-[#131317]';
    default:
      return 'border-white/[0.12] bg-[#131317]';
  }
}

export function GlassFlowNode({ data }: NodeProps<CairnmindFlowNode>) {
  const { node, dimmed, highlighted, selectedFocus, draftPreview } = data;
  const Icon = nodeIcon(node);
  const tone = statusToTone(node.status);
  const rawOriginCat = node.meta.origin_category;
  const originCategory: OriginCategory | undefined =
    rawOriginCat === 'ENGINE_VERIFIED' ||
    rawOriginCat === 'HUMAN_REPO' ||
    rawOriginCat === 'MCP_DEGRADED'
      ? rawOriginCat
      : undefined;

  return (
    <div
      className={cn(
        'w-[236px] rounded-[6px] border px-3 py-2.5 transition-all duration-150',
        accentBorder(node.status, selectedFocus, highlighted, draftPreview),
        dimmed ? 'opacity-25' : 'opacity-100',
      )}
    >
      {node.column > 0 && (
        <Handle
          type="target"
          position={Position.Left}
          className="!h-2 !w-2 !border-white/[0.25] !bg-[#18181d]"
        />
      )}

      <div className="flex items-center justify-between gap-1.5">
        <div className="flex min-w-0 items-center gap-1.5">
          <Icon className="h-3.5 w-3.5 shrink-0 text-[#e4e4e7]" strokeWidth={1.6} />
          <span
            title={node.label}
            className="truncate text-[11px] font-semibold text-[#fafafa] font-mono-tabular"
          >
            {node.label}
          </span>
        </div>
        <GlassBadge tone={draftPreview ? 'emerald' : tone} className="shrink-0 text-[10px]">
          {draftPreview ? 'DRAFT' : node.status}
        </GlassBadge>
      </div>

      <div className="mt-1.5 flex items-center justify-between gap-1.5">
        <div
          className="min-w-0 truncate text-[10px] text-[#a1a1aa] font-mono-tabular"
          title={node.subtitle}
        >
          {node.subtitle}
        </div>
        {originCategory && <OriginBadge category={originCategory} compact />}
      </div>

      {node.column < 3 && (
        <Handle
          type="source"
          position={Position.Right}
          className="!h-2 !w-2 !border-white/[0.25] !bg-[#18181d]"
        />
      )}
    </div>
  );
}
