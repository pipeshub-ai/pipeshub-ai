import { describe, it, expect, beforeEach, vi } from 'vitest';
import { AxiosError, AxiosHeaders, type InternalAxiosRequestConfig } from 'axios';
import { apiClient } from '@/lib/api';
import { processError } from '@/lib/api/api-error';
import {
  CREATE_WITH_FILES_TIMEOUT_MS,
  IMPORT_SAVE_TIMEOUT_MS,
  SkillsApi,
  isCandidateGoneError,
  isSkillConflictError,
  skillInUseOf,
  skillRequestFailure,
  stagedFileRefusal,
  resourceText,
} from '../api';
import type { SkillWritePayload } from '../types';

vi.mock('@/lib/api', async () => ({
  isProcessedError: (await vi.importActual<typeof import('@/lib/api/api-error')>('@/lib/api/api-error')).isProcessedError,
  apiClient: {
    get: vi.fn(),
    post: vi.fn(),
    put: vi.fn(),
    delete: vi.fn(),
  },
}));

const mockedGet = vi.mocked(apiClient.get);
const mockedPost = vi.mocked(apiClient.post);
const mockedPut = vi.mocked(apiClient.put);
const mockedDelete = vi.mocked(apiClient.delete);

const BASE_URL = '/api/v1/skills';

