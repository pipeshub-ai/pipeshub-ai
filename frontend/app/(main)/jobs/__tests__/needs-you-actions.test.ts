import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { TFunction } from 'i18next';

const skills = vi.hoisted(() => ({ approveCandidate: vi.fn(), rejectCandidate: vi.fn(), getPendingCandidates: vi.fn() }));
vi.mock('@/app/(main)/workspace/skills/personal/api', () => ({ SkillsApi: skills }));
vi.mock('@/app/(main)/workspace/skills/personal/store', () => ({ useSkillsStore: { getState: () => ({}) } }));
const toasts = vi.hoisted(() => ({ success: vi.fn(), info: vi.fn(), error: vi.fn(), update: vi.fn() }));
vi.mock('@/lib/store/toast-store', () => ({ toast: toasts, isToastActive: () => false }));
const dropItem = vi.hoisted(() => vi.fn());
vi.mock('@/lib/harness-jobs/inbox-store', () => ({ dropItem }));

const { approveSkill, rejectSkill } = await import('../components/needs-you-actions');

const t = ((key: string) => (key === 'needsYou.skillFailed' ? "Couldn't save that. Try again." : key)) as unknown as TFunction;
const item = { id: 'ask-1', pointer: { type: 'skill_candidate', candidateId: 'cand-1' } } as never;
const REFUSAL = {
  type: 'CONFLICT',
  statusCode: 409,
  message: 'A skill named Release notes already exists',
  requestId: 'req-11',
};

beforeEach(() => vi.clearAllMocks());

describe('a skill proposal decided on Needs you, refused by the server', () => {
  it.each([
    ['approve', approveSkill, skills.approveCandidate],
    ['reject', rejectSkill, skills.rejectCandidate],
  ] as const)('%s: says it was not saved and why, and keeps the ask', async (_name, decide, call) => {
    call.mockRejectedValue(REFUSAL);

    await decide(item, 'Release notes', t);

    expect(toasts.error).toHaveBeenCalledWith("Couldn't save that. Try again.", {
      description: 'A skill named Release notes already exists. Reference: req-11',
      showCloseButton: true,
    });
    expect(dropItem).not.toHaveBeenCalled();
  });
});
