import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AskPanel } from '@/components/ask/AskPanel';
import * as apiClient from '@/api/client';
import type { AskResponse, UiSnapshot } from '@/types/contracts';

function makeSnapshot(projectId: string, name: string): UiSnapshot {
  return {
    project: {
      id: projectId,
      name,
      root: `/repo/${projectId}`,
      branch: 'main',
      head: 'abcdef123456',
      fingerprint: `fp-${projectId}`,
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
}

function makeTurn(id: string, query: string, answer: string): AskResponse {
  return {
    id,
    query,
    status: 'PARTIAL',
    answer,
    citations: [],
    tier_used: 'tier_0_fts_evidence',
    latency_ms: 5,
    cached: false,
    fallback_mode: true,
    fallback_reason: 'Test fixture',
    unknowns: [],
    timestamp: '2026-12-03T10:00:00Z',
  };
}

describe('AskPanel sessionStorage hydration guard (#734)', () => {
  beforeEach(() => {
    window.sessionStorage.clear();
  });

  it('does not overwrite saved project history when snapshot starts undefined, and isolates switched projects', async () => {
    const turnA = makeTurn('ask-a1', 'Question for project A?', 'Saved answer for A.');
    const turnB = makeTurn('ask-b1', 'Question for project B?', 'Saved answer for B.');
    window.sessionStorage.setItem('cairnmind:ask-history:proj-a', JSON.stringify([turnA]));
    window.sessionStorage.setItem('cairnmind:ask-history:proj-b', JSON.stringify([turnB]));

    const setItemSpy = vi.spyOn(Storage.prototype, 'setItem');
    const sharedProps = {
      changedFingerprints: {},
      liveStaleClaimIds: new Set<string>(),
      onSelectCitation: vi.fn(),
      onPinAsFact: vi.fn(),
    };

    const { rerender } = render(<AskPanel snapshot={undefined} {...sharedProps} />);

    // Unbound render must never write a default key or erase proj-a's saved history.
    expect(setItemSpy).not.toHaveBeenCalled();
    expect(window.sessionStorage.getItem('cairnmind:ask-history:default')).toBeNull();
    expect(JSON.parse(window.sessionStorage.getItem('cairnmind:ask-history:proj-a') ?? '[]')).toHaveLength(1);

    rerender(<AskPanel snapshot={makeSnapshot('proj-a', 'Project A')} {...sharedProps} />);
    expect(screen.getByText('Saved answer for A.')).toBeInTheDocument();
    expect(JSON.parse(window.sessionStorage.getItem('cairnmind:ask-history:proj-a') ?? '[]')).toEqual([turnA]);
    expect(JSON.parse(window.sessionStorage.getItem('cairnmind:ask-history:proj-b') ?? '[]')).toEqual([turnB]);

    // Switching projects must synchronously clear A's UI without flashing before effects run.
    rerender(<AskPanel snapshot={makeSnapshot('proj-b', 'Project B')} {...sharedProps} />);
    expect(screen.queryByText('Saved answer for A.')).not.toBeInTheDocument();
    expect(screen.getByText('Saved answer for B.')).toBeInTheDocument();

    // Switching transiently to undefined must also hide B's UI synchronously without wiping storage.
    rerender(<AskPanel snapshot={undefined} {...sharedProps} />);
    expect(screen.queryByText('Saved answer for B.')).not.toBeInTheDocument();
    expect(JSON.parse(window.sessionStorage.getItem('cairnmind:ask-history:proj-a') ?? '[]')).toEqual([turnA]);
    expect(JSON.parse(window.sessionStorage.getItem('cairnmind:ask-history:proj-b') ?? '[]')).toEqual([turnB]);

    setItemSpy.mockRestore();
  });

  it('aborts and discards in-flight askCockpit answers when switching projects before completion', async () => {
    window.sessionStorage.clear();
    let resolvePending!: (val: AskResponse) => void;
    let capturedSignal: AbortSignal | undefined;
    const askSpy = vi.spyOn(apiClient, 'askCockpit').mockImplementation((_req, signal) => {
      capturedSignal = signal;
      return new Promise<AskResponse>((resolve) => {
        resolvePending = resolve;
      });
    });

    const sharedProps = {
      changedFingerprints: {},
      liveStaleClaimIds: new Set<string>(),
      onSelectCitation: vi.fn(),
      onPinAsFact: vi.fn(),
    };
    const { rerender } = render(<AskPanel snapshot={makeSnapshot('proj-a', 'Project A')} {...sharedProps} />);

    const input = screen.getByPlaceholderText(/Ask about architecture/i);
    fireEvent.change(input, { target: { value: 'Delayed question for A' } });
    fireEvent.submit(input.closest('form')!);
    expect(askSpy).toHaveBeenCalledTimes(1);
    expect(capturedSignal?.aborted).toBe(false);

    rerender(<AskPanel snapshot={makeSnapshot('proj-b', 'Project B')} {...sharedProps} />);
    await waitFor(() => {
      expect(capturedSignal?.aborted).toBe(true);
    });

    // Even if an underlying transport resolves after abort/switch, proj-b must never persist or display A's answer.
    resolvePending(makeTurn('ask-stale-a', 'Delayed question for A', 'Leaked answer from A'));
    await Promise.resolve();
    await Promise.resolve();

    expect(screen.queryByText('Leaked answer from A')).not.toBeInTheDocument();
    expect(window.sessionStorage.getItem('cairnmind:ask-history:proj-b')).toBe('[]');
    askSpy.mockRestore();
  });
});
