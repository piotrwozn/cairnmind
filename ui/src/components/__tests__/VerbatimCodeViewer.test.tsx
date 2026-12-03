import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import * as apiClient from '@/api/client';
import { InspectorDrawer } from '@/components/layout/InspectorDrawer';
import { VerbatimCodeViewer } from '@/components/provenance/VerbatimCodeViewer';
import type { EvidenceClaim, UiSnapshot } from '@/types/contracts';

describe('VerbatimCodeViewer claim disambiguation (#739)', () => {
  it('passes claim.id when requesting file context', async () => {
    const spy = vi.spyOn(apiClient, 'fetchFileContext').mockResolvedValue({
      path: 'shared.py',
      line_start: 1,
      line_end: 5,
      total_lines: 5,
      current_disk_sha256: 'abc123',
      lines: [{ number: 1, text: "WORKTREE = 'secondary'" }],
    });

    const claim: EvidenceClaim = {
      id: 'claim-sec-42',
      kind: 'fact',
      key: 'sec-shared',
      title: 'Shared in secondary',
      content: 'Secondary branch constant',
      status: 'proposed',
      provenance_status: 'UNVERIFIED',
      source_path: 'shared.py',
      line_start: 1,
      line_end: 2,
      verbatim_quote: "WORKTREE = 'secondary'",
      recorded_sha256: 'abc123',
      current_disk_sha256: 'abc123',
      quote_survives: true,
      drift_kind: 'MATCH',
      updated_at: '2026-12-03T10:00:00Z',
      task_ids: [],
      version: 1,
    };

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <VerbatimCodeViewer claim={claim} />
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(spy).toHaveBeenCalledWith('shared.py', 1, 19, 'claim-sec-42');
    });
    spy.mockRestore();
  });

  it('passes citation.claim_id from InspectorDrawer synthetic Ask citation instead of cit-<id>', async () => {
    const spy = vi.spyOn(apiClient, 'fetchFileContext').mockResolvedValue({
      path: 'shared.py',
      line_start: 1,
      line_end: 5,
      total_lines: 5,
      current_disk_sha256: 'abc123',
      lines: [{ number: 1, text: "WORKTREE = 'secondary'" }],
    });

    const snapshot: UiSnapshot = {
      project: {
        id: 'proj-1',
        name: 'demo',
        root: '/repo/primary',
        branch: 'main',
        head: 'abcdef123456',
        fingerprint: 'fp-1',
        mode: 'live',
      },
      capabilities: {
        writable: true,
        read_only_reason: null,
        ask_available: true,
        llm_configured: false,
        multi_project: true,
        supported_export_modes: ['team'],
      },
      state_rev: 1,
      updated_at: '2026-12-03T10:00:00Z',
      sessions: [],
      plans: [],
      tasks: [],
      claims: [],
      graph: { nodes: [], edges: [] },
      audit_log: [],
    };

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <InspectorDrawer
          selection={{
            kind: 'citation',
            id: 'cit-claim-sec-99',
            citation: {
              id: 'cit-claim-sec-99',
              claim_id: 'claim-sec-99',
              file_path: 'shared.py',
              line_start: 1,
              line_end: 2,
              fingerprint: 'abc123',
              verbatim_quote: "WORKTREE = 'secondary'",
            },
          }}
          snapshot={snapshot}
          onClose={() => {}}
          onJumpTo={() => {}}
          onDropSession={() => {}}
          droppingSessionId={null}
          onOpenVersions={() => {}}
        />
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(spy).toHaveBeenCalledWith('shared.py', 1, 19, 'claim-sec-99');
    });
    spy.mockRestore();
  });
});
