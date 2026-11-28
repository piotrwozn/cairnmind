import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '@/App';
import { ApiReadOnlyError } from '@/api/adapter';
import { HttpCockpitAdapter } from '@/api/httpAdapter';
import { MockCockpitAdapter } from '@/mocks/mockAdapter';
import { WORKSPACE_PLAN_NOTE, WORKSPACE_RECORD_NOTE } from '@/lib/workspaceNote';

class QuietEventSource {
  addEventListener() {}
  removeEventListener() {}
  close() {}
}

function renderMockApp() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <App />
    </QueryClientProvider>,
  );
}

describe('the cockpit saves proposals only', () => {
  beforeEach(() => {
    vi.stubGlobal('EventSource', QuietEventSource as unknown as typeof EventSource);
    window.history.replaceState({}, '', '/?mock=1');
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.history.replaceState({}, '', '/');
  });

  it('has no button that creates, edits or promotes a plan, and says where a person does it', async () => {
    const user = userEvent.setup();
    renderMockApp();
    await user.click(await screen.findByRole('button', { name: /Draft State Manager/i }));
    await waitFor(() => expect(screen.getAllByText(WORKSPACE_PLAN_NOTE).length).toBeGreaterThan(0));

    expect(screen.queryByRole('button', { name: /Draft Plan/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Edit/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Promote/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Draft' })).not.toBeInTheDocument();
    // What stays: a proposal of a task or a fact.
    expect(screen.getByRole('button', { name: /Quick Task/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Add Fact/i })).toBeInTheDocument();
  });

  it('has no button that accepts or ignores a detected decision, and says where a person does it', async () => {
    const user = userEvent.setup();
    renderMockApp();
    await user.click(await screen.findByRole('button', { name: /Plan & Drift Monitor/i }));
    await waitFor(() => expect(screen.getByText(WORKSPACE_RECORD_NOTE)).toBeInTheDocument());

    expect(screen.queryByRole('button', { name: /Zaakceptuj|Accept/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Ignoruj|Ignore/i })).not.toBeInTheDocument();
  });

  it('shows the task form without a plan to attach to, and the sentence', async () => {
    const user = userEvent.setup();
    renderMockApp();
    await user.click(await screen.findByRole('button', { name: /Draft State Manager/i }));
    await user.click(await screen.findByRole('button', { name: /Quick Task/i }));

    expect(screen.queryByText('Attach to Plan')).not.toBeInTheDocument();
    expect(screen.getAllByText(WORKSPACE_PLAN_NOTE).length).toBeGreaterThan(0);
  });
});

describe('the adapters cannot do what the back end refuses', () => {
  it('has no adapter call that decides a record or writes a plan', () => {
    for (const adapter of [new HttpCockpitAdapter(), new MockCockpitAdapter()]) {
      for (const name of ['decideDetectedDecision', 'createPlan', 'updatePlan', 'promotePlan']) {
        expect(name in adapter).toBe(false);
      }
    }
  });

  it('keeps a saved fact and a saved task as proposals, and a task never joins a plan', async () => {
    const mock = new MockCockpitAdapter();
    const fact = await mock.createFact({
      kind: 'fact',
      key: 'k.one',
      title: 't',
      content: 'c',
      expected_version: 0,
    });
    expect(fact.claim.status).toBe('proposed');
    expect(fact.claim.provenance_status).toBe('UNVERIFIED');

    const task = await mock.createTask({ title: 'Standalone', expected_version: 0 });
    expect(task.task.plan_id).toBe('standalone-drafts');
    expect(task.task.status).toBe('draft');
  });

  it('refuses to clone a plan version as a draft plan with the workspace sentence', async () => {
    const mock = new MockCockpitAdapter();
    const snap = await mock.fetchSnapshot();
    const plan = snap.plans![0];
    await expect(mock.cloneVersionAsDraft('plan', plan.id, plan.version)).rejects.toThrow(
      new ApiReadOnlyError(WORKSPACE_PLAN_NOTE).message,
    );
  });

  it('marks what the cockpit saves, a clone of a claim included, as degraded and unverified', async () => {
    const mock = new MockCockpitAdapter();
    const fact = await mock.createFact({ kind: 'fact', key: 'k.two', title: 't', content: 'c', expected_version: 0 });
    const task = await mock.createTask({ title: 'Standalone', expected_version: 0 });
    for (const origin of [fact.claim.origin, task.task.origin]) {
      expect(origin?.category).toBe('MCP_DEGRADED');
      expect(origin?.origin_evidence).toBe('degraded');
    }
    const verified = (await mock.fetchSnapshot()).claims!.find((c) => c.provenance_status === 'VERIFIED')!;
    const clone = await mock.cloneVersionAsDraft('claim', verified.id, verified.version);
    const cloned = clone.draft_claim;
    expect(cloned?.provenance_status).toBe('UNVERIFIED');
    expect(cloned?.origin?.origin_evidence).toBe('degraded');
  });
});
