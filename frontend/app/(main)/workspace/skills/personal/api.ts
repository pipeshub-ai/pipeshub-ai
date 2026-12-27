import type { AxiosRequestConfig } from 'axios';
import { apiClient, isProcessedError } from '@/lib/api';
import type {
  ImportPreview,
  ImportSaveResult,
  Skill,
  SkillCandidate,
  SkillMetadata,
  SkillSearchMatch,
  SkillShareEntry,
  SkillUsage,
  SkillVersionSummary,
  SkillWritePayload,
} from './types';

const BASE_URL = '/api/v1/skills';

/** Saving an import sends its preview request to `save`: the server fetches the source again and saves it only if
 * the content still matches `digest`. */
export interface ImportSave {
  digest: string;
  name: string;
  /** Import without the files the preview refused; without it, a source with a refused file is not imported. */
  acceptRefusals?: boolean;
}

/** A save fetches its source again and stores every file (up to 50 MB), so it may take longer than other calls. */
export const IMPORT_SAVE_TIMEOUT_MS = 180_000;

/** A create with files sends up to 66 MB from the browser: on a slow link the upload alone can take many minutes, so
 * this call has no client timeout of its own worth the name, only a bound against a connection that never ends. */
export const CREATE_WITH_FILES_TIMEOUT_MS = 30 * 60_000;

type ImportSource = 'npm' | 'url' | 'upload';

async function previewImport(source: ImportSource, body: unknown, config?: AxiosRequestConfig): Promise<ImportPreview> {
  const path = `${BASE_URL}/import/${source}/preview`;
  const { data } = config ? await apiClient.post(path, body, config) : await apiClient.post(path, body);
  return data;
}

async function saveImport(
  source: ImportSource,
  body: unknown,
  save: ImportSave,
  config?: AxiosRequestConfig,
): Promise<ImportSaveResult> {
  const params = { digest: save.digest, name: save.name, ...(save.acceptRefusals ? { acceptRefusals: true } : {}) };
  const { data } = await apiClient.post(`${BASE_URL}/import/${source}/save`, body, {
    ...config,
    params,
    timeout: IMPORT_SAVE_TIMEOUT_MS,
    // The import dialog says why a save failed (and asks for a new preview on a conflict): one message, not two.
    suppressErrorToast: true,
  });
  return data;
}

/** What a failed skills request says: its HTTP status and the server's own words. Reads the error the API client
 * rejects with (`ProcessedError`: `statusCode`, `message`) as well as a bare axios error (`response`). */
export function skillRequestFailure(error: unknown): { status?: number; detail?: string } {
  if (!error || typeof error !== 'object') return {};
  const e = error as {
    type?: unknown;
    statusCode?: number;
    message?: unknown;
    response?: { status?: number; data?: { detail?: unknown } };
  };
  if (e.response) {
    const detail = e.response.data?.detail;
    // A file refusal says why in `detail.message` (and names the file in `detail.path`).
    const said = detail && typeof detail === 'object' ? (detail as { message?: unknown }).message : detail;
    return { status: e.response.status, detail: typeof said === 'string' && said ? said : undefined };
  }
  const processed = typeof e.type === 'string' && typeof e.message === 'string' && e.message;
  // A skill conflict says what changed in `detail.message`, which the generic 409 text does not carry.
  const original = (error as { originalError?: { response?: { data?: { detail?: unknown } } } }).originalError;
  const conflict = original?.response?.data?.detail;
  if (e.statusCode === 409 && conflict && typeof conflict === 'object') {
    const said = (conflict as { message?: unknown }).message;
    if (typeof said === 'string' && said) return { status: 409, detail: said };
  }
  return { status: e.statusCode, detail: processed ? (e.message as string) : undefined };
}

/**
 * A text resource as the API answers it: the file's text, or (through the Node gateway) that text sent as a JSON
 * string, or a JSON file's content parsed into a JSON value. Each is shown as the text it holds.
 */
export function resourceText(data: unknown): string {
  if (typeof data !== 'string') return JSON.stringify(data, null, 2) ?? '';
  if (!data.startsWith('"')) return data;
  try {
    const decoded: unknown = JSON.parse(data);
    return typeof decoded === 'string' ? decoded : data;
  } catch {
    return data;
  }
}

const uploadForm = (file: File): FormData => {
  const form = new FormData();
  form.append('file', file);
  return form;
};

