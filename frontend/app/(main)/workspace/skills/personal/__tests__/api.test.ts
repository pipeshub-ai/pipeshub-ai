import { describe, it, expect, beforeEach, vi } from 'vitest';
import { AxiosError, AxiosHeaders, type InternalAxiosRequestConfig } from 'axios';
import { apiClient } from '@/lib/api';
import { processError } from '@/lib/api/api-error';
import { SkillsApi, isCandidateGoneError, isSkillConflictError, skillInUseOf } from '../api';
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

    it('finalizeImport posts content/resources/category/subcategory/name', async () => {
      mockedPost.mockResolvedValueOnce({ data: { name: 'pdf-anthropic' } });
      const preview = {
        name: 'pdf-anthropic',
        description: 'd',
        version: '1.0.0',
        content: '---\nname: pdf-extractor\n---\nbody',
        resources: { 'scripts/run.py': "print('hi')" },
        warnings: [],
        skippedBinaryResources: [],
        sourceLabel: 'npm:pdf-extractor@1.0.0',
      };
      await SkillsApi.finalizeImport(preview, 'documents', 'pdf');
      expect(mockedPost).toHaveBeenCalledWith(`${BASE_URL}/import/finalize`, {
        content: preview.content,
        resources: preview.resources,
        category: 'documents',
        subcategory: 'pdf',
        name: 'pdf-anthropic',
      });
    });
  });
});

/** What `apiClient` rejects with when the server answers `status` with `data`. */
function refused(status: number, data: unknown) {
  const config = { headers: new AxiosHeaders() } as InternalAxiosRequestConfig;
  const response = { status, statusText: '', data, headers: {}, config };
  return processError(new AxiosError(`Request failed with status code ${status}`, 'ERR_BAD_REQUEST', config, null, response));
}
