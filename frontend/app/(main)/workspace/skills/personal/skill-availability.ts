import type { SkillMetadata } from './types';

/** Whether the availability Switch should render for this skill.

Custom skills: their owner only, not people it is shared with.
Builtin skills: org admins only. Deprecated/candidate skills stay one-way
lifecycle states — the Switch does not undeprecate. */
export function canToggleSkillAvailability(
  skill: Pick<SkillMetadata, 'source' | 'status' | 'role'>,
  isAdmin: boolean,
): boolean {
  if (skill.status !== 'active' && skill.status !== 'disabled') {
    return false;
  }
  if (skill.source === 'builtin') {
    return isAdmin;
  }
  return skill.role == null || skill.role === 'owner';
}