const MULTIPART: AxiosRequestConfig = { headers: { 'Content-Type': 'multipart/form-data' } };

/** A file the "New skill" form holds until Create: an uploaded `file`, or `text` written in the form. */
export type StagedSkillFile = { path: string; file?: File; text?: string };

/** A staged file as the part it is sent as: its own bytes, or its text as a UTF-8 file. */
const stagedPart = (staged: StagedSkillFile): Blob =>
  staged.file ?? new Blob([staged.text ?? ''], { type: 'text/plain;charset=utf-8' });

/** The new skill's fields and files as `POST /with-files` takes them: `paths` names each `files` part, in order. */
const createForm = (payload: SkillWritePayload, staged: StagedSkillFile[]): FormData => {
  const form = new FormData();
  form.append('payload', JSON.stringify(payload));
  form.append('paths', JSON.stringify(staged.map((s) => s.path)));
  for (const s of staged) form.append('files', stagedPart(s), s.path.split('/').pop() || s.path);
  return form;
};

const record = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : {};

/** A refusal of `createSkillWithFiles` about one file: the path the server names (the envelope's `error.details.path`,
 * or `detail.path` of a body passed through), its status (400 bad path, 413 too large, 415 a kind of file a skill may
 * not hold) and the server's words. */
export function stagedFileRefusal(error: unknown): { path: string; status?: number; message: string } | null {
  if (!error || typeof error !== 'object') return null;
  const e = error as {
    statusCode?: number;
    details?: unknown;
    response?: { status?: number; data?: { detail?: unknown } };
    originalError?: { response?: { status?: number; data?: { detail?: unknown } } };
  };
  const response = e.response ?? e.originalError?.response;
  const fields = { ...record(response?.data?.detail), ...record(e.details) };
  const { path, message } = fields;
  if (typeof path !== 'string' || !path) return null;
  const words = typeof message === 'string' ? message : isProcessedError(error) ? error.message : '';
  return { path, status: response?.status ?? e.statusCode, message: words };
}

/** A failure that may have come after the server created the skill: the answer was lost (no status: the network or
 * the timeout) or the server failed (5xx) without naming a file. A refusal (4xx, or one naming a file) created nothing. */
function answerMayBeLost(error: unknown): boolean {
  if (stagedFileRefusal(error)) return false;
  const { status } = skillRequestFailure(error);
  return !status || status >= 500;
}

/** Whether a skill named `name` exists now: true or false, or null when the server's answer doesn't tell. */
async function nameTaken(name: string | undefined): Promise<boolean | null> {
  const trimmed = name?.trim();
  if (!trimmed) return null;
  try {
    await apiClient.get(`${BASE_URL}/${encodeURIComponent(trimmed)}`, { suppressErrorToast: true });
    return true;
  } catch (error) {
    return skillRequestFailure(error).status === 404 ? false : null;
  }
}

/** The skill as `payload` and `staged` would have created it, if it exists now; else null. Its description,
 * instructions, file paths and file bytes must be the ones sent, so a skill of that name made some other way is not
 * taken for this one. Callers also check that the name was free before the create (`nameTaken`): a skill that already held it
 * with the same text and files would otherwise pass. */
async function createdAsSent(payload: SkillWritePayload, staged: StagedSkillFile[]): Promise<Skill | null> {
  const name = payload.name?.trim();
  if (!name) return null;
  const skill = await SkillsApi.getSkill(name);
  const same = (a: string | null | undefined, b: string | null | undefined) => (a ?? '').trim() === (b ?? '').trim();
  const stored = Object.values(skill?.resources ?? {}).flat().sort();
  const sent = staged.map((s) => s.path).sort();
  const sameFiles = stored.length === sent.length && stored.every((path, i) => path === sent[i]);
  if (!skill || !sameFiles || !same(skill.description, payload.description) || !same(skill.body, payload.body)) {
    return null;
  }
  // Another request may have created the name after the check, with the same text and paths: only the bytes tell.
  for (const s of staged) {
    const [held, sentBytes] = await Promise.all([
      SkillsApi.downloadResource(name, s.path).then(bytesOf),
      bytesOf(stagedPart(s)),
    ]);
    if (held.length !== sentBytes.length || held.some((b, i) => b !== sentBytes[i])) return null;
  }
  return skill;
}

