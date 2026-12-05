import type {
  AskRequest,
  AskResponse,
  CloneVersionResponse,
  ConflictErrorDetail,
  CreateFactInput,
  CreateTaskInput,
  DoctorResponse,
  DriftMonitorQuery,
  DriftMonitorResponse,
  DropSessionResponse,
  EvidenceClaim,
  ExportSnapshotResponse,
  FileContextResponse,
  PlanTask,
  ReindexResponse,
  ReverifyResponse,
  UiSnapshot,
  VersionEntityKind,
  VersionHistoryResponse,
} from '@/types/contracts';

export class ApiConflictError extends Error {
  readonly status = 409;
  readonly conflict: ConflictErrorDetail;

  constructor(conflict: ConflictErrorDetail) {
    super(conflict.detail || 'Version conflict (409 stale_plan_version)');
    this.name = 'ApiConflictError';
    this.conflict = conflict;
  }
}

export class ApiReadOnlyError extends Error {
  readonly status = 403;

  constructor(message: string) {
    super(message || 'Cockpit is in read-only mode.');
    this.name = 'ApiReadOnlyError';
  }
}

export class ApiAuthError extends Error {
  readonly status = 401;

  constructor(message: string) {
    super(
      message ||
        'UI session authentication required. Open the bootstrap URL printed by `cairnmind ui`.',
    );
    this.name = 'ApiAuthError';
  }
}

export interface MockControls {
  simulateFileEdit: (filePath: string) => Promise<{ file_path: string; new_sha256: string; claim_ids: string[] }>;
  setReadOnly: (readOnly: boolean) => void;
  setLlmOffline: (offline: boolean) => void;
  getMockFlags: () => { readOnly: boolean; llmOffline: boolean };
}

/**
 * Thin backend adapter contract.
 * Keeps every React component decoupled from URL layout so the UI can target either
 * the local Python FastAPI server (`/api/ui/*`) or a future multi-project Rust manager
 * (`/api/projects/{project_id}/*`) without rewriting any view component.
 */
export interface CockpitApiAdapter {
  readonly mode: 'http' | 'mock';
  readonly projectId: string | null;

  fetchSnapshot(): Promise<UiSnapshot>;
  fetchFileContext(path: string, lineStart: number, lineEnd: number, claimId?: string): Promise<FileContextResponse>;
  triggerReverify(): Promise<ReverifyResponse>;
  dropSessionLock(sessionId: string): Promise<DropSessionResponse>;

  // Phase 1: Interactive Ask
  ask(request: AskRequest, signal?: AbortSignal): Promise<AskResponse>;

  // Phase 2: Plan & Drift Monitor
  fetchDriftMonitor(query?: DriftMonitorQuery): Promise<DriftMonitorResponse>;

  // Phase 3: proposals only (a person confirms in the workspace)
  createTask(input: CreateTaskInput): Promise<{ ok: boolean; task: PlanTask; state_rev: number }>;
  createFact(input: CreateFactInput): Promise<{ ok: boolean; claim: EvidenceClaim; state_rev: number }>;

  // Phase 4: Versioning & Operational Quick Actions
  fetchVersionHistory(
    entityKind: VersionEntityKind,
    entityId: string,
    fromVersion?: number,
    toVersion?: number,
  ): Promise<VersionHistoryResponse>;
  cloneVersionAsDraft(
    entityKind: VersionEntityKind,
    entityId: string,
    sourceVersion: number,
    titleSuffix?: string,
  ): Promise<CloneVersionResponse>;
  triggerReindex(): Promise<ReindexResponse>;
  fetchDoctor(): Promise<DoctorResponse>;
  exportTeamSnapshot(preview?: boolean): Promise<ExportSnapshotResponse>;

  // Optional mock-only interactive testing controls
  mockControls?: MockControls;
}
