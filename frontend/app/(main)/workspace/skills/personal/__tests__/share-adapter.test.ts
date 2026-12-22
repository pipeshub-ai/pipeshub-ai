/** Sharing a skill: the owner's panel reads the skill's shares and sends back the whole list it changed. */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import '@/lib/__tests__/test-i18n';
import { apiClient } from '@/lib/api';
import { SkillsApi } from '../api';
import { createSkillShareAdapter, skillSharesRead } from '../share-adapter';
import type { SkillMetadata, SkillShareEntry } from '../types';

vi.mock('@/lib/api', async () => ({
  isProcessedError: (await vi.importActual<typeof import('@/lib/api/api-error')>('@/lib/api/api-error')).isProcessedError,
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const mockedGet = vi.mocked(apiClient.get);
const mockedPost = vi.mocked(apiClient.post);
const URL = '/api/v1/skills/triage/publish';

const SHARES: SkillShareEntry[] = [
  { target: 'team', id: 'ops', role: 'viewer', name: 'Ops' },
  { target: 'user', id: 'u-bo', role: 'editor', name: 'Bo' },
  { target: 'org', id: null, role: 'viewer', name: null },
];

const adapter = () => createSkillShareAdapter({ name: 'triage', displayName: null } as SkillMetadata);
const sent = () => (mockedPost.mock.calls[0][1] as { shares: unknown }).shares;

beforeEach(() => {
  mockedGet.mockReset().mockResolvedValue({ data: { name: 'triage', shares: SHARES } });
  mockedPost.mockReset().mockResolvedValue({ data: {} });
});

describe('SkillsApi.shareSkill', () => {
  it('sends the whole list, with no id for the org', async () => {
    await SkillsApi.shareSkill('triage', [{ target: 'org', id: 'ignored', role: 'editor' }]);
    expect(mockedPost).toHaveBeenCalledWith(URL, { shares: [{ target: 'org', id: null, role: 'editor' }] }, undefined);
  });

  it('sends the save the list was read at as If-Match', async () => {
    await SkillsApi.shareSkill('triage', [], 1700);
    expect(mockedPost).toHaveBeenCalledWith(URL, { shares: [] }, { headers: { 'If-Match': '1700' } });
  });
});

describe('the skill share adapter', () => {
  it('lists the owner first, then the people and teams, and leaves the org to the header', async () => {
    const members = await adapter().getSharedMembers();
    expect(members.map((m) => [m.type, m.name, m.role, m.isOwner])).toEqual([
      ['user', expect.any(String), 'OWNER', true],
      ['team', 'Ops', 'READER', false],
      ['user', 'Bo', 'WRITER', false],
    ]);
  });

  it('adds people and teams with the role picked, replacing an earlier share of theirs', async () => {
    await adapter().share({ userIds: ['u-bo', 'u-cy'], teamIds: [], role: 'READER' });
    expect(sent()).toEqual([
      { target: 'team', id: 'ops', role: 'viewer' },
      { target: 'org', id: null, role: 'viewer' },
      { target: 'user', id: 'u-bo', role: 'viewer' },
      { target: 'user', id: 'u-cy', role: 'viewer' },
    ]);
  });

  it('writes the list back bound to the save it read, so a change made since is refused', async () => {
    mockedGet.mockResolvedValue({ data: { name: 'triage', shares: SHARES, updatedAt: 1700 } });
    await adapter().removeMember('u-bo', 'user');
    expect(mockedPost.mock.calls[0][2]).toEqual({ headers: { 'If-Match': '1700' } });
  });

  it('changes the list the panel read, bound to that read; after it lands, the next change reads again', async () => {
    mockedGet.mockResolvedValueOnce({ data: { name: 'triage', shares: SHARES, updatedAt: 1700 } });
    mockedGet.mockResolvedValue({ data: { name: 'triage', shares: SHARES, updatedAt: 1800 } });
    const read = skillSharesRead('triage');
    const panel = createSkillShareAdapter({ name: 'triage', displayName: null } as SkillMetadata, read);
    await panel.getSharedMembers();
    await read.change((shares) => shares.filter((s) => s.target !== 'org'));
    expect(mockedGet).toHaveBeenCalledTimes(1);
    await panel.removeMember('u-bo', 'user');
    expect(mockedGet).toHaveBeenCalledTimes(2);
    expect(mockedPost.mock.calls.map((call) => call[2])).toEqual([
      { headers: { 'If-Match': '1700' } },
      { headers: { 'If-Match': '1800' } },
    ]);
  });

  it('reads the list again after a change refused as stale (409), and says so', async () => {
    const onStale = vi.fn();
    const read = skillSharesRead('triage', onStale);
    mockedPost.mockRejectedValueOnce({ statusCode: 409, message: 'changed', type: 'conflict' });
    await expect(read.change((shares) => shares)).rejects.toMatchObject({ statusCode: 409 });
    expect(onStale).toHaveBeenCalledTimes(1);
    mockedPost.mockRejectedValueOnce({ statusCode: 500, message: 'down', type: 'server' });
    await expect(read.change((shares) => shares)).rejects.toMatchObject({ statusCode: 500 });
    expect(onStale).toHaveBeenCalledTimes(1);
  });

  it('reads everything again after a change lands, so the controls show the save the next change is bound to', async () => {
    const onStale = vi.fn();
    await skillSharesRead('triage', onStale).change((shares) => shares);
    expect(onStale).toHaveBeenCalledTimes(1);
  });

  it('changes a role and removes a share, keeping the others', async () => {
    await adapter().updateRole!('ops', 'team', 'WRITER');
    expect(sent()).toContainEqual({ target: 'team', id: 'ops', role: 'editor' });
    mockedPost.mockClear();
    await expect(adapter().removeMember('u-bo', 'user')).resolves.toEqual({ removed: true });
    expect(sent()).toEqual([
      { target: 'team', id: 'ops', role: 'viewer' },
      { target: 'org', id: null, role: 'viewer' },
    ]);
  });
});