const bytesOf = (blob: Blob): Promise<Uint8Array> =>
  new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(new Uint8Array(reader.result as ArrayBuffer));
    reader.onerror = () => reject(reader.error ?? new Error('Could not read the file'));
    reader.readAsArrayBuffer(blob);
  });

export const SkillsApi = {
  // ── Catalog ──

  async listSkills(params?: { category?: string; status?: string; q?: string }): Promise<SkillMetadata[]> {
    const { data } = await apiClient.get(BASE_URL, { params });
    return data?.skills ?? [];
  },

  async getCategories(): Promise<{ categories: string[]; tags: string[] }> {
    const { data } = await apiClient.get(`${BASE_URL}/_categories`);
    return { categories: data?.categories ?? [], tags: data?.tags ?? [] };
  },

  async search(q: string, category?: string, limit = 10): Promise<SkillSearchMatch[]> {
    const { data } = await apiClient.get(`${BASE_URL}/_search`, { params: { q, category, limit } });
    return data?.results ?? [];
  },

  async getSkill(name: string): Promise<Skill> {
    const { data } = await apiClient.get(`${BASE_URL}/${encodeURIComponent(name)}`);
    return data;
  },

  async exportSkill(name: string): Promise<string> {
    const { data } = await apiClient.get(`${BASE_URL}/${encodeURIComponent(name)}/export`, {
      responseType: 'text',
    });
    return data;
  },

  async createSkill(payload: SkillWritePayload): Promise<SkillMetadata> {
    const { data } = await apiClient.post(BASE_URL, payload);
    return data;
  },

  /**
   * Creates a skill and its files in one request: the server stores all of them or nothing. `onProgress` gets the
   * share of the request sent so far (0 to 1). A refused file is named in the error (`stagedFileRefusal`).
   *
   * When the request fails after it was sent whole and the answer may be lost (`answerMayBeLost`), the server may
   * have created the skill all the same: it is looked up, and returned when it is there as it was sent.
   */
  async createSkillWithFiles(
    payload: SkillWritePayload,
    staged: StagedSkillFile[],
    onProgress?: (fraction: number) => void,
  ): Promise<SkillMetadata> {
    let sentWhole = false;
    // Only a name that was free before can be recovered as this create's after a lost answer.
    const takenBefore = await nameTaken(payload.name);
    try {
      const { data } = await apiClient.post(`${BASE_URL}/with-files`, createForm(payload, staged), {
        ...MULTIPART,
        timeout: CREATE_WITH_FILES_TIMEOUT_MS,
        suppressErrorToast: true, // the form marks the refused file, or says why the create failed
        onUploadProgress: (event: { loaded: number; total?: number }) => {
          if (!event.total) return;
          const fraction = Math.min(1, event.loaded / event.total);
          if (fraction >= 1) sentWhole = true;
          onProgress?.(fraction);
        },
      });
      return data;
    } catch (error) {
      if (sentWhole && takenBefore === false && answerMayBeLost(error)) {
        const created = await createdAsSent(payload, staged).catch(() => null);
        if (created) return created;
      }
      throw error;
    }
  },

    async updateSkill(
    name: string,
    payload: SkillWritePayload,
    expectedUpdatedAt?: string | number | null,
  ): Promise<SkillMetadata> {
    const headers: Record<string, string> = {};
    if (expectedUpdatedAt !== undefined) {
      const token = String(expectedUpdatedAt ?? '');
      if (token.length === 0) {
        throw new Error('Skill update requires a last-seen updatedAt (If-Match)');
      }
      headers['If-Match'] = token;
    }
    // A concurrent edit is answered by the editor's own "reload" toast, not the generic one.
    const { data } = await apiClient.put(`${BASE_URL}/${encodeURIComponent(name)}`, payload, {
      headers,
      suppressErrorToast: isSkillConflictError,
    });
    return data;
  },

  async deprecateSkill(name: string, reason: string, replacedBy?: string | null): Promise<void> {
    await apiClient.post(`${BASE_URL}/${encodeURIComponent(name)}/deprecate`, {
      reason,
      replaced_by: replacedBy || null,
    });
  },

  /** Reversible mute — hides the skill from every agent-facing surface without touching content/version. */
  async disableSkill(name: string): Promise<SkillMetadata> {
    const { data } = await apiClient.post(`${BASE_URL}/${encodeURIComponent(name)}/disable`);
    return data;
  },

  /** Reverses `disableSkill`. Never un-deprecates. */
  async enableSkill(name: string): Promise<SkillMetadata> {
    const { data } = await apiClient.post(`${BASE_URL}/${encodeURIComponent(name)}/enable`);
    return data;
  },

  async getUsage(name: string): Promise<SkillUsage> {
    const { data } = await apiClient.get(`${BASE_URL}/${encodeURIComponent(name)}/usage`);
    return data;
  },

  async deleteSkill(name: string, detach = false): Promise<void> {
    // A refusal because the skill is in use is told by the delete dialog, which names who uses it.
    await apiClient.delete(`${BASE_URL}/${encodeURIComponent(name)}`, {
      params: { detach },
      suppressErrorToast: (error) => skillInUseOf(error) !== null,
    });
  },

  // ── Version history ──

  async listVersions(name: string): Promise<SkillVersionSummary[]> {
    const { data } = await apiClient.get(`${BASE_URL}/${encodeURIComponent(name)}/versions`);
    return data?.versions ?? [];
  },

  async getVersion(name: string, version: string): Promise<Skill> {
    const { data } = await apiClient.get(
      `${BASE_URL}/${encodeURIComponent(name)}/versions/${encodeURIComponent(version)}`
    );
    return data;
  },

  // ── Sharing ──

  /**
   * Replaces who a skill is shared with: the owner only. An empty list makes it private again. `expectedUpdatedAt`
   * is the skill's `updatedAt` the list was read at (If-Match): a skill saved since is refused with 409.
   */
  async shareSkill(
    name: string,
    shares: SkillShareEntry[],
    expectedUpdatedAt?: string | number | null,
  ): Promise<void> {
    const token = expectedUpdatedAt === null || expectedUpdatedAt === undefined ? '' : String(expectedUpdatedAt);
    await apiClient.post(
      `${BASE_URL}/${encodeURIComponent(name)}/publish`,
      { shares: shares.map(({ target, id, role }) => ({ target, id: target === 'org' ? null : id, role })) },
      token ? { headers: { 'If-Match': token } } : undefined,
    );
  },

  async rollback(name: string, version: string): Promise<SkillMetadata> {
    const { data } = await apiClient.post(`${BASE_URL}/${encodeURIComponent(name)}/rollback`, { version });
    return data;
  },

  // ── Bundled resources ──

  /** A text file's content. A binary file would not survive as a string: use `downloadResource` for it. */
  async getResource(name: string, path: string): Promise<string> {
    const { data } = await apiClient.get(`${BASE_URL}/${encodeURIComponent(name)}/resource`, {
      params: { path },
      responseType: 'text',
    });
    return resourceText(data);
  },

  /** Any file of a skill, text or binary, as the bytes stored. */
  async downloadResource(name: string, path: string): Promise<Blob> {
    const { data } = await apiClient.get(`${BASE_URL}/${encodeURIComponent(name)}/resource`, {
      params: { path },
      responseType: 'blob',
    });
    return data;
  },

  async writeResource(name: string, path: string, content: string): Promise<void> {
    await apiClient.put(`${BASE_URL}/${encodeURIComponent(name)}/resource`, { path, content });
  },

  /** Adds or replaces one file of a skill from an upload; the server decides which binary files it admits. Answers
   * the warning the file is stored with (macros, external links, encrypted, ...), or null. */
  async uploadResourceFile(name: string, path: string, file: File): Promise<string | null> {
    const response = await apiClient.put(`${BASE_URL}/${encodeURIComponent(name)}/resource/file`, uploadForm(file), {
      ...MULTIPART,
      params: { path },
      timeout: IMPORT_SAVE_TIMEOUT_MS,
      suppressErrorToast: true, // the upload button says why it failed
    });
    const warning = (response?.data as { warning?: unknown } | undefined)?.warning;
    return typeof warning === 'string' && warning ? warning : null;
  },

  async removeResource(name: string, path: string): Promise<void> {
    await apiClient.delete(`${BASE_URL}/${encodeURIComponent(name)}/resource`, { params: { path } });
  },

  // ── Learning-loop candidates ──

  async getPendingCandidates(): Promise<SkillCandidate[]> {
    const { data } = await apiClient.get(`${BASE_URL}/candidates/pending`);
    return data?.candidates ?? [];
  },

  /** `edits` (UI-B4) approve the proposal as the reviewer changed it, in one version. */
  async approveCandidate(candidateId: string, edits?: object): Promise<SkillMetadata> {
    const url = `${BASE_URL}/candidates/${encodeURIComponent(candidateId)}/approve`;
    const { data } = edits ? await apiClient.post(url, edits) : await apiClient.post(url);
    return data;
  },

  /** UI-B4: the name people see (null: the id); the id never changes. Sends If-Match when the last save is known. */
  async renameSkill(
    name: string,
    displayName: string | null,
    expectedUpdatedAt?: string | number | null,
  ): Promise<{ name: string; displayName: string | null; changeNote: string | null }> {
    const token = expectedUpdatedAt === null || expectedUpdatedAt === undefined ? '' : String(expectedUpdatedAt);
    const { data } = await apiClient.post(
      `${BASE_URL}/${encodeURIComponent(name)}/rename`,
      { displayName },
      token ? { headers: { 'If-Match': token } } : undefined,
    );
    return data;
  },

  async rejectCandidate(candidateId: string): Promise<void> {
    await apiClient.post(`${BASE_URL}/candidates/${encodeURIComponent(candidateId)}/reject`);
  },

  // ── Package import (npm / URL / upload) — stateless preview, then the same request to `save` ──

  async previewNpmImport(commandOrName: string): Promise<ImportPreview> {
    return previewImport('npm', { command_or_name: commandOrName });
  },

  async previewUrlImport(url: string): Promise<ImportPreview> {
    return previewImport('url', { url });
  },

  async previewUploadImport(file: File): Promise<ImportPreview> {
    return previewImport('upload', uploadForm(file), MULTIPART);
  },

  async saveNpmImport(commandOrName: string, save: ImportSave): Promise<ImportSaveResult> {
    return saveImport('npm', { command_or_name: commandOrName }, save);
  },

  async saveUrlImport(url: string, save: ImportSave): Promise<ImportSaveResult> {
    return saveImport('url', { url }, save);
  },

  async saveUploadImport(file: File, save: ImportSave): Promise<ImportSaveResult> {
    return saveImport('upload', uploadForm(file), save, MULTIPART);
  },

  // ── Agent Builder skill picker ──

  async listAssignableSkills(): Promise<SkillMetadata[]> {
    const { data } = await apiClient.get(BASE_URL, { params: { status: 'active' } });
    return data?.skills ?? [];
  },
};