describe('SkillsApi', () => {
  beforeEach(() => {
    mockedGet.mockReset();
    mockedPost.mockReset();
    mockedPut.mockReset();
    mockedDelete.mockReset();
  });

  describe('listSkills', () => {
    it('hits the base URL and returns the skills array', async () => {
      mockedGet.mockResolvedValueOnce({ data: { skills: [{ name: 'pdf-extractor' }] } });
      const result = await SkillsApi.listSkills();
      expect(mockedGet).toHaveBeenCalledWith(BASE_URL, { params: undefined });
      expect(result).toEqual([{ name: 'pdf-extractor' }]);
    });

    it('forwards filter params', async () => {
      mockedGet.mockResolvedValueOnce({ data: { skills: [] } });
      await SkillsApi.listSkills({ category: 'documents', status: 'active', q: 'pdf' });
      expect(mockedGet).toHaveBeenCalledWith(BASE_URL, {
        params: { category: 'documents', status: 'active', q: 'pdf' },
      });
    });

    it('defaults to an empty array when the response has no skills field', async () => {
      mockedGet.mockResolvedValueOnce({ data: {} });
      const result = await SkillsApi.listSkills();
      expect(result).toEqual([]);
    });
  });

  describe('listAssignableSkills', () => {
    it('restricts the catalog to active skills for the Agent Builder picker', async () => {
      mockedGet.mockResolvedValueOnce({ data: { skills: [{ name: 'pdf-extractor', status: 'active' }] } });
      const result = await SkillsApi.listAssignableSkills();
      expect(mockedGet).toHaveBeenCalledWith(BASE_URL, { params: { status: 'active' } });
      expect(result).toEqual([{ name: 'pdf-extractor', status: 'active' }]);
    });
  });

  describe('getSkill', () => {
    it('encodes the skill name into the URL path', async () => {
      mockedGet.mockResolvedValueOnce({ data: { name: 'pdf extractor/v2' } });
      await SkillsApi.getSkill('pdf extractor/v2');
      expect(mockedGet).toHaveBeenCalledWith(`${BASE_URL}/pdf%20extractor%2Fv2`);
    });
  });

  describe('exportSkill', () => {
    it('requests plain text and returns the raw markdown', async () => {
      mockedGet.mockResolvedValueOnce({ data: '---\nname: pdf-extractor\n---\nbody' });
      const result = await SkillsApi.exportSkill('pdf-extractor');
      expect(mockedGet).toHaveBeenCalledWith(`${BASE_URL}/pdf-extractor/export`, { responseType: 'text' });
      expect(result).toBe('---\nname: pdf-extractor\n---\nbody');
    });
  });

  describe('createSkill', () => {
    it('POSTs the full write payload to the base URL', async () => {
      const payload: SkillWritePayload = { name: 'pdf-extractor', description: 'd', body: 'b' };
      mockedPost.mockResolvedValueOnce({ data: { name: 'pdf-extractor' } });
      await SkillsApi.createSkill(payload);
      expect(mockedPost).toHaveBeenCalledWith(BASE_URL, payload);
    });
  });

  describe('createSkillWithFiles', () => {
    it('POSTs the payload, the paths and each file as one multipart request, text as a UTF-8 file', async () => {
      const payload: SkillWritePayload = { name: 'deck', description: 'd', body: 'b' };
      const template = new File([new Uint8Array([0x50, 0x4b])], 'template.pptx');
      mockedPost.mockResolvedValueOnce({ data: { name: 'deck' } });
      const result = await SkillsApi.createSkillWithFiles(payload, [
        { path: 'assets/template.pptx', file: template },
        { path: 'notes/é.md', text: 'é notes' },
      ]);
      expect(result).toEqual({ name: 'deck' });
      const [url, form, config] = mockedPost.mock.calls[0];
      expect(url).toBe(`${BASE_URL}/with-files`);
      const sent = form as FormData;
      expect(JSON.parse(sent.get('payload') as string)).toEqual(payload);
      expect(JSON.parse(sent.get('paths') as string)).toEqual(['assets/template.pptx', 'notes/é.md']);
      const [first, second] = sent.getAll('files') as File[];
      expect(first.name).toBe('template.pptx');
      expect(first.size).toBe(2);
      expect(second.name).toBe('é.md');
      expect(second.type).toBe('text/plain;charset=utf-8');
      expect(second.size).toBe(new TextEncoder().encode('é notes').length);
      expect(config).toEqual({
        headers: { 'Content-Type': 'multipart/form-data' },
        timeout: CREATE_WITH_FILES_TIMEOUT_MS,
        suppressErrorToast: true,
        onUploadProgress: expect.any(Function),
      });
    });

    it('allows far longer than other calls, since the upload itself counts', () => {
      expect(CREATE_WITH_FILES_TIMEOUT_MS).toBeGreaterThanOrEqual(30 * 60_000);
    });

    it('reports the share sent so far, never past 1', async () => {
      mockedPost.mockResolvedValueOnce({ data: {} });
      const onProgress = vi.fn();
      await SkillsApi.createSkillWithFiles({ name: 'deck', description: 'd', body: 'b' }, [{ path: 'a.md', text: 'a' }], onProgress);
      const config = mockedPost.mock.calls[0][2] as { onUploadProgress: (e: { loaded: number; total?: number }) => void };
      config.onUploadProgress({ loaded: 25, total: 100 });
      config.onUploadProgress({ loaded: 5 });
      config.onUploadProgress({ loaded: 120, total: 100 });
      expect(onProgress.mock.calls).toEqual([[0.25], [1]]);
    });

    const payload: SkillWritePayload = { name: 'deck', description: 'Builds decks', body: 'Use the template.' };
    const notFound = { response: { status: 404, data: {} } };
    const sentSkill = {
      name: 'deck',
      description: 'Builds decks',
      body: 'Use the template.',
      resources: { assets: ['assets/a.md'] },
    };
    const failSent = (error: unknown) =>
      mockedPost.mockImplementationOnce(async (_url, _form, config) => {
        (config as { onUploadProgress: (e: { loaded: number; total?: number }) => void }).onUploadProgress({ loaded: 10, total: 10 });
        throw error;
      });

    it.each([
      ['a timeout', { type: 'TIMEOUT', statusCode: 0, message: 'timeout of 1800000ms exceeded' }],
      ['a dropped connection', { message: 'Network Error' }],
      ['a gateway failure', { response: { status: 504, data: {} } }],
    ])('after %s once the files were sent, returns the skill the server created as it was sent', async (_what, error) => {
      mockedGet.mockRejectedValueOnce(notFound); // the name was free before the create
      failSent(error);
      mockedGet.mockResolvedValueOnce({ data: { ...sentSkill, body: 'Use the template.\n' } });
      mockedGet.mockResolvedValueOnce({ data: new Blob(['a']) }); // the stored file, byte for byte the one sent
      const created = await SkillsApi.createSkillWithFiles(payload, [{ path: 'assets/a.md', text: 'a' }]);
      expect(created).toMatchObject({ name: 'deck' });
      expect(mockedGet).toHaveBeenCalledWith(`${BASE_URL}/deck`);
    });

    it('fails as it failed when a skill of the same text and paths holds other bytes', async () => {
      const lost = { message: 'Network Error' };
      mockedGet.mockRejectedValueOnce(notFound);
      failSent(lost);
      mockedGet.mockResolvedValueOnce({ data: sentSkill });
      mockedGet.mockResolvedValueOnce({ data: new Blob(['another a']) });
      await expect(SkillsApi.createSkillWithFiles(payload, [{ path: 'assets/a.md', text: 'a' }])).rejects.toBe(lost);
    });

    it.each([
      ['is not there', () => mockedGet.mockRejectedValueOnce(notFound)],
      ['has other instructions', () => mockedGet.mockResolvedValueOnce({ data: { ...sentSkill, description: 'Other' } })],
      ['has other files', () => mockedGet.mockResolvedValueOnce({ data: { ...sentSkill, resources: { a: ['a/b.md'] } } })],
      ['has fewer files', () => mockedGet.mockResolvedValueOnce({ data: { ...sentSkill, resources: {} } })],
    ])('fails as it failed when the skill %s', async (_what, lookup) => {
      const lost = { message: 'Network Error' };
      mockedGet.mockRejectedValueOnce(notFound);
      failSent(lost);
      lookup();
      await expect(SkillsApi.createSkillWithFiles(payload, [{ path: 'assets/a.md', text: 'a' }])).rejects.toBe(lost);
    });

    it('never takes a skill that held the name before the create for the one sent, nor looks when that is unknown', async () => {
      const lost = { message: 'Network Error' };
      mockedGet.mockResolvedValueOnce({ data: sentSkill }); // the same skill was already there
      failSent(lost);
      await expect(SkillsApi.createSkillWithFiles(payload, [{ path: 'assets/a.md', text: 'a' }])).rejects.toBe(lost);
      mockedGet.mockRejectedValueOnce({ message: 'Network Error' }); // can't tell whether it was there
      failSent(lost);
      await expect(SkillsApi.createSkillWithFiles(payload, [{ path: 'assets/a.md', text: 'a' }])).rejects.toBe(lost);
      expect(mockedGet).toHaveBeenCalledTimes(2); // the check before each create; no lookup after
    });

    it('does not look for the skill after a refusal, or when the files were not all sent', async () => {
      const conflict = { response: { status: 409, data: { detail: 'Skill name is unavailable' } } };
      failSent(conflict);
      await expect(SkillsApi.createSkillWithFiles(payload, [{ path: 'a.md', text: 'a' }])).rejects.toBe(conflict);
      const refused = { response: { status: 500, data: { detail: { message: 'x', path: 'a.md' } } } };
      failSent(refused);
      await expect(SkillsApi.createSkillWithFiles(payload, [{ path: 'a.md', text: 'a' }])).rejects.toBe(refused);
      const midway = { message: 'Network Error' };
      mockedPost.mockRejectedValueOnce(midway);
      await expect(SkillsApi.createSkillWithFiles(payload, [{ path: 'a.md', text: 'a' }])).rejects.toBe(midway);
      // Only the check before each create, never a lookup after it.
      expect(mockedGet).toHaveBeenCalledTimes(3);
      for (const [, config] of mockedGet.mock.calls) expect(config).toEqual({ suppressErrorToast: true });
    });
  });

  describe('stagedFileRefusal', () => {
    it('reads the refused path and status from the processed error and from a bare axios error', () => {
      const detail = { message: "This kind of file can't be added to a skill.", path: 'assets/form.pdf' };
      const processed = { type: 'HTTP', statusCode: 415, message: 'x', originalError: { response: { status: 415, data: { detail } } } };
      expect(stagedFileRefusal(processed)).toEqual({ path: 'assets/form.pdf', status: 415, message: detail.message });
      expect(stagedFileRefusal({ response: { status: 413, data: { detail: { path: 'big.bin' } } } })).toEqual({
        path: 'big.bin', status: 413, message: '',
      });
    });

    it('is null for a refusal that names no file', () => {
      expect(stagedFileRefusal({ response: { status: 409, data: { detail: 'Skill exists' } } })).toBeNull();
      expect(stagedFileRefusal({ statusCode: 413, message: 'The upload is too large' })).toBeNull();
      expect(stagedFileRefusal(null)).toBeNull();
    });
  });

  describe('updateSkill', () => {
    it('PUTs to the skill-specific URL without If-Match when no token is given', async () => {
      const payload: SkillWritePayload = { name: 'ignored', description: 'd2', body: 'b2' };
      mockedPut.mockResolvedValueOnce({ data: { name: 'pdf-extractor' } });
      await SkillsApi.updateSkill('pdf-extractor', payload);
      expect(mockedPut).toHaveBeenCalledWith(`${BASE_URL}/pdf-extractor`, payload, {
        headers: {},
        suppressErrorToast: isSkillConflictError,
      });
    });

    it('sends If-Match when the caller supplies the last-seen updatedAt', async () => {
      const payload: SkillWritePayload = { name: 'ignored', description: 'd2', body: 'b2' };
      mockedPut.mockResolvedValueOnce({ data: { name: 'pdf-extractor' } });
      await SkillsApi.updateSkill('pdf-extractor', payload, 1710000000000);
      expect(mockedPut).toHaveBeenCalledWith(`${BASE_URL}/pdf-extractor`, payload, {
        headers: { 'If-Match': '1710000000000' },
        suppressErrorToast: isSkillConflictError,
      });
    });

    it('rejects a null or empty updatedAt instead of omitting If-Match', async () => {
      const payload: SkillWritePayload = { name: 'ignored', description: 'd2', body: 'b2' };
      await expect(SkillsApi.updateSkill('pdf-extractor', payload, null)).rejects.toThrow(/If-Match/);
      await expect(SkillsApi.updateSkill('pdf-extractor', payload, '')).rejects.toThrow(/If-Match/);
      expect(mockedPut).not.toHaveBeenCalled();
    });
  });

  describe('isSkillConflictError', () => {
    it('detects a concurrent edit in the error envelope (details.currentUpdatedAt)', () => {
      expect(
        isSkillConflictError(
          refused(409, {
            error: {
              code: 'HTTP_CONFLICT',
              message: 'This skill was changed by someone else.',
              requestId: 'req-1',
              details: { currentUpdatedAt: 99, currentVersion: '1.0.3' },
            },
          }),
        ),
      ).toBe(true);
    });

    it("detects it in the skills service's own body, as servers before the envelope relay it", () => {
      expect(isSkillConflictError(refused(409, { detail: { currentUpdatedAt: 99, currentVersion: '1.0.3' } }))).toBe(true);
    });

    it('reads the error apiClient actually rejects with', () => {
      const rejected = (detail: unknown) =>
        processError(
          new AxiosError('Request failed', 'ERR_BAD_REQUEST', undefined, undefined, {
            status: 409,
            statusText: 'Conflict',
            data: { detail },
            headers: {},
            config: {} as never,
          }) as never,
        );
      expect(isSkillConflictError(rejected({ message: 'changed', currentUpdatedAt: 99 }))).toBe(true);
      expect(isSkillConflictError(rejected("Skill 'pdf-extractor' already exists"))).toBe(false);
    });

    it('ignores 409s from in-use deletes or name clashes', () => {
      expect(isSkillConflictError(refused(409, { error: { message: 'In use', details: { usedByAgents: [] } } }))).toBe(false);
      expect(isSkillConflictError(refused(409, { error: { message: 'Skill name is unavailable' } }))).toBe(false);
      expect(isSkillConflictError(refused(409, { detail: 'Skill name is unavailable' }))).toBe(false);
    });

    it('ignores non-409 failures and values that are not API errors', () => {
      expect(isSkillConflictError(refused(404, { detail: { currentUpdatedAt: 1 } }))).toBe(false);
      expect(isSkillConflictError({ response: { status: 409, data: { detail: { currentUpdatedAt: 1 } } } })).toBe(false);
      expect(isSkillConflictError(null)).toBe(false);
    });
  });

  describe('skillInUseOf', () => {
    const inUse = {
      usedByAgents: [{ id: 'ag-1', name: 'Payroll' }, { id: 'ag-2' }],
      requiredBySkills: [],
      otherAgentCount: 1,
      otherSkillCount: 0,
    };

    it('reads who uses the skill from the envelope, counting agents it may not name', () => {
      expect(skillInUseOf(refused(409, { error: { message: 'In use', details: inUse } }))).toEqual({
        usedByAgents: [{ id: 'ag-1', name: 'Payroll' }],
        requiredBySkills: [],
        otherAgentCount: 2,
        otherSkillCount: 0,
      });
    });

    it("reads it from the skills service's own body on servers before the envelope", () => {
      expect(skillInUseOf(refused(409, { detail: { message: 'In use', ...inUse, requiredBySkills: ['deploy'] } }))).toMatchObject({
        usedByAgents: [{ id: 'ag-1', name: 'Payroll' }],
        requiredBySkills: ['deploy'],
      });
    });

    it('is null for any other failure', () => {
      expect(skillInUseOf(refused(409, { error: { message: 'x', details: { currentUpdatedAt: 1 } } }))).toBeNull();
      expect(skillInUseOf(refused(403, { error: { message: 'x', details: inUse } }))).toBeNull();
      expect(skillInUseOf(new Error('x'))).toBeNull();
    });
  });

  describe('deleteSkill', () => {
    it('defaults detach to false when unset', async () => {
      mockedDelete.mockResolvedValueOnce({ data: { status: 'success' } });
      await SkillsApi.deleteSkill('pdf-extractor');
      expect(mockedDelete).toHaveBeenCalledWith(`${BASE_URL}/pdf-extractor`, {
        params: { detach: false },
        suppressErrorToast: expect.any(Function),
      });
    });

    it('forwards detach=true when the caller confirmed unassignment', async () => {
      mockedDelete.mockResolvedValueOnce({ data: { status: 'success' } });
      await SkillsApi.deleteSkill('pdf-extractor', true);
      expect(mockedDelete).toHaveBeenCalledWith(`${BASE_URL}/pdf-extractor`, {
        params: { detach: true },
        suppressErrorToast: expect.any(Function),
      });
    });
  });

  describe('getUsage', () => {
    it('returns the usage payload for the safe-delete confirmation UI', async () => {
      const usage = { usedByAgents: [{ id: 'a1', name: 'Support Bot' }], requiredBySkills: [] };
      mockedGet.mockResolvedValueOnce({ data: usage });
      const result = await SkillsApi.getUsage('pdf-extractor');
      expect(mockedGet).toHaveBeenCalledWith(`${BASE_URL}/pdf-extractor/usage`);
      expect(result).toEqual(usage);
    });
  });

  describe('deprecateSkill', () => {
    it('POSTs reason and replacedBy to the deprecate endpoint', async () => {
      mockedPost.mockResolvedValueOnce({ data: { status: 'success' } });
      await SkillsApi.deprecateSkill('pdf-extractor', 'superseded', 'pdf-extractor-v2');
      expect(mockedPost).toHaveBeenCalledWith(`${BASE_URL}/pdf-extractor/deprecate`, {
        reason: 'superseded',
        replaced_by: 'pdf-extractor-v2',
      });
    });
  });

  describe('disableSkill / enableSkill', () => {
    it('disableSkill posts to the disable endpoint and returns the updated metadata', async () => {
      mockedPost.mockResolvedValueOnce({ data: { name: 'pdf-extractor', status: 'disabled' } });
      const result = await SkillsApi.disableSkill('pdf-extractor');
      expect(mockedPost).toHaveBeenCalledWith(`${BASE_URL}/pdf-extractor/disable`);
      expect(result).toEqual({ name: 'pdf-extractor', status: 'disabled' });
    });

    it('enableSkill posts to the enable endpoint and returns the updated metadata', async () => {
      mockedPost.mockResolvedValueOnce({ data: { name: 'pdf-extractor', status: 'active' } });
      const result = await SkillsApi.enableSkill('pdf-extractor');
      expect(mockedPost).toHaveBeenCalledWith(`${BASE_URL}/pdf-extractor/enable`);
      expect(result).toEqual({ name: 'pdf-extractor', status: 'active' });
    });
  });

  describe('versions', () => {
    it('listVersions calls the versions endpoint', async () => {
      mockedGet.mockResolvedValueOnce({ data: { versions: [{ version: '1.0.0' }] } });
      const result = await SkillsApi.listVersions('pdf-extractor');
      expect(mockedGet).toHaveBeenCalledWith(`${BASE_URL}/pdf-extractor/versions`);
      expect(result).toEqual([{ version: '1.0.0' }]);
    });

    it('rollback posts the target version', async () => {
      mockedPost.mockResolvedValueOnce({ data: { name: 'pdf-extractor', version: '1.0.0' } });
      await SkillsApi.rollback('pdf-extractor', '1.0.0');
      expect(mockedPost).toHaveBeenCalledWith(`${BASE_URL}/pdf-extractor/rollback`, { version: '1.0.0' });
    });
  });

  describe('resources', () => {
    it('writeResource PUTs path and content', async () => {
      mockedPut.mockResolvedValueOnce({ data: { status: 'success' } });
      await SkillsApi.writeResource('pdf-extractor', 'scripts/run.py', "print('hi')");
      expect(mockedPut).toHaveBeenCalledWith(`${BASE_URL}/pdf-extractor/resource`, {
        path: 'scripts/run.py',
        content: "print('hi')",
      });
    });

    it('getResource reads a text file as text', async () => {
      mockedGet.mockResolvedValueOnce({ data: '# notes' });
      const result = await SkillsApi.getResource('pdf-extractor', 'notes.md');
      expect(mockedGet).toHaveBeenCalledWith(`${BASE_URL}/pdf-extractor/resource`, {
        params: { path: 'notes.md' },
        responseType: 'text',
      });
      expect(result).toBe('# notes');
    });

    it('getResource shows the text a JSON string carries (the gateway answers a text file that way)', async () => {
      mockedGet.mockResolvedValueOnce({ data: JSON.stringify('# notes\n"quoted"') });
      expect(await SkillsApi.getResource('pdf-extractor', 'notes.md')).toBe('# notes\n"quoted"');
    });

    it('resourceText keeps plain text and JSON files as they are, and shows a parsed JSON value as JSON', () => {
      expect(resourceText('plain')).toBe('plain');
      expect(resourceText('{"a": 1}')).toBe('{"a": 1}');
      expect(resourceText('"not closed')).toBe('"not closed');
      expect(resourceText({ a: 1 })).toBe('{\n  "a": 1\n}');
      expect(resourceText(42)).toBe('42');
    });

    it('downloadResource reads any file as bytes', async () => {
      const blob = new Blob([new Uint8Array([0x50, 0x4b, 0xff])]);
      mockedGet.mockResolvedValueOnce({ data: blob });
      const result = await SkillsApi.downloadResource('deck', 'assets/template.pptx');
      expect(mockedGet).toHaveBeenCalledWith(`${BASE_URL}/deck/resource`, {
        params: { path: 'assets/template.pptx' },
        responseType: 'blob',
      });
      expect(result).toBe(blob);
    });

    it('uploadResourceFile PUTs the file as multipart, with its path as a query param', async () => {
      mockedPut.mockResolvedValueOnce({ data: { status: 'success' } });
      const file = new File([new Uint8Array([0x50, 0x4b])], 'template.pptx');
      await SkillsApi.uploadResourceFile('deck', 'assets/template.pptx', file);
      const [url, form, config] = mockedPut.mock.calls[0];
      expect(url).toBe(`${BASE_URL}/deck/resource/file`);
      expect((form as FormData).get('file')).toBe(file);
      expect(config).toEqual({
        headers: { 'Content-Type': 'multipart/form-data' },
        params: { path: 'assets/template.pptx' },
        timeout: IMPORT_SAVE_TIMEOUT_MS,
        suppressErrorToast: true,
      });
    });

    it('removeResource DELETEs with the path as a query param', async () => {
      mockedDelete.mockResolvedValueOnce({ data: { status: 'success' } });
      await SkillsApi.removeResource('pdf-extractor', 'scripts/run.py');
      expect(mockedDelete).toHaveBeenCalledWith(`${BASE_URL}/pdf-extractor/resource`, {
        params: { path: 'scripts/run.py' },
      });
    });
  });

  describe('candidates', () => {
    it('getPendingCandidates returns the candidates array', async () => {
      mockedGet.mockResolvedValueOnce({ data: { candidates: [{ id: 'c1' }] } });
      const result = await SkillsApi.getPendingCandidates();
      expect(mockedGet).toHaveBeenCalledWith(`${BASE_URL}/candidates/pending`);
      expect(result).toEqual([{ id: 'c1' }]);
    });

    it('approveCandidate posts to the approve endpoint', async () => {
      mockedPost.mockResolvedValueOnce({ data: { name: 'pdf-extractor' } });
      await SkillsApi.approveCandidate('c1');
      expect(mockedPost).toHaveBeenCalledWith(`${BASE_URL}/candidates/c1/approve`);
    });

    it('approveCandidate sends the reviewer\'s edits in the same call', async () => {
      mockedPost.mockResolvedValueOnce({ data: { name: 'pdf-extractor' } });
      await SkillsApi.approveCandidate('c1', { description: 'Use for PDFs.', changeNote: 'Clearer' });
      expect(mockedPost).toHaveBeenCalledWith(`${BASE_URL}/candidates/c1/approve`, { description: 'Use for PDFs.', changeNote: 'Clearer' });
    });

    it('renameSkill posts the shown name with If-Match', async () => {
      mockedPost.mockResolvedValueOnce({ data: { name: 'pdf', displayName: 'PDF tools', changeNote: null } });
      await SkillsApi.renameSkill('pdf', 'PDF tools', 123);
      expect(mockedPost).toHaveBeenCalledWith(`${BASE_URL}/pdf/rename`, { displayName: 'PDF tools' }, { headers: { 'If-Match': '123' } });
    });

    it('rejectCandidate posts to the reject endpoint', async () => {
      mockedPost.mockResolvedValueOnce({ data: { status: 'success' } });
      await SkillsApi.rejectCandidate('c1');
      expect(mockedPost).toHaveBeenCalledWith(`${BASE_URL}/candidates/c1/reject`);
    });
  });

  describe('isCandidateGoneError', () => {
    it('is true for a 404 from the candidate endpoints, in either error shape', () => {
      expect(isCandidateGoneError({ response: { status: 404 } })).toBe(true);
      expect(isCandidateGoneError({ statusCode: 404 })).toBe(true);
    });

    it('is false for other failures', () => {
      expect(isCandidateGoneError({ response: { status: 500 } })).toBe(false);
      expect(isCandidateGoneError({ statusCode: 403 })).toBe(false);
      expect(isCandidateGoneError(null)).toBe(false);
    });
  });

  describe('import', () => {
    it('previewNpmImport posts the raw command_or_name field', async () => {
      mockedPost.mockResolvedValueOnce({ data: { name: 'pdf-extractor' } });
      await SkillsApi.previewNpmImport('npm install pdf-extractor');
      expect(mockedPost).toHaveBeenCalledWith(`${BASE_URL}/import/npm/preview`, {
        command_or_name: 'npm install pdf-extractor',
      });
    });

    it('previewUrlImport posts the url field', async () => {
      mockedPost.mockResolvedValueOnce({ data: { name: 'pdf-extractor' } });
      await SkillsApi.previewUrlImport('https://example.com/skill.zip');
      expect(mockedPost).toHaveBeenCalledWith(`${BASE_URL}/import/url/preview`, {
        url: 'https://example.com/skill.zip',
      });
    });

    it('previewUploadImport posts the file as multipart', async () => {
      mockedPost.mockResolvedValueOnce({ data: { name: 'deck' } });
      await SkillsApi.previewUploadImport(new File(['zip'], 'deck.zip'));
      const [url, form, config] = mockedPost.mock.calls[0];
      expect(url).toBe(`${BASE_URL}/import/upload/preview`);
      expect((form as FormData).get('file')).toBeInstanceOf(File);
      expect(config).toEqual({ headers: { 'Content-Type': 'multipart/form-data' } });
    });

    it('saving sends the preview request to save, with digest and name, and returns the new skill', async () => {
      const saved = { name: 'pdf-anthropic', review: null };
      mockedPost.mockResolvedValueOnce({ data: saved });
      const result = await SkillsApi.saveNpmImport('npm install pdf-extractor', {
        digest: 'sha256:abc',
        name: 'pdf-anthropic',
      });
      expect(mockedPost).toHaveBeenCalledWith(
        `${BASE_URL}/import/npm/save`,
        { command_or_name: 'npm install pdf-extractor' },
        { params: { digest: 'sha256:abc', name: 'pdf-anthropic' }, timeout: IMPORT_SAVE_TIMEOUT_MS, suppressErrorToast: true },
      );
      expect(result).toEqual(saved);
    });

    it('saving a URL import sends the url to save', async () => {
      mockedPost.mockResolvedValueOnce({ data: { name: 'deck', review: null } });
      await SkillsApi.saveUrlImport('https://example.com/skill.zip', { digest: 'sha256:abc', name: 'deck' });
      expect(mockedPost).toHaveBeenCalledWith(
        `${BASE_URL}/import/url/save`,
        { url: 'https://example.com/skill.zip' },
        { params: { digest: 'sha256:abc', name: 'deck' }, timeout: IMPORT_SAVE_TIMEOUT_MS, suppressErrorToast: true },
      );
    });

    it('saving an upload sends the file again', async () => {
      mockedPost.mockResolvedValueOnce({ data: { name: 'deck', review: null } });
      const file = new File(['zip'], 'deck.zip');
      await SkillsApi.saveUploadImport(file, { digest: 'sha256:abc', name: 'deck' });
      const [url, form, config] = mockedPost.mock.calls[0];
      expect(url).toBe(`${BASE_URL}/import/upload/save`);
      expect((form as FormData).get('file')).toBeInstanceOf(File);
      expect(config).toEqual({
        headers: { 'Content-Type': 'multipart/form-data' },
        params: { digest: 'sha256:abc', name: 'deck' },
        timeout: IMPORT_SAVE_TIMEOUT_MS,
        suppressErrorToast: true,
      });
    });

    it('a save may take longer than the default request timeout', () => {
      expect(IMPORT_SAVE_TIMEOUT_MS).toBeGreaterThanOrEqual(120_000);
    });
  });

  describe('skillRequestFailure', () => {
    it('reads the status and the server words from the error the API client rejects with', () => {
      expect(skillRequestFailure({ type: 'CONFLICT', statusCode: 409, message: 'The package changed.' })).toEqual({
        status: 409,
        detail: 'The package changed.',
      });
    });

    it("reads a skill conflict's own words, not the generic conflict text", () => {
      const error = {
        type: 'CONFLICT',
        statusCode: 409,
        message: 'A conflict occurred. Please try again.',
        originalError: { response: { data: { detail: { message: "Skill 'deck' was modified", currentVersion: '1.0.2' } } } },
      };
      expect(skillRequestFailure(error)).toEqual({ status: 409, detail: "Skill 'deck' was modified" });
    });

    it('reads a bare axios error too', () => {
      expect(skillRequestFailure({ response: { status: 415, data: { detail: "This kind of file can't be added." } } })).toEqual({
        status: 415,
        detail: "This kind of file can't be added.",
      });
    });

    it('reads the reason of a file refusal, which names the file', () => {
      const detail = { message: 'assets/a.bin: Only text files can be added to a skill.', path: 'assets/a.bin' };
      expect(skillRequestFailure({ response: { status: 415, data: { detail } } })).toEqual({
        status: 415,
        detail: 'assets/a.bin: Only text files can be added to a skill.',
      });
    });

    it('has no words for a plain error or nothing', () => {
      expect(skillRequestFailure(new Error('boom'))).toEqual({ status: undefined, detail: undefined });
      expect(skillRequestFailure(undefined)).toEqual({});
    });
  });
});

/** What `apiClient` rejects with when the server answers `status` with `data`. */
function refused(status: number, data: unknown) {
  const config = { headers: new AxiosHeaders() } as InternalAxiosRequestConfig;
  const response = { status, statusText: '', data, headers: {}, config };
  return processError(new AxiosError(`Request failed with status code ${status}`, 'ERR_BAD_REQUEST', config, null, response));
}