/**
 * The other fields of a skills 409 (`currentUpdatedAt`, `usedByAgents`, ...). Node sends them as the envelope's
 * `error.details` (read into `ProcessedError.details`); a server that still passes the skills service's body
 * through sends them inside its `detail` object. Empty for any other failure.
 */
function conflictFields(error: unknown): Record<string, unknown> {
  if (!isProcessedError(error) || error.statusCode !== 409) return {};
  const body = (error.originalError as { response?: { data?: unknown } } | undefined)?.response?.data;
  return { ...record(record(body).detail), ...(error.details ?? {}) };
}

/** PUT /skills/:name 409 that carries `currentUpdatedAt`: a concurrent edit, not a name clash. */
export function isSkillConflictError(error: unknown): boolean {
  return 'currentUpdatedAt' in conflictFields(error);
}

const strings = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((v): v is string => typeof v === 'string') : [];

const count = (value: unknown): number => (typeof value === 'number' && value > 0 ? value : 0);

/** DELETE /skills/:name 409 refused because agents or other skills still use the skill: who uses it; else null. */
export function skillInUseOf(error: unknown): SkillUsage | null {
  const fields = conflictFields(error);
  if (!('usedByAgents' in fields) && !('requiredBySkills' in fields)) return null;
  const agents = (Array.isArray(fields.usedByAgents) ? fields.usedByAgents : []).map(record);
  const named = agents.filter((a) => typeof a.name === 'string' && a.name);
  // An agent without a name is counted, never shown by its id.
  return {
    usedByAgents: named.map((a) => ({ id: String(a.id ?? ''), name: String(a.name) })),
    requiredBySkills: strings(fields.requiredBySkills),
    otherAgentCount: count(fields.otherAgentCount) + agents.length - named.length,
    otherSkillCount: count(fields.otherSkillCount),
  };
}

/** A candidate action answered 404: the candidate is no longer pending (another reviewer handled it). */
export function isCandidateGoneError(error: unknown): boolean {
  if (!error || typeof error !== 'object') return false;
  const loose = error as { statusCode?: number; response?: { status?: number } };
  return loose.response?.status === 404 || loose.statusCode === 404;
}
